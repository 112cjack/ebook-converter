# -*- coding: utf-8 -*-
"""REST 路由：全部返回 JSON。

页面唯一的数据同步手段是轮询 GET /api/tasks；除技术方案表 5 的七组接口外，
另提供 POST /api/remove 支持界面原型的「移除文件 / 清空列表」交互（方案未覆盖
的就近扩展，已在技术方案文档补记）。
"""

import csv
import io
import logging
import os
import shutil
import string
import subprocess
import sys
import time
import uuid
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request

import ebook_converter as ec
from . import installer
from . import ocr as ocr_mod
from . import settings as settings_mod
from . import tasks as tasks_mod
from . import watcher as watcher_mod

bp = Blueprint("api", __name__)

log = logging.getLogger("ebook-converter")


def _manager():
    return current_app.extensions["task_manager"]


def _settings_data():
    return current_app.extensions["settings_data"]


def engine_state():
    """引擎检测结论：未检测到时 installed=False，页面据此显示安装引导。"""
    manager = _manager()
    engine = manager.resolve_engine()
    manual = str(_settings_data().get("engine_path") or "").strip()
    state = {
        "installed": engine is not None,
        "path": str(engine) if engine else None,
        "source": None,
        "version": None,
        "install": installer.install_state(),
    }
    if engine is not None:
        state["source"] = "manual" if manual and _same_file(manual, engine) else "auto"
        state["version"] = _engine_version(engine)
    return state


def _same_file(a, b):
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return str(a) == str(b)


def _engine_version(engine):
    """ebook-convert --version 的首行输出，按路径缓存避免重复起子进程。"""
    cache = current_app.extensions["engine_versions"]
    key = str(engine)
    if key not in cache:
        try:
            proc = subprocess.run(
                [str(engine), "--version"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=15,
            )
            first_line = (proc.stdout or proc.stderr or "").strip().splitlines()
            cache[key] = first_line[0] if first_line else None
        except (OSError, subprocess.TimeoutExpired):
            cache[key] = None
    return cache[key]


def public_upload(record):
    manager = _manager()
    stored_path = manager.upload_path(record)
    return {
        "id": record["id"],
        "name": record["name"],
        "size": record["size"],
        "format": record["format"],
        "removed": record["removed"],
        "truncated": record.get("truncated", False),
        "scanned_pdf": record.get("scanned_pdf", False),
        "stored_path": str(stored_path.resolve()),
    }


def public_task(task):
    result = {
        "id": task["id"],
        "upload_id": task["upload_id"],
        "name": task["name"],
        "format_in": task["format_in"],
        "format_out": task["format_out"],
        "status": task["status"],
        "status_label": tasks_mod.STATUS_LABEL[task["status"]],
        "progress": task["progress"],
        "message": task["message"],
        "error": task["error"],
        "error_detail": task["error_detail"],
        "output_path": task["output_path"],
        "output_dir": task["output_dir"],
        "created_at": task["created_at"],
        "finished_at": task["finished_at"],
    }
    for key in ("kind", "source", "device_id", "preset", "overwrite"):
        if key in task:
            result[key] = task[key]
    return result


def public_settings(data):
    return {
        "output_dir": data.get("output_dir", ""),
        "engine_path": data.get("engine_path", ""),
        "upload_limit_mb": data.get("upload_limit_mb", settings_mod.DEFAULT_UPLOAD_LIMIT_MB),
    }


@bp.get("/api/status")
def get_status():
    """页面加载时调用：引擎检测状态、格式表与设置摘要。"""
    data = _settings_data()
    from . import SHUDU_VERSION
    return jsonify({
        "app": "书渡",
        "version": SHUDU_VERSION,
        "engine": engine_state(),
        "ocr": {"available": ocr_mod.ocr_available()},
        "output_formats": list(ec.OUTPUT_FORMATS),
        "conversion_presets": list(ec.CONVERSION_PRESETS.keys()),
        "input_extensions": sorted(ec.INPUT_EXTENSIONS),
        "settings": public_settings(data),
        "frozen": bool(getattr(sys, "frozen", False)),
    })


@bp.post("/api/upload")
def upload():
    """上传一个或多个文件到工作目录，按扩展名白名单过滤并返回任务预告。"""
    files = request.files.getlist("files")
    if not files:
        return jsonify({"error": "未收到文件，请选择要转换的文件"}), 400
    accepted, rejected = [], []
    for item in files:
        name = item.filename or ""
        ext = Path(name).suffix.lower()
        if ext not in ec.INPUT_EXTENSIONS:
            rejected.append({"name": name, "reason": "不支持的文件格式"})
            continue
        try:
            record = _manager().store_upload(name, stream=item.stream)
        except ValueError as exc:
            rejected.append({"name": name, "reason": str(exc)})
            continue
        except OSError:
            rejected.append({"name": name, "reason": "上传中断或写入失败"})
            continue
        accepted.append(public_upload(record))
    return jsonify({"uploads": accepted, "rejected": rejected}), 201


@bp.post("/api/convert")
def convert():
    """以 JSON 提交目标格式与输出目录，为已上传文件创建批量任务。"""
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict) or ("format" in body) == ("formats" in body):
        return jsonify({"error": "format 与 formats 必须且只能指定一个"}), 400
    formats = body.get("formats", [body.get("format")])
    if not isinstance(formats, list):
        return jsonify({"error": "formats 必须是列表"}), 400
    overwrite = body.get("overwrite", False)
    if not isinstance(overwrite, bool) or not isinstance(body.get("output_dir", ""), str):
        return jsonify({"error": "overwrite 必须是布尔值，output_dir 必须是字符串"}), 400

    manager = _manager()
    ids = body.get("upload_ids")
    if "upload_ids" not in body:
        ids = [r["id"] for r in manager.snapshot()[0] if not r["removed"]]

    data = _settings_data()
    raw_dir = str(body.get("output_dir") or data.get("output_dir") or "").strip()
    if not raw_dir:
        raw_dir = str(Path(current_app.extensions["base_dir"]) / "converted")
    out_dir = Path(raw_dir)
    try:
        created = manager.create_tasks(ids, formats, out_dir, overwrite=overwrite,
                                       preset=body.get("preset", "default"))
    except ec.EngineNotFoundError as exc:
        return jsonify({"error": str(exc), "engine": engine_state()}), 409
    except (ValueError, OSError, RuntimeError) as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"tasks": [public_task(t) for t in created]}), 201


