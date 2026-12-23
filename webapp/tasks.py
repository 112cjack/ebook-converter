# -*- coding: utf-8 -*-
"""任务队列与后台 worker。

每个上传文件对应一个上传记录；每次提交转换为其创建一个任务，
任务在内存字典中保存（即本次运行期间的转换历史，程序重启后清空）。
监听自动转换按源文件路径直接建任务（upload_id 为 None），不复制进上传目录。
单 worker 线程从 FIFO 队列逐个取任务，以子进程调用引擎层
ebook_converter.convert_file，本模块只做调度、重名判定与状态管理。
"""

import logging
import os
import queue
import threading
import time
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable, Optional

import ebook_converter as ec
from . import convertlog
from . import ocr as ocr_mod

log = logging.getLogger("ebook-converter")

# 任务状态机：queued -> converting -> done / failed / skipped / cancelled
QUEUED = "queued"
CONVERTING = "converting"
DONE = "done"
FAILED = "failed"
SKIPPED = "skipped"
CANCELLED = "cancelled"

STATUS_LABEL = {
    QUEUED: "排队中",
    CONVERTING: "转换中",
    DONE: "已完成",
    FAILED: "失败",
    SKIPPED: "已跳过",
    CANCELLED: "已取消",
}

# 引擎层与系统层错误 -> 通俗文案（引擎原始报错保留在 error_detail 供排查）
FRIENDLY_ERROR = "文件可能已损坏或受版权保护（DRM），暂不支持转换"


class OcrTaskCancelled(Exception):
    """OCR 任务被用户取消（worker 内部信号）。"""


# 主名截断阈值：保证 tmp 路径 + 输出路径不超出 Windows MAX_PATH（260 字符）
MAX_FILENAME_STEM = 80


def safe_filename(name):
    """清洗上传文件名：去路径成分与 Windows 非法字符，超长主名截断，保留中文与扩展名。

    返回 (清洗后的名字, 是否发生了截断)。
    """
    name = Path(str(name).replace("\\", "/")).name
    cleaned = "".join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*')
    cleaned = cleaned.strip() or "未命名"
    stem, dot, ext = cleaned.rpartition(".")
    if dot and 0 < len(ext) <= 10:
        if len(stem) > MAX_FILENAME_STEM:
            return stem[:MAX_FILENAME_STEM] + dot + ext, True
    elif len(cleaned) > MAX_FILENAME_STEM:
        return cleaned[:MAX_FILENAME_STEM], True
    return cleaned, False


def path_under_roots(path, roots):
    """判断 path 是否落在任一 root 目录之下（含 root 自身文件）。"""
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    for root in roots:
        try:
            resolved.relative_to(Path(root).resolve())
            return True
        except (ValueError, OSError):
            continue
    return False