@bp.post("/api/ocr")
def ocr_convert():
    """为扫描版 PDF 创建 OCR 转 EPUB 任务（body: {"paths": [...], "output_dir"?}）。

    仅接受已存在的 .pdf 绝对路径且落在 allowed_roots（监听目录 + 上传目录）内；
    OCR 组件不可用时 409，路径校验失败 400；任务创建后由 worker 串行执行。
    """
    body = request.get_json(silent=True) or {}
    requested = body.get("paths")
    if not isinstance(requested, list) or not requested:
        return jsonify({"error": "paths 不能为空"}), 400

    if not ocr_mod.ocr_available():
        return jsonify({"error": "OCR 组件不可用：本机未安装 PaddleOCR，"
                                 "请使用源码版并安装 paddlepaddle 与 paddleocr"}), 409

    manager = _manager()
    # OCR 走监听通道式路径校验：允许监听目录与上传目录内的 PDF
    roots = [Path(rule["folder"]) for rule in
             _watcher().snapshot().get("rules", []) if rule.get("folder")]
    roots.append(manager.upload_dir)

    paths = []
    for raw in requested:
        path = Path(str(raw))
        paths.append(path)
    data = _settings_data()
    raw_dir = str(body.get("output_dir") or data.get("output_dir") or "").strip()
    if not raw_dir:
        raw_dir = str(Path(current_app.extensions["base_dir"]) / "converted")
    out_dir = Path(raw_dir)
    if not out_dir.is_absolute():
        return jsonify({"error": "输出目录必须是绝对路径"}), 400
    if tasks_mod.path_under_roots(out_dir, [manager.upload_dir]):
        return jsonify({"error": "输出目录不能使用程序的上传目录"}), 400

    try:
        created = manager.create_ocr_tasks(paths, out_dir, allowed_roots=roots,
                                           overwrite=bool(body.get("overwrite")))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if not created:
        return jsonify({"error": "所选文件未创建 OCR 任务"}), 400
    # 目录通过校验即登记，open-folder 之后才能放行
    manager.registered_dirs.add(str(out_dir.resolve()))
    log.info("提交 OCR 任务 %d 个（输出 %s）", len(created), out_dir)
    return jsonify({"tasks": [public_task(t) for t in created]}), 201


@bp.get("/api/tasks")
def list_tasks():
    """返回全部任务（含历史）当前状态与引擎检测结论，前端轮询此接口。"""
    uploads, tasks = _manager().snapshot()
    return jsonify({
        "uploads": [public_upload(u) for u in uploads],
        "tasks": [public_task(t) for t in tasks],
        "engine": engine_state(),
        "now": time.time(),
    })


@bp.get("/api/watch")
def get_watch():
    """文件夹监听的规则与巡检状态（违规列表、本轮新增标记）。

    每次查询同步执行一轮巡检（单层目录扫描毫秒级），保证页面轮询拿到实时结果；
    后台线程仅按间隔兜底维持 fresh 提示语义。
    """
    _watcher().scan_once()
    return jsonify(_watcher().snapshot())


@bp.get("/api/history.csv")
def history_csv():
    """导出本次运行的转换历史为 CSV（UTF-8 with BOM，Excel 直接打开不乱码）。"""
    _uploads, tasks = _manager().snapshot()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["时间", "文件名", "源格式", "目标格式", "状态", "结果", "输出路径"])
    for task in tasks:
        ts = task.get("finished_at") or task.get("created_at") or 0
        writer.writerow([
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "",
            task["name"],
            task["format_in"],
            task["format_out"],
            tasks_mod.STATUS_LABEL[task["status"]],
            task["message"] or task["error"] or "",
            task["output_path"] if task["status"] == "done" else "",
        ])
    return current_app.response_class(
        "\ufeff" + buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=shudu-history.csv"},
    )


@bp.post("/api/watch")
def post_watch():
    """整体提交监听规则列表并持久化（重启后自动恢复监听）。

    body: {"rules": [{"folder", "format", "auto_convert"}], "interval": 5~60}
    """
    body = request.get_json(silent=True) or {}
    data = _settings_data()

    raw_rules = body.get("rules")
    if raw_rules is None:
        return jsonify({"error": "缺少 rules 列表"}), 400
    if not isinstance(raw_rules, list):
        return jsonify({"error": "rules 必须是列表"}), 400

    rules, seen = [], set()
    for item in raw_rules:
        if not isinstance(item, dict):
            return jsonify({"error": "规则条目格式不正确"}), 400
        folder = str(item.get("folder") or "").strip()
        fmt = str(item.get("format") or "").strip().lower()
        if not folder:
            return jsonify({"error": "监听文件夹不能为空"}), 400
        if not Path(folder).is_absolute():
            return jsonify({"error": "监听文件夹必须是绝对路径"}), 400
        if fmt not in ec.OUTPUT_FORMATS:
            return jsonify({"error": f"期望格式 {fmt} 不在支持列表内"}), 400
        key = folder.lower()
        if key in seen:
            return jsonify({"error": f"监听文件夹重复：{folder}"}), 400
        seen.add(key)
        rules.append({"id": len(rules) + 1, "folder": folder, "format": fmt,
                      "auto_convert": bool(item.get("auto_convert")),
                      "recursive": item.get("recursive") is True})

    if "interval" in body:
        try:
            interval = int(body["interval"])
        except (TypeError, ValueError):
            return jsonify({"error": "扫描间隔必须是整数（秒）"}), 400
        if not (watcher_mod.MIN_INTERVAL <= interval <= watcher_mod.MAX_INTERVAL):
            return jsonify({"error": "扫描间隔需在 5~60 秒之间"}), 400
        data["watch_interval"] = interval

    data["watch_rules"] = rules
    settings_mod.save(data, base_dir=current_app.extensions["base_dir"])
    _watcher().scan_once()
    log.info("监听规则已保存：%d 条（含自动转换 %d 条）",
             len(rules), sum(1 for r in rules if r["auto_convert"]))
    return jsonify(_watcher().snapshot())