class TaskManager:
    """上传记录、转换任务与串行 worker 的唯一持有者。"""

    def __init__(self, upload_dir, engine_resolver=None, base_dir=None, ocr_runner=None):
        self.upload_dir = Path(upload_dir)
        self._base_dir = Path(base_dir) if base_dir else self.upload_dir.parent
        self.uploads = {}       # upload_id -> 上传记录
        self.tasks = {}         # task_id -> 任务记录
        self.upload_order = []  # 保持列表展示顺序
        self.task_order = []
        self.registered_dirs = set()  # open-folder 只接受这里登记过的目录
        self.registered_files = set()  # open-file 只接受这里登记过的输出文件
        self._queue = queue.Queue()
        self._seen_dst = {}     # 仅成功发布才登记目标的来源
        self._sources = set()   # 已提交的本地源文件，禁止被其他任务替换
        self._cancel_requests = set()  # 请求取消的任务 id（worker 通过 cancel_check 轮询）
        self._lock = threading.RLock()
        self.resolve_engine = engine_resolver or (lambda: ec.find_engine())
        self._ocr_runner = ocr_runner  # 测试注入假识别函数；None 用真实 OCR
        worker = threading.Thread(target=self._work_loop, daemon=True, name="convert-worker")
        worker.start()
        self._worker = worker

    # ── 上传 ──

    def store_upload(self, filename, data=None, stream=None):
        """保存上传文件。data=bytes 或 stream=可读对象（二选一）。"""
        if (data is None) == (stream is None):
            raise ValueError("store_upload 需要且仅需要 data 或 stream 之一")
        ext = Path(filename).suffix.lower()
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        safe_name, truncated = safe_filename(filename)
        stored = uuid.uuid4().hex[:8] + "_" + safe_name
        stored_path = self.upload_dir / stored
        partial = self.upload_dir / (stored + ".partial")
        size = 0
        try:
            with open(partial, "wb") as fh:
                if data is not None:
                    fh.write(data)
                    size = len(data)
                else:
                    while True:
                        chunk = stream.read(1024 * 64)
                        if not chunk:
                            break
                        fh.write(chunk)
                        size += len(chunk)
            if size == 0:
                partial.unlink(missing_ok=True)
                raise ValueError("文件内容为空")
            partial.replace(stored_path)
        except Exception:
            partial.unlink(missing_ok=True)
            stored_path.unlink(missing_ok=True)
            raise
        record = {
            "id": uuid.uuid4().hex[:12],
            "name": safe_name,
            "stored_name": stored,
            "size": size,
            "format": ext.lstrip("."),
            "removed": False,
            "truncated": truncated,
            "scanned_pdf": ext == ".pdf" and ec.pdf_has_text_layer(stored_path) is False,
        }
        with self._lock:
            self.uploads[record["id"]] = record
            self.upload_order.append(record["id"])
        self.registered_dirs.add(str(self.upload_dir))
        return record

    def removable_upload_ids(self):
        """可移除的上传：未被移除、且没有转换中的任务（排队中的允许移除）。"""
        with self._lock:
            busy = {t["upload_id"] for t in self.tasks.values() if t["status"] == CONVERTING}
            return [
                uid for uid in self.upload_order
                if not self.uploads[uid]["removed"] and uid not in busy
            ]

    def remove_uploads(self, upload_ids):
        """把上传标记为已移除（列表不再显示），删除临时文件；任务记录保留为历史。"""
        with self._lock:
            for uid in upload_ids:
                record = self.uploads.get(uid)
                if record is None or record["removed"]:
                    continue
                record["removed"] = True
                # 若还有排队任务（并发窗口内），置为跳过，worker 不会再执行
                for task in self.tasks.values():
                    if task["upload_id"] == uid and task["status"] == QUEUED:
                        task["status"] = SKIPPED
                        task["message"] = "已从列表移除"
            removed = [self.uploads[uid] for uid in upload_ids if uid in self.uploads]
        for record in removed:
            (self.upload_dir / record["stored_name"]).unlink(missing_ok=True)

    def upload_path(self, record):
        return self.upload_dir / record["stored_name"]

    # ── 任务创建 ──

    def create_tasks(self, upload_ids, target_format, output_dir, overwrite=False, preset="default"):
        """先验证整批上传与目标，再按源文件、格式顺序一次入队。"""
        raw = [target_format] if isinstance(target_format, str) else target_format
        if not isinstance(raw, list) or not raw or not all(isinstance(f, str) for f in raw):
            raise ValueError("请指定非空的输出格式列表")
        formats = list(dict.fromkeys(f.strip().lower() for f in raw))
        if any(f not in ec.OUTPUT_FORMATS for f in formats):
            raise ValueError("不支持的输出格式，请从 " + " / ".join(ec.OUTPUT_FORMATS) + " 中选择")
        if not isinstance(preset, str) or preset not in ec.CONVERSION_PRESETS:
            raise ValueError(f"未知的转换预设: {preset}")
        if not isinstance(upload_ids, list) or not upload_ids or not all(isinstance(i, str) for i in upload_ids):
            raise ValueError("没有可转换的文件，请先上传并选择文件")
        out_dir = Path(output_dir)
        if not out_dir.is_absolute():
            raise ValueError("输出目录必须是绝对路径")
        out_dir = out_dir.resolve()
        if path_under_roots(out_dir, [self.upload_dir]):
            raise ValueError("输出目录不能使用程序的上传目录")
        engine = self.resolve_engine()
        created = []
        targets = set()
        with self._lock:
            for uid in dict.fromkeys(upload_ids):
                record = self.uploads.get(uid)
                if record is None or record["removed"] or not self.upload_path(record).is_file():
                    raise ValueError("所选文件不存在或已移除")
                for fmt in formats:
                    dst = out_dir / (Path(record["name"]).stem + "." + fmt)
                    key = dst.name.casefold()
                    if key in targets or dst.is_dir() or dst.is_symlink() or dst.is_reserved():
                        raise ValueError(f"输出文件冲突：{dst.name}")
                    targets.add(key)
                    created.append(self._conversion(self.upload_path(record), dst, overwrite,
                                                    preset, record))
            if any(p.exists() and not p.is_dir() for p in (out_dir, *out_dir.parents)):
                raise ValueError("输出目录不可用")
            if engine is None:
                raise ec.EngineNotFoundError("未检测到 Calibre，请先安装或在设置中指定路径")
            if any(t["status"] == QUEUED for t in created):
                out_dir.mkdir(parents=True, exist_ok=True)
            self.registered_dirs.add(str(out_dir))
            self._enqueue(created)
        log.info("创建 %d 个转换任务（目标 %s，覆盖=%s）", len(created), formats, overwrite)
        return created

    @staticmethod
    def _conversion(src, dst, overwrite, preset, record=None):
        fmt = dst.suffix[1:]
        source_format = record["format"] if record else src.suffix[1:].lower()
        now = time.time()
        skip = source_format == fmt
        return {
            "id": uuid.uuid4().hex[:12], "kind": "convert",
            "upload_id": record["id"] if record else None,
            "name": record["name"] if record else src.name, "src_path": str(src),
            "format_in": source_format, "format_out": fmt,
            "status": SKIPPED if skip else QUEUED, "progress": 0,
            "message": f"源文件已是 {fmt} 格式，无需转换" if skip else None,
            "error": None, "error_detail": None,
            "output_path": str(dst), "output_dir": str(dst.parent),
            "overwrite": overwrite, "preset": preset, "created_at": now,
            "started_at": None, "finished_at": now if skip else None,
        }

    def _enqueue(self, created):
        for task in created:
            self.tasks[task["id"]] = task
            self.task_order.append(task["id"])
            if task["status"] != FAILED:
                self._sources.add(Path(task["src_path"]))
            if task["status"] == QUEUED:
                self._queue.put(task["id"])

    def create_path_tasks(self, paths, target_format, output_dir, allowed_roots=None,
                          overwrite=False, preset="default", restrict_roots=True, *,
                          device_id: Optional[str] = None, guard: Optional[Callable[[], bool]] = None):
        """为源文件按绝对路径创建转换任务（不复制进上传目录）。

        allowed_roots 是目录列表；restrict_roots=True 时 roots 之外的路径只建
        failed 任务并说明原因，不入队、不调用转换；restrict_roots=False 表示
        不做目录限制（本地助手按任意本机路径提交），仅校验文件存在与格式。
        源格式与目标格式相同的文件直接建 skipped 任务；返回创建的任务列表。
        """
        if target_format not in ec.OUTPUT_FORMATS:
            raise ValueError(f"不支持的输出格式: {target_format}")
        if preset not in ec.CONVERSION_PRESETS:
            raise ValueError(f"未知的转换预设: {preset}")
        engine = self.resolve_engine()
        if engine is None:
            raise ec.EngineNotFoundError("未检测到 Calibre，请先安装或在设置中指定路径")

        out_dir = Path(output_dir)
        created = []
        with self._lock:
            for raw in paths:
                src = Path(raw)
                dst = out_dir / (src.stem + "." + target_format)
                task = self._conversion(src.resolve(), dst, overwrite, preset)
                if device_id is not None:
                    task.update(source="usb", device_id=device_id)
                if guard is not None:
                    task["guard"] = guard
                if restrict_roots and not path_under_roots(src, allowed_roots or []):
                    task.update(status=FAILED, error="源文件不在监听目录内", finished_at=time.time())
                created.append(task)
            self._enqueue(created)
        if created:
            log.info("按路径创建 %d 个转换任务（目标 %s）", len(created), target_format)
        return created

    def request_cancel(self, task_id):
        """排队任务立即取消；运行中的任务由 worker 在发布之前确认。"""
        with self._lock:
            task = self.tasks.get(task_id)
            if task is None or task["status"] not in (QUEUED, CONVERTING):
                return False
            if task["status"] == QUEUED:
                self._finish(task_id, CANCELLED, message="已取消")
                return True
            self._cancel_requests.add(task_id)
            log.info("请求取消任务：%s", task["name"])
            return True

    # ── OCR 通道（V1.6）──

    def create_ocr_tasks(self, paths, output_dir, allowed_roots=None,
                         overwrite=False, ocr_runner=None):
        """为扫描版 PDF 按绝对路径创建 OCR 任务（与 create_path_tasks 同形校验）。

        paths 必须是已存在的 .pdf 绝对路径；allowed_roots 之外的路径只建 failed
        任务不入队（沿用监听通道护栏）。ocr_runner 供测试注入假识别函数，
        签名同 webapp.ocr.ocr_pdf_to_pages。
        """
        out_dir = Path(output_dir)
        created = []
        with self._lock:
            for raw in paths:
                src = Path(raw)
                now = time.time()
                name = src.name
                task = {
                    "id": uuid.uuid4().hex[:12],
                    "kind": "ocr",
                    "upload_id": None,
                    "name": name,
                    "src_path": str(src.resolve()) if src.exists() else str(src),
                    "format_in": "pdf",
                    "format_out": "epub",
                    "status": QUEUED,
                    "progress": 0,
                    "message": None,
                    "error": None,
                    "error_detail": None,
                    "output_path": str(out_dir / (src.stem + "_ocr.epub")),
                    "output_dir": str(out_dir),
                    "overwrite": overwrite,
                    "preset": "default",
                    "created_at": now,
                    "started_at": None,
                    "finished_at": None,
                }
                if not src.is_absolute() or not src.is_file():
                    task["status"] = FAILED
                    task["error"] = "源文件不存在或不是文件"
                    task["finished_at"] = now
                elif src.suffix.lower() != ".pdf":
                    task["status"] = FAILED
                    task["error"] = "OCR 仅支持 PDF 文件"
                    task["finished_at"] = now
                elif allowed_roots is not None and not path_under_roots(src, allowed_roots):
                    task["status"] = FAILED
                    task["error"] = "源文件不在允许的目录内"
                    task["finished_at"] = now
                created.append(task)
            self._enqueue(created)
        if created:
            log.info("按路径创建 %d 个 OCR 任务", len(created))
        return created

    def _run_ocr_task(self, task_id):
        """OCR 任务执行体：预检 → 逐页识别 → 生成 EPUB（worker 队列同款收尾）。"""
        task = self.tasks[task_id]

        runner = self._ocr_runner
        if runner is None:
            runner = ocr_mod.ocr_pdf_to_pages

        dst = Path(task["output_path"])
        try:
            if not ocr_mod.ocr_available():
                raise ocr_mod.OcrDependencyError(
                    "OCR 组件不可用：本机未安装 PaddleOCR，"
                    "请使用源码版并安装 paddlepaddle 与 paddleocr")

            preflight = ocr_mod.preflight_scan_pdf(task["src_path"])
            if not preflight["ok"]:
                reason = preflight["reason"]
                if reason == "two_column":
                    raise ocr_mod.OcrLayoutError(
                        "检测到双栏排版，暂不支持（当前支持单栏印刷版）")
                if reason == "blank":
                    raise ocr_mod.OcrLayoutError(
                        "页面空白或无法识别内容，请确认是有效的扫描版 PDF")
                raise ocr_mod.OcrLayoutError(
                    "页面过度模糊，识别质量无法保证，请更换更清晰的扫描件")

            total_holder = {"total": 0}

            def on_progress(current, total):
                total_holder["total"] = total
                task["progress"] = max(0, min(100, int(current * 100 / max(1, total))))

            def cancel_check():
                return task_id in self._cancel_requests

            page_texts = runner(task["src_path"], on_progress=on_progress,
                                cancel_check=cancel_check)
            if cancel_check():
                raise OcrTaskCancelled()

            total = total_holder["total"] or len(page_texts)
            dst.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=dst.parent, prefix=".ocr-") as staging:
                result = ocr_mod.pages_to_epub(page_texts, Path(staging) / dst.name,
                                               title=Path(task["name"]).stem)
                self._publish(task, result, f"OCR 完成，共 {total} 页")
        except OcrTaskCancelled:
            self._finish(task_id, CANCELLED, message="已取消")
        except ocr_mod.OcrCancelled:
            self._finish(task_id, CANCELLED, message="已取消")
        except ocr_mod.OcrLayoutError as exc:
            self._finish(task_id, FAILED, error=str(exc))
        except ocr_mod.OcrDependencyError as exc:
            self._finish(task_id, FAILED, error=str(exc))
        except Exception as exc:  # noqa: BLE001  worker 兜底，内部错误落任务
            log.exception("OCR 任务失败：%s", task["name"])
            self._finish(task_id, FAILED,
                         error="OCR 识别失败，请重试或更换文件",
                         error_detail=str(exc))

    def _finish(self, task_id, status, message=None, error=None, error_detail=None):
        with self._lock:
            task = self.tasks.get(task_id)
            if task is None or task["status"] not in (CONVERTING, QUEUED):
                return
            if task_id in self._cancel_requests:
                status, message, error, error_detail = CANCELLED, "已取消", None, None
            task.update(message=message, error=error, error_detail=error_detail,
                        finished_at=time.time(), status=status)
        log.info("任务结束 [%s] %s：%s", STATUS_LABEL[status], task["name"],
                 message or error or "")
        try:
            convertlog.append_log(
                Path(self._base_dir),
                "\t".join([
                    str(int(time.time())),
                    str(task.get("name") or ""),
                    f"{task.get('format_in') or ''}→{task.get('format_out') or ''}",
                    str(STATUS_LABEL.get(status, status)),
                    str(task.get("output_path") or ""),
                ]),
            )
        except Exception:
            pass

    # ── worker ──

    def _work_loop(self):
        while True:
            task_id = self._queue.get()
            try:
                with self._lock:
                    task = self.tasks.get(task_id)
                    if task is None or task["status"] != QUEUED:
                        continue
                    task.update(status=CONVERTING, started_at=time.time())
                if task.get("kind") == "ocr":
                    self._run_ocr_task(task_id)
                else:
                    self._run_task(task_id)
            except Exception as exc:  # worker 线程绝不退出，内部错误落到任务上
                if task["status"] == CONVERTING and self._cancelled(task):
                    self._finish(task_id, CANCELLED, message="已取消")
                elif task["status"] == CONVERTING:
                    self._finish(task_id, FAILED, error=f"内部错误: {exc}")
                else:
                    log.exception("任务收尾失败：%s", task_id)
            finally:
                self._cancel_requests.discard(task_id)
                if task is not None:
                    task.pop("guard", None)
                self._queue.task_done()

    def _cancelled(self, task):
        task_id = task["id"]
        if task_id in self._cancel_requests:
            return True
        guard = task.get("guard")
        if guard is not None:
            try:
                if guard():
                    return False
            except Exception:
                log.exception("设备校验失败，取消任务：%s", task_id)
            # 即使在引擎返回前设备重新连接，本次转换也不可再发布。
            self._cancel_requests.add(task_id)
            return True
        return False

    def _conflict(self, task, dst):
        if path_under_roots(dst.parent, [self.upload_dir]):
            return "输出目录不能使用程序的上传目录或其子目录"
        if dst.is_symlink() or dst.resolve() in self._sources:
            return "输出与源文件或链接冲突"
        if dst.exists():
            owner = self._seen_dst.get(dst.resolve())
            if owner and owner != (task["src_path"], task.get("device_id")):
                return "输出与其他源文件的成功产物重名"
            if not task["overwrite"] or not dst.is_file():
                return "输出已存在"
        return None

    def _publish(self, task, staged, message):
        """guard 可调用外部代码，不持锁调用；取消与最终发布共用同一把锁。"""
        task_id = task["id"]
        dst = Path(task["output_path"])
        files = [(staged, dst)]
        if task["kind"] == "ocr":
            files.append((staged.with_suffix(".txt"), dst.with_suffix(".txt")))
        cancelled = self._cancelled(task)
        with self._lock:
            if cancelled or task_id in self._cancel_requests:
                self._finish(task_id, CANCELLED, message="已取消")
                return
            for src, target in files:
                conflict = self._conflict(task, target)
                if conflict:
                    self._finish(task_id, SKIPPED, message=conflict)
                    return
                if src.is_symlink() or not src.is_file() or not src.stat().st_size:
                    self._finish(task_id, FAILED, error="转换引擎未产生有效输出文件")
                    return
            for src, target in files:
                try:
                    if task["overwrite"]:
                        src.replace(target)
                    elif os.name == 'nt':
                        src.rename(target)
                    else:
                        # POSIX rename 会覆盖目标；硬链接只在目标不存在时原子创建。
                        os.link(src, target)
                except FileExistsError:
                    self._finish(task_id, SKIPPED, message="输出已存在")
                    return
                self._seen_dst[target.resolve()] = (task["src_path"], task.get("device_id"))
            self.registered_files.add(str(dst.resolve()))
            self._finish(task_id, DONE, message=message)

    def _run_task(self, task_id):
        task = self.tasks[task_id]
        if self._cancelled(task):
            self._finish(task_id, CANCELLED, message="已取消")
            return
        dst = Path(task["output_path"])
        conflict = self._conflict(task, dst)
        if conflict:
            self._finish(task_id, SKIPPED, message=conflict)
            return

        warning = task.get("warning") or ""
        if task["format_in"] == "pdf":
            if ec.pdf_has_text_layer(task["src_path"]) is False:
                warning = ec.SCANNED_PDF_WARNING

        engine = self.resolve_engine()
        if engine is None:
            self._finish(task_id, FAILED, error="未检测到 Calibre，请先安装或在设置中指定路径")
            return

        def on_progress(pct):
            task["progress"] = max(0, min(100, int(pct)))

        options = ec.CONVERSION_PRESETS.get(task.get("preset") or "default")

        try:
            if self._cancelled(task):
                self._finish(task_id, CANCELLED, message="已取消")
                return
            dst.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=dst.parent, prefix=".convert-") as staging:
                staged = Path(staging) / dst.name
                if self._cancelled(task):
                    self._finish(task_id, CANCELLED, message="已取消")
                    return
                status, message = ec.convert_file(engine, task["src_path"], staged,
                                                  on_progress=on_progress,
                                                  cancel_check=lambda: self._cancelled(task),
                                                  options=options)
                if status == ec.STATUS_OK:
                    self._publish(task, staged, f"{message}；{warning}" if warning else message)
                    return
        except OSError as exc:
            if task["status"] != CONVERTING:
                log.exception("任务临时目录清理失败：%s", task_id)
            elif self._cancelled(task):
                self._finish(task_id, CANCELLED, message="已取消")
            else:
                self._finish(task_id, FAILED, error=f"转换或发布失败: {exc}")
            return

        if self._cancelled(task) or message == "已取消":
            self._finish(task_id, CANCELLED, message="已取消")
        elif status == ec.STATUS_SKIPPED:
            self._finish(task_id, SKIPPED, message=message)
        else:
            # 引擎报错尾巴映射为通俗文案，原始信息保留在 error_detail（技术方案 5.3）
            detail = self._engine_error_detail(message)
            self._finish(
                task_id, FAILED,
                error=FRIENDLY_ERROR if detail else message,
                error_detail=detail,
            )

    @staticmethod
    def _engine_error_detail(message):
        """引擎失败消息的尾巴（不含输出大小校验等已通俗的提示）。"""
        if not message:
            return None
        return message

    # ── 查询与同步 ──

    def wait_idle(self, timeout=30):
        """等待全部任务离开队列并完成（测试用）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if (self._queue.unfinished_tasks == 0
                    and all(t["status"] not in (QUEUED, CONVERTING) for t in self.tasks.values())):
                return True
            time.sleep(0.02)
        return False

    def latest_task_of(self, upload_id):
        """某个上传最新的一次转换任务（列表行展示用）。"""
        result = None
        for tid in self.task_order:
            task = self.tasks[tid]
            if task["upload_id"] == upload_id:
                result = task
        return result

    def snapshot(self):
        """返回 uploads 与 tasks 的只读视图（按创建顺序）。"""
        with self._lock:
            uploads = [dict(self.uploads[uid]) for uid in self.upload_order if uid in self.uploads]
            tasks = [dict(self.tasks[tid]) for tid in self.task_order if tid in self.tasks]
        return uploads, tasks