def _watcher():
    return current_app.extensions["watcher"]


@bp.post("/api/cancel")
def cancel_task():
    """取消排队或转换中的单个任务。"""
    body = request.get_json(silent=True) or {}
    task_id = str(body.get("task_id") or "")
    if not task_id or not _manager().request_cancel(task_id):
        return jsonify({"error": "任务不存在或已结束"}), 400
    return jsonify({"ok": True})


@bp.get("/api/task/<task_id>")
def get_task(task_id):
    """按任务 ID 查询单个任务详情（助手/外部调用方用）。"""
    _uploads, tasks = _manager().snapshot()
    for task in tasks:
        if task["id"] == task_id:
            payload = public_task(task)
            payload["output_exists"] = (
                bool(task["status"] == tasks_mod.DONE) and task["output_path"]
                and Path(task["output_path"]).is_file()
            )
            return jsonify(payload)
    return jsonify({"error": "任务不存在"}), 404


@bp.post("/api/assistant/convert")
def assistant_convert():
    """按本机绝对路径提交转换（供本地电脑助手调用）。

    body: {"paths": [绝对路径...], "format": "epub", "output_dir": "D:\\...",
           "preset"?: "default", "overwrite"?: false}

    与页面 /api/convert（需先上传）不同：源文件不复制不重复上传，直接按
    路径创建任务（复用 create_path_tasks）；多文件逐项报告 accepted /
    rejected，单个文件被拒不影响其余提交。默认不覆盖已有产物（引擎层
    对已存在输出直接 skipped）；引擎未检测到时 409 并附原因。
    仅限本机调用：现有 Host/Origin 防护（127.0.0.1）不变。
    """
    body = request.get_json(silent=True) or {}
    requested = body.get("paths")
    if not isinstance(requested, list) or not requested:
        return jsonify({"error": "paths 必须是非空列表（本机源文件绝对路径）"}), 400

    fmt = str(body.get("format") or "").strip().lower()
    if fmt not in ec.OUTPUT_FORMATS:
        choices = " / ".join(ec.OUTPUT_FORMATS)
        return jsonify({"error": f"不支持的输出格式，请从 {choices} 中选择"}), 400
    preset = str(body.get("preset") or "default")
    if preset not in ec.CONVERSION_PRESETS:
        return jsonify({"error": f"未知的转换预设: {preset}"}), 400
    overwrite = bool(body.get("overwrite"))

    data = _settings_data()
    raw_dir = str(body.get("output_dir") or data.get("output_dir") or "").strip()
    out_dir = Path(raw_dir) if raw_dir else Path(current_app.extensions["base_dir"]) / "converted"
    if not out_dir.is_absolute():
        return jsonify({"error": "输出目录必须是绝对路径"}), 400

    manager = _manager()
    if tasks_mod.path_under_roots(out_dir, [manager.upload_dir]):
        return jsonify({"error": "输出目录不能使用程序的上传目录"}), 400

    engine = manager.resolve_engine()
    if engine is None:
        return jsonify({
            "error": "未检测到 Calibre 转换引擎",
            "engine": engine_state(),
            "hint": "请先在书渡界面（或让用户）完成引擎安装；助手不代装引擎",
        }), 409

    # 逐项校验：存在的合法源 → 提交；不存在 / 扩展名不支持 → 拒绝并给原因
    valid, rejected = [], []
    for raw in requested:
        raw_str = str(raw)
        if not Path(raw_str).is_absolute():
            rejected.append({"path": raw_str, "reason": "必须是绝对路径"})
            continue
        try:
            src = Path(raw_str).resolve()
        except (TypeError, OSError):
            rejected.append({"path": raw_str, "reason": "路径无效"})
            continue
        if not src.is_file():
            rejected.append({"path": raw_str, "reason": "文件不存在"})
            continue
        if src.suffix.lower() not in ec.INPUT_EXTENSIONS:
            rejected.append({"path": raw_str, "reason": "不支持的输入格式"})
            continue
        valid.append(src)

    if not valid:
        return jsonify({"accepted": [], "rejected": rejected,
                        "error": "没有可转换的文件"}), 400

    # 输出目录存在性放行给引擎层（convert_file 会 mkdir），但需登记供 open-folder
    manager.registered_dirs.add(str(out_dir.resolve()))
    try:
        created = manager.create_path_tasks(
            valid, fmt, out_dir,
            restrict_roots=False,   # 助手场景：本机任意路径，不套监听目录限制
            overwrite=overwrite,
            preset=preset,
        )
    except ec.EngineNotFoundError:
        return jsonify({"error": "未检测到 Calibre 转换引擎", "engine": engine_state()}), 409
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    accepted = [public_task(t) for t in created]
    return jsonify({
        "accepted": accepted,
        "rejected": rejected,
        "output_dir": str(out_dir),
    }), 201


@bp.post("/api/install-engine")
def install_engine():
    """后台安装转换引擎：便携版下载解压（默认）、winget 标准版，或本地上传安装包。

    本地上传只接受 multipart（mode=local + package 文件），落盘到程序 tmp 目录；
    不接受客户端传来的任意磁盘路径。
    """
    base = current_app.extensions["base_dir"]
    if request.content_type and "multipart/form-data" in request.content_type:
        mode = str(request.form.get("mode") or "local")
        if mode != "local":
            return jsonify({"error": "multipart 仅支持 mode=local"}), 400
        f = request.files.get("package")
        if f is None or not f.filename:
            return jsonify({"error": "请选择已下载的 Calibre 便携安装包"}), 400
        if not str(f.filename).lower().endswith(".exe"):
            return jsonify({"error": "安装包须为 .exe 文件"}), 400
        dest = Path(base) / "tmp" / f"calibre-local-{uuid.uuid4().hex[:8]}.exe"
        dest.parent.mkdir(parents=True, exist_ok=True)
        f.save(dest)
        started = installer.EngineInstaller(base).start("local", package_path=str(dest))
        if not started:
            # 已有安装任务：本次上传的副本不再使用，立即清理
            dest.unlink(missing_ok=True)
    else:
        body = request.get_json(silent=True) or {}
        mode = str(body.get("mode") or "portable")
        if mode not in ("portable", "winget"):
            return jsonify({"error": "未知的安装方式"}), 400
        if mode == "winget" and shutil.which("winget") is None:
            return jsonify({"error": "本机没有 winget，请下载便携版引擎或到官网手动安装"}), 400
        started = installer.EngineInstaller(base).start(mode)
    if not started:
        return jsonify({"error": "已有安装任务在进行中"}), 409
    log.info("开始安装引擎（%s）", mode)
    return jsonify({"ok": True, "install": installer.install_state()}), 202


@bp.post("/api/create-shortcut")
def create_shortcut():
    """在用户桌面创建指向本程序的快捷方式（仅打包版有意义）。"""
    if not getattr(sys, "frozen", False):
        return jsonify({"error": "仅打包版支持创建桌面快捷方式，脚本版请使用 start.bat"}), 400
    target = Path(sys.executable)
    quote = chr(39)
    ps = (
        "$ws = New-Object -ComObject WScript.Shell; "
        "$lnk = [IO.Path]::Combine([Environment]::GetFolderPath('Desktop'), "
        f"'书渡.lnk'); "
        "$s = $ws.CreateShortcut($lnk); "
        f"$s.TargetPath = '{str(target).replace(quote, quote * 2)}'; "
        f"$s.WorkingDirectory = '{str(target.parent).replace(quote, quote * 2)}'; "
        "$s.Save()"
    )
    try:
        proc = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                              capture_output=True, text=True, timeout=30,
                              encoding="utf-8", errors="replace")
    except OSError as exc:
        return jsonify({"error": f"创建快捷方式失败: {exc}"}), 500
    if proc.returncode != 0:
        return jsonify({"error": "创建快捷方式失败: " + (proc.stderr or "").strip()[-200:]}), 500
    log.info("已创建桌面快捷方式 -> %s", target)
    return jsonify({"ok": True})


def list_drives():
    """本机可用盘符（Windows，如 "C:"）；其他平台返回根目录。"""
    if sys.platform == "win32":
        return [f"{c}:" for c in string.ascii_uppercase if Path(f"{c}:/").exists()]
    return ["/"]


@bp.get("/api/browse")
def browse():
    """输出目录浏览器数据源：path 为空返回盘符列表，否则返回该目录下的子目录。"""
    raw = str(request.args.get("path") or "").strip()
    if not raw:
        suffix = "\\" if sys.platform == "win32" else ""
        return jsonify({
            "current": None,
            "parent": None,
            "entries": [{"name": drive, "path": drive + suffix} for drive in list_drives()],
        })
    path = Path(raw)
    if not path.is_absolute():
        return jsonify({"error": "路径必须是绝对路径"}), 400
    if not path.is_dir():
        return jsonify({"error": "目录不存在"}), 400
    entries = []
    try:
        for child in sorted(path.iterdir(), key=lambda item: item.name.lower()):
            if child.name.startswith((".", "$")):
                continue
            if child.is_dir():
                entries.append({"name": child.name, "path": str(child)})
    except OSError as exc:
        return jsonify({"error": f"无法读取目录: {exc}"}), 400
    parent = str(path.parent) if path.parent != path else None
    return jsonify({"current": str(path), "parent": parent, "entries": entries})


@bp.post("/api/watch-convert")
def watch_convert():
    """按监听规则将违规源路径直接提交为转换任务，不复制进上传目录。"""
    body = request.get_json(silent=True) or {}
    requested = body.get("paths")
    if not isinstance(requested, list) or not requested:
        return jsonify({"error": "paths 不能为空"}), 400
    snap = _watcher().scan_once()
    known = {}
    for violation in snap.get("violations", []):
        if violation.get("kind") == "wrong_format":
            known[Path(violation["path"]).resolve()] = violation.get("rule_format")
    grouped = {}
    for raw in requested:
        try:
            path = Path(raw).resolve()
        except (TypeError, OSError):
            return jsonify({"error": f"无效路径：{raw}"}), 400
        if path not in known:
            return jsonify({"error": f"仅支持一键转换监听到的不符文件：{raw}"}), 400
        grouped.setdefault(known[path], []).append(path)
    data = _settings_data()
    raw_dir = str(body.get("output_dir") or data.get("output_dir") or "").strip()
    out_dir = Path(raw_dir) if raw_dir else Path(current_app.extensions["base_dir"]) / "converted"
    if not out_dir.is_absolute():
        return jsonify({"error": "输出目录必须是绝对路径"}), 400
    manager = _manager()
    if tasks_mod.path_under_roots(out_dir, [manager.upload_dir]):
        return jsonify({"error": "输出目录不能使用程序的上传目录或其子目录"}), 400
    roots = [Path(rule["folder"]) for rule in _watcher().snapshot().get("rules", [])]
    created = []
    try:
        for fmt, paths in grouped.items():
            created.extend(manager.create_path_tasks(paths, fmt, out_dir, allowed_roots=roots))
    except ec.EngineNotFoundError:
        return jsonify({"error": "未找到 Calibre 转换引擎", "engine": engine_state()}), 409
    if not created:
        return jsonify({"error": "所选文件未创建任何转换任务（文件可能已不存在）"}), 400
    manager.registered_dirs.add(str(out_dir.resolve()))
    return jsonify({"tasks": [public_task(task) for task in created]}), 201


@bp.post("/api/remove")
def remove():
    """把上传从列表移除并删除临时文件；任务记录保留为历史。缺省清空全部可移除项。"""
    body = request.get_json(silent=True) or {}
    manager = _manager()
    requested = body.get("upload_ids")
    if requested is None:
        requested = manager.removable_upload_ids()
    removable = set(manager.removable_upload_ids())
    to_remove = [uid for uid in requested if uid in removable]
    busy = [uid for uid in requested if uid not in removable]
    manager.remove_uploads(to_remove)
    return jsonify({"removed": to_remove, "busy": busy})


@bp.post("/api/open-file")
def open_file():
    """用系统默认程序打开一个已登记的输出文件（仅限服务端转换成功过的文件）。"""
    body = request.get_json(silent=True) or {}
    raw = str(body.get("path") or "").strip()
    if not raw:
        return jsonify({"error": "缺少 path 参数"}), 400
    try:
        path = Path(raw).resolve()
    except OSError:
        return jsonify({"error": "路径无效"}), 400
    manager = _manager()
    if str(path) not in manager.registered_files:
        return jsonify({"error": "只能打开本程序转换产生的输出文件"}), 403
    if not path.is_file():
        return jsonify({"error": "文件不存在"}), 404
    open_with_system(path)
    return jsonify({"ok": True})


def open_with_system(path):
    """用系统默认程序打开文件/目录。"""
    if sys.platform == "win32":
        os.startfile(path)  # noqa: S606 - 本机工具打开用户已登记路径
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


@bp.post("/api/open-folder")
def open_folder():
    """调用系统文件管理器打开输出目录（仅限服务层已登记的目录）。"""
    body = request.get_json(silent=True) or {}
    raw = str(body.get("path") or "").strip()
    if not raw:
        return jsonify({"error": "缺少 path 参数"}), 400
    try:
        path = Path(raw).resolve()
    except OSError:
        return jsonify({"error": "路径无效"}), 400
    manager = _manager()
    registered = {str(Path(item).resolve()) for item in manager.registered_dirs}
    if str(path) not in registered:
        return jsonify({"error": "只能打开程序登记过的输出目录"}), 403
    if not path.is_dir():
        return jsonify({"error": "目录不存在，请先完成一次转换"}), 404
    open_with_system(path)
    return jsonify({"ok": True})


@bp.get("/api/settings")
def get_settings():
    data = _settings_data()
    return jsonify({**public_settings(data), "engine": engine_state()})


@bp.post("/api/settings")
def post_settings():
    """读取或保存设置：默认输出目录、引擎路径、上传大小上限。"""
    body = request.get_json(silent=True) or {}
    data = _settings_data()

    if "output_dir" in body:
        value = str(body["output_dir"] or "").strip()
        if value and not Path(value).is_absolute():
            return jsonify({"error": "输出目录必须是绝对路径"}), 400
        data["output_dir"] = value

    if "engine_path" in body:
        value = str(body["engine_path"] or "").strip()
        if value and not Path(value).is_file():
            return jsonify({"error": "指定的引擎文件不存在，请确认路径"}), 400
        data["engine_path"] = value

    if "upload_limit_mb" in body:
        try:
            limit = int(body["upload_limit_mb"])
        except (TypeError, ValueError):
            return jsonify({"error": "上传上限必须是整数（MB）"}), 400
        if not (settings_mod.MIN_UPLOAD_LIMIT_MB <= limit <= settings_mod.MAX_UPLOAD_LIMIT_MB):
            return jsonify({"error": "上传上限需在 1~4096 MB 之间"}), 400
        data["upload_limit_mb"] = limit

    if data["output_dir"]:
        try:
            Path(data["output_dir"]).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return jsonify({"error": f"输出目录不可用: {exc}"}), 400

    settings_mod.save(data, base_dir=current_app.extensions["base_dir"])
    current_app.config["MAX_CONTENT_LENGTH"] = data["upload_limit_mb"] * 1024 * 1024

    manager = _manager()
    if data["output_dir"]:
        manager.registered_dirs.add(str(Path(data["output_dir"]).resolve()))
    _watcher()._skip_roots = [str(Path(data["output_dir"]).resolve())] if data["output_dir"] else []
    log.info("设置已保存：输出目录=%r 引擎路径=%r 上传上限=%dMB",
             data["output_dir"], data["engine_path"], data["upload_limit_mb"])
    return jsonify({**public_settings(data), "engine": engine_state()})
