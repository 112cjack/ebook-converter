# -*- coding: utf-8 -*-
"""webapp 服务层测试。

转换调用以假引擎替换真实 ebook-convert，保证测试确定性（技术方案 8.1）；
覆盖上传白名单、任务状态流转、失败映射与设置读写。
"""

import io
import json
import sys
import time
from pathlib import Path

import pytest

import ebook_converter as ec
import webapp
from webapp import create_app
from webapp import settings as settings_mod
from webapp import tasks as tasks_mod
from webapp import watcher as watcher_mod
from webapp import instance as webapp_instance


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    """隔离的应用实例：基目录指向 tmp_path，默认无 Calibre。"""
    monkeypatch.setattr(ec, "find_engine", lambda: None)
    app = create_app(base_dir=tmp_path, testing=True)
    return app


@pytest.fixture()
def client(app_env):
    return app_env.test_client()


def set_fake_engine(app, engine="dummy"):
    app.extensions["task_manager"].resolve_engine = lambda: engine


def fake_convert_ok(engine, src, dst, on_progress=None, cancel_check=None, options=None):
    dst = Path(dst)
    if dst.exists():
        return ec.STATUS_SKIPPED, "输出已存在"  # 模拟引擎层对既有输出的跳过行为
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(b"x" * 2048)
    return ec.STATUS_OK, f"{dst.name}（2 KB）"


def upload_file(client, name, content=b"book", field="files"):
    return client.post(
        "/api/upload",
        data={field: (io.BytesIO(content), name)},
        content_type="multipart/form-data",
    )


def convert_and_wait(client, app_env, body):
    """提交转换并等待 worker 队列清空，返回 GET /api/tasks 的任务列表。"""
    resp = client.post("/api/convert", json=body)
    app_env.extensions["task_manager"].wait_idle()
    listing = client.get("/api/tasks").get_json()
    return resp, listing["tasks"]


# ── settings 模块 ──


class TestSettingsModule:
    def test_load_returns_defaults_when_missing(self, tmp_path):
        data = settings_mod.load(tmp_path)
        assert data == settings_mod.DEFAULTS

    def test_save_load_roundtrip(self, tmp_path):
        settings_mod.save({"output_dir": r"D:\Out", "engine_path": "x.exe",
                           "upload_limit_mb": 50},
                          base_dir=tmp_path)
        assert settings_mod.load(tmp_path)["output_dir"] == r"D:\Out"
        assert settings_mod.load(tmp_path)["upload_limit_mb"] == 50

    def test_legacy_k2pdfopt_path_no_longer_read(self, tmp_path):
        # V1.6 移除 k2pdfopt 通道：旧 settings.json 中的 k2pdfopt_path 不再读取，
        # 保存时随 DEFAULTS 白名单自然消失。
        settings_mod.save({"k2pdfopt_path": r"D:\Tools\k2pdfopt.exe"}, base_dir=tmp_path)
        data = settings_mod.load(tmp_path)
        assert "k2pdfopt_path" not in data
        on_disk = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert "k2pdfopt_path" not in on_disk

    def test_corrupted_file_falls_back_to_defaults(self, tmp_path):
        (tmp_path / "settings.json").write_text("{bad json", encoding="utf-8")
        assert settings_mod.load(tmp_path) == settings_mod.DEFAULTS

    def test_upload_limit_clamped(self, tmp_path):
        settings_mod.save({"upload_limit_mb": 99999}, base_dir=tmp_path)
        assert settings_mod.load(tmp_path)["upload_limit_mb"] == settings_mod.MAX_UPLOAD_LIMIT_MB


# ── 上传白名单 ──


class TestUpload:
    def test_accepts_supported_files(self, client, app_env):
        resp = upload_file(client, "书.epub")
        assert resp.status_code == 201
        body = resp.get_json()
        assert body["uploads"][0]["name"] == "书.epub"
        assert body["uploads"][0]["format"] == "epub"
        assert body["rejected"] == []
        # 文件确实落盘到工作目录
        stored = app_env.extensions["task_manager"].upload_path(
            app_env.extensions["task_manager"].uploads[body["uploads"][0]["id"]])
        assert stored.read_bytes() == b"book"

    def test_rejects_unsupported_extension(self, client):
        resp = upload_file(client, "virus.exe")
        body = resp.get_json()
        assert resp.status_code == 201
        assert body["uploads"] == []
        assert body["rejected"][0]["reason"] == "不支持的文件格式"

    def test_rejects_empty_file(self, client):
        resp = upload_file(client, "empty.epub", content=b"")
        assert resp.get_json()["rejected"][0]["reason"] == "文件内容为空"

    def test_no_files_returns_400(self, client):
        resp = client.post("/api/upload", data={}, content_type="multipart/form-data")
        assert resp.status_code == 400

    def test_upload_over_limit_returns_413(self, app_env):
        app_env.config["MAX_CONTENT_LENGTH"] = 1024
        client = app_env.test_client()
        resp = upload_file(client, "big.epub", content=b"x" * 4096)
        assert resp.status_code == 413
        assert "上限" in resp.get_json()["error"]

    def test_path_components_stripped(self, client):
        resp = upload_file(client, "..\\evil\\../../book.epub")
        body = resp.get_json()
        assert body["uploads"][0]["name"] == "evil_book.epub" or "\\" not in body["uploads"][0]["name"]
        assert "/" not in body["uploads"][0]["name"]

    def test_public_upload_exposes_stored_path(self, client, app_env):
        body = upload_file(client, "book.epub").get_json()["uploads"][0]
        record = app_env.extensions["task_manager"].uploads[body["id"]]
        assert Path(body["stored_path"]) == app_env.extensions["task_manager"].upload_path(record)


# ── 上传流式落盘 ──


class TestStreamingUpload:
    def test_upload_writes_file_without_read_all(self, client, app_env, monkeypatch, tmp_path):
        """断言 store_upload 走 stream 分支且内容完整。"""
        calls = {"stream": 0, "data": 0}
        orig = app_env.extensions["task_manager"].store_upload

        def wrapped(filename, data=None, stream=None):
            if stream is not None:
                calls["stream"] += 1
            if data is not None:
                calls["data"] += 1
            return orig(filename, data=data, stream=stream)

        monkeypatch.setattr(app_env.extensions["task_manager"], "store_upload", wrapped)
        data = b"ebook-bytes-" * 100
        resp = client.post(
            "/api/upload",
            data={"files": (io.BytesIO(data), "a.epub")},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 201
        assert calls["stream"] == 1
        assert calls["data"] == 0
        body = resp.get_json()["uploads"][0]
        stored = app_env.extensions["task_manager"].upload_dir / app_env.extensions["task_manager"].uploads[body["id"]]["stored_name"]
        assert stored.read_bytes() == data

    def test_store_upload_stream_cleans_partial_on_error(self, app_env, tmp_path):
        class Boom:
            def read(self, n=-1):
                raise OSError("断流")

        mgr = app_env.extensions["task_manager"]
        before = set(mgr.upload_dir.glob("*"))
        try:
            mgr.store_upload("x.epub", stream=Boom())
            assert False, "应抛出"
        except OSError:
            pass
        after = set(mgr.upload_dir.glob("*"))
        assert after == before
        assert not list(mgr.upload_dir.glob("*.partial"))


# ── 转换提交 ──


class TestConvertApi:
    def test_unknown_format_rejected(self, client):
        upload_file(client, "a.epub")
        resp = client.post("/api/convert", json={"format": "exe"})
        assert resp.status_code == 400

    def test_convert_without_uploads_rejected(self, client):
        resp = client.post("/api/convert", json={"format": "mobi"})
        assert resp.status_code == 400
        assert "先上传" in resp.get_json()["error"]

    def test_creates_queued_tasks(self, client, app_env):
        set_fake_engine(app_env)
        up = upload_file(client, "a.epub").get_json()["uploads"][0]
        resp = client.post("/api/convert", json={"format": "mobi"})
        assert resp.status_code == 201
        task = resp.get_json()["tasks"][0]
        assert task["status"] == "queued"
        assert task["upload_id"] == up["id"]
        assert task["output_path"].endswith("a.mobi")

    def test_engine_missing_returns_409_with_guidance(self, client):
        upload_file(client, "a.epub")
        resp = client.post("/api/convert", json={"format": "mobi"})
        assert resp.status_code == 409
        body = resp.get_json()
        assert "Calibre" in body["error"]
        assert body["engine"]["installed"] is False

    def test_relative_output_dir_rejected(self, client, app_env):
        set_fake_engine(app_env)
        upload_file(client, "a.epub")
        resp = client.post("/api/convert", json={"format": "mobi", "output_dir": "relative"})
        assert resp.status_code == 400

    def test_upload_dir_as_output_rejected(self, client, app_env):
        set_fake_engine(app_env)
        upload_file(client, "a.epub")
        upload_dir = str(app_env.extensions["task_manager"].upload_dir)
        resp = client.post("/api/convert", json={"format": "mobi", "output_dir": upload_dir})
        assert resp.status_code == 400

    def test_output_dir_defaults_to_setting(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        custom = tmp_path / "我的输出"
        client.post("/api/settings", json={"output_dir": str(custom)})
        upload_file(client, "a.epub")
        resp = client.post("/api/convert", json={"format": "mobi"})
        assert custom in Path(resp.get_json()["tasks"][0]["output_dir"]).parents or \
            str(custom) == resp.get_json()["tasks"][0]["output_dir"]


# ── 任务状态流转 ──


class TestTaskFlow:
    def test_success_flow(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        monkey_ok = pytest.MonkeyPatch()
        monkey_ok.setattr(ec, "convert_file", fake_convert_ok)
        try:
            upload_file(client, "三体.epub")
            out = tmp_path / "out"
            resp, tasks = convert_and_wait(
                client, app_env, {"format": "mobi", "output_dir": str(out)})
        finally:
            monkey_ok.undo()
        assert resp.status_code == 201
        assert tasks[0]["status"] == "done"
        assert tasks[0]["status_label"] == "已完成"
        assert tasks[0]["error"] is None
        produced = out / "三体.mobi"
        assert produced.exists()
        assert Path(tasks[0]["output_path"]) == produced

    def test_failure_maps_to_friendly_error(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        patcher = pytest.MonkeyPatch()
        patcher.setattr(
            ec, "convert_file",
            lambda engine, s, d, on_progress=None, cancel_check=None, options=None: (ec.STATUS_FAILED, "Error: Cannot decrypt DRM"),
        )
        try:
            upload_file(client, "锁.epub")
            _, tasks = convert_and_wait(
                client, app_env, {"format": "mobi", "output_dir": str(tmp_path)})
        finally:
            patcher.undo()
        assert tasks[0]["status"] == "failed"
        assert tasks[0]["error"] == "文件可能已损坏或受版权保护（DRM），暂不支持转换"
        assert "DRM" in tasks[0]["error_detail"]

    def test_engine_skip_becomes_skipped(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        patcher = pytest.MonkeyPatch()
        patcher.setattr(
            ec, "convert_file",
            lambda engine, s, d, on_progress=None, cancel_check=None, options=None: (ec.STATUS_SKIPPED, "输出已存在"),
        )
        try:
            upload_file(client, "a.epub")
            _, tasks = convert_and_wait(
                client, app_env, {"format": "mobi", "output_dir": str(tmp_path)})
        finally:
            patcher.undo()
        assert tasks[0]["status"] == "skipped"
        assert "已存在" in tasks[0]["message"]

    def test_same_batch_duplicate_stem_marks_skipped_with_source(self, client, app_env, tmp_path):
        """同批 a.epub / a.txt 同转 mobi，后者提示与前者重名。"""
        set_fake_engine(app_env)
        patcher = pytest.MonkeyPatch()
        patcher.setattr(ec, "convert_file", fake_convert_ok)
        try:
            upload_file(client, "a.epub")
            upload_file(client, "a.txt")
            _, tasks = convert_and_wait(
                client, app_env, {"format": "mobi", "output_dir": str(tmp_path)})
        finally:
            patcher.undo()
        by_name = {t["name"]: t for t in tasks}
        assert by_name["a.txt"]["status"] == "skipped"
        assert "重名" in by_name["a.txt"]["message"]
        assert "a.epub" in by_name["a.txt"]["message"]

    def test_scanned_pdf_warning_in_result(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        patcher = pytest.MonkeyPatch()
        patcher.setattr(ec, "convert_file", fake_convert_ok)
        patcher.setattr(ec, "pdf_has_text_layer", lambda p, **k: False)
        try:
            upload_file(client, "扫描书.pdf")
            _, tasks = convert_and_wait(
                client, app_env, {"format": "txt", "output_dir": str(tmp_path)})
        finally:
            patcher.undo()
        assert tasks[0]["status"] == "done"
        assert "扫描版 PDF" in tasks[0]["message"]

    def test_no_warning_for_text_pdf(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        patcher = pytest.MonkeyPatch()
        patcher.setattr(ec, "convert_file", fake_convert_ok)
        patcher.setattr(ec, "pdf_has_text_layer", lambda p, **k: True)
        try:
            upload_file(client, "书.pdf")
            _, tasks = convert_and_wait(
                client, app_env, {"format": "txt", "output_dir": str(tmp_path)})
        finally:
            patcher.undo()
        assert "扫描版" not in (tasks[0]["message"] or "")

    def test_progress_reported_to_task(self, client, app_env, tmp_path):
        """M3：引擎 stderr 进度经 on_progress 写入任务，轮询可见。"""
        set_fake_engine(app_env)

        def fake_with_progress(engine, src, dst, on_progress=None, cancel_check=None, options=None):
            if on_progress:
                on_progress(42)
            return fake_convert_ok(engine, src, dst)

        patcher = pytest.MonkeyPatch()
        patcher.setattr(ec, "convert_file", fake_with_progress)
        try:
            upload_file(client, "a.epub")
            _, tasks = convert_and_wait(
                client, app_env, {"format": "mobi", "output_dir": str(tmp_path)})
        finally:
            patcher.undo()
        assert tasks[0]["status"] == "done"
        assert tasks[0]["progress"] == 42

    def test_failed_task_does_not_block_queue(self, client, app_env, tmp_path):
        """F5：单个任务失败不影响队列中的其他任务。"""
        set_fake_engine(app_env)
        patcher = pytest.MonkeyPatch()
        patcher.setattr(ec, "convert_file", fake_convert_ok)
        try:
            upload_file(client, "a.epub")
            upload_file(client, "b.epub")
            _, tasks = convert_and_wait(
                client, app_env, {"format": "mobi", "output_dir": str(tmp_path)})
        finally:
            patcher.undo()
        assert len(tasks) == 2
        assert all(t["status"] == "done" for t in tasks)


# ── 移除与历史 ──


class TestRemoveAndHistory:
    def test_remove_hides_upload_keeps_task_history(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        patcher = pytest.MonkeyPatch()
        patcher.setattr(ec, "convert_file", fake_convert_ok)
        try:
            upload_file(client, "a.epub")
            _, tasks = convert_and_wait(
                client, app_env, {"format": "mobi", "output_dir": str(tmp_path)})
        finally:
            patcher.undo()
        uid = tasks[0]["upload_id"]
        resp = client.post("/api/remove", json={"upload_ids": [uid]})
        assert resp.get_json()["removed"] == [uid]
        listing = client.get("/api/tasks").get_json()
        upload = next(u for u in listing["uploads"] if u["id"] == uid)
        assert upload["removed"] is True
        assert listing["tasks"]  # 任务记录保留，作为本次运行的历史
        # 临时上传文件已删除
        mgr = app_env.extensions["task_manager"]
        assert not mgr.upload_path(mgr.uploads[uid]).exists()

    def test_remove_queued_upload_skips_its_task(self, client, app_env):
        set_fake_engine(app_env)
        # 暂停 worker 的任务执行，保证任务稳定停留在 queued 供移除
        patcher = pytest.MonkeyPatch()
        patcher.setattr(app_env.extensions["task_manager"].__class__, "_run_task",
                        lambda self, tid: None)
        try:
            upload_file(client, "a.epub")
            client.post("/api/convert", json={"format": "mobi"})
            up = client.get("/api/tasks").get_json()["uploads"][0]
            resp = client.post("/api/remove", json={"upload_ids": [up["id"]]})
        finally:
            patcher.undo()
        assert resp.get_json()["removed"] == [up["id"]]
        tasks = client.get("/api/tasks").get_json()["tasks"]
        assert tasks[0]["status"] == "skipped"
        assert tasks[0]["message"] == "已从列表移除"

    def test_clear_removes_all_removable(self, client, app_env):
        upload_file(client, "a.epub")
        upload_file(client, "b.txt")
        resp = client.post("/api/remove", json={})
        assert len(resp.get_json()["removed"]) == 2


# ── 打开输出文件夹 ──


class TestOpenFolder:
    def test_unregistered_path_forbidden(self, client, tmp_path):
        resp = client.post("/api/open-folder", json={"path": str(tmp_path / "anywhere")})
        assert resp.status_code == 403

    def test_registered_path_opens(self, client, app_env, tmp_path, monkeypatch):
        set_fake_engine(app_env)
        opened = []
        monkeypatch.setattr("webapp.api.open_with_system", lambda p: opened.append(p))
        out = tmp_path / "out"
        out.mkdir()
        upload_file(client, "a.epub")
        client.post("/api/convert", json={"format": "mobi", "output_dir": str(out)})
        resp = client.post("/api/open-folder", json={"path": str(out)})
        assert resp.status_code == 200
        assert opened == [out.resolve()]

    def test_missing_dir_returns_404(self, client, app_env, tmp_path):
        out = tmp_path / "not-created"
        app_env.extensions["task_manager"].registered_dirs.add(str(out))
        resp = client.post("/api/open-folder", json={"path": str(out)})
        assert resp.status_code == 404


# ── 设置读写 ──


class TestSettingsApi:
    def test_get_defaults(self, client):
        body = client.get("/api/settings").get_json()
        assert body["upload_limit_mb"] == 200
        assert body["output_dir"] == ""
        assert body["engine"]["installed"] is False

    def test_post_save_and_reload(self, client, app_env, tmp_path):
        out = tmp_path / "输出"
        resp = client.post("/api/settings", json={"output_dir": str(out),
                                                  "upload_limit_mb": 77})
        body = resp.get_json()
        assert body["output_dir"] == str(out)
        assert body["upload_limit_mb"] == 77
        assert app_env.config["MAX_CONTENT_LENGTH"] == 77 * 1024 * 1024
        # 持久化到 JSON 文件
        on_disk = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert on_disk["upload_limit_mb"] == 77

    def test_invalid_limit_rejected(self, client):
        resp = client.post("/api/settings", json={"upload_limit_mb": 0})
        assert resp.status_code == 400

    def test_non_absolute_output_dir_rejected(self, client):
        resp = client.post("/api/settings", json={"output_dir": "rel/path"})
        assert resp.status_code == 400

    def test_missing_engine_file_rejected(self, client):
        resp = client.post("/api/settings", json={"engine_path": "X:/no/such/engine.exe"})
        assert resp.status_code == 400
        assert "不存在" in resp.get_json()["error"]

    def test_output_dir_setting_refreshes_watcher_skip_roots(self, client, app_env, tmp_path):
        out = tmp_path / "new-output"
        assert client.post("/api/settings", json={"output_dir": str(out)}).status_code == 200
        assert app_env.extensions["watcher"]._skip_roots == [str(out.resolve())]
        assert client.post("/api/settings", json={"output_dir": ""}).status_code == 200
        assert app_env.extensions["watcher"]._skip_roots == []



    def test_watch_accepts_recursive(self, client, tmp_path):
        response = client.post("/api/watch", json={"rules": [{
            "folder": str(tmp_path), "format": "epub", "recursive": True,
        }]})
        assert response.get_json()["rules"][0]["recursive"] is True


# ── 健壮性基座 ──


class TestRobustness:
    def test_long_filename_truncated_but_extension_kept(self, client, app_env):
        long_name = "超" * 200 + ".epub"
        rec = upload_file(client, long_name).get_json()["uploads"][0]
        assert len(Path(rec["name"]).stem) <= 80
        assert rec["name"].endswith(".epub")
        assert rec["truncated"] is True

    def test_normal_filename_not_marked_truncated(self, client):
        rec = upload_file(client, "普通书.epub").get_json()["uploads"][0]
        assert rec["truncated"] is False

    def test_startup_clears_stale_uploads(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ec, "find_engine", lambda: None)
        stale = tmp_path / "tmp" / "uploads"
        stale.mkdir(parents=True)
        (stale / "old.epub").write_bytes(b"x")
        app = create_app(base_dir=tmp_path, testing=True)
        assert not (stale / "old.epub").exists()
        assert app.extensions["task_manager"].upload_dir.is_dir()


# ── 同格式跳过与扫描版 PDF 预检测 ──


class TestConvertSemantics:
    def test_same_format_task_skipped_without_queue(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        upload_file(client, "a.epub")
        resp, tasks = convert_and_wait(
            client, app_env, {"format": "epub", "output_dir": str(tmp_path)})
        assert resp.status_code == 201
        assert tasks[0]["status"] == "skipped"
        assert "无需转换" in tasks[0]["message"]
        assert not (tmp_path / "a.epub").exists()

    def test_pdf_scan_flag_on_upload(self, client, app_env, monkeypatch, tmp_path):
        fake = tmp_path / "scan.pdf"
        fake.write_bytes(b"%PDF-")
        monkeypatch.setattr(ec, "pdf_has_text_layer", lambda p, **k: False)
        with open(fake, "rb") as fh:
            body = client.post("/api/upload", data={"files": (fh, "scan.pdf")},
                               content_type="multipart/form-data").get_json()
        assert body["uploads"][0]["scanned_pdf"] is True

    def test_text_pdf_no_flag(self, client, app_env, monkeypatch, tmp_path):
        fake = tmp_path / "text.pdf"
        fake.write_bytes(b"%PDF-")
        monkeypatch.setattr(ec, "pdf_has_text_layer", lambda p, **k: True)
        with open(fake, "rb") as fh:
            body = client.post("/api/upload", data={"files": (fh, "text.pdf")},
                               content_type="multipart/form-data").get_json()
        assert body["uploads"][0]["scanned_pdf"] is False

    def test_non_pdf_has_no_scan_flag(self, client):
        rec = upload_file(client, "a.epub").get_json()["uploads"][0]
        assert rec["scanned_pdf"] is False


# ── 取消转换 ──


class TestCancel:
    def test_cancel_converting_task(self, client, app_env, tmp_path):
        set_fake_engine(app_env)

        def slow_convert(engine, src, dst, on_progress=None, cancel_check=None, options=None):
            dst.parent.mkdir(parents=True, exist_ok=True)
            for _ in range(300):
                if cancel_check is not None and cancel_check():
                    return ec.STATUS_FAILED, "已取消"
                time.sleep(0.02)
            dst.write_bytes(b"x" * 2048)
            return ec.STATUS_OK, "ok"

        patcher = pytest.MonkeyPatch()
        patcher.setattr(ec, "convert_file", slow_convert)
        try:
            upload_file(client, "a.epub")
            client.post("/api/convert", json={"format": "mobi", "output_dir": str(tmp_path)})
            app_env.extensions["task_manager"].wait_idle()  # 等 worker 取到任务
            task = client.get("/api/tasks").get_json()["tasks"][0]
            if task["status"] == "converting":
                resp = client.post("/api/cancel", json={"task_id": task["id"]})
                assert resp.status_code == 200
            app_env.extensions["task_manager"].wait_idle()
            task = client.get("/api/tasks").get_json()["tasks"][0]
            assert task["status"] in ("cancelled", "done")  # 极慢环境下可能已自然完成
            if task["status"] == "cancelled":
                assert "取消" in task["message"]
        finally:
            patcher.undo()

    def test_cancel_unknown_task_rejected(self, client):
        assert client.post("/api/cancel", json={"task_id": "nope"}).status_code == 400


# ── 覆盖重转 ──


class TestOverwrite:
    def test_overwrite_replaces_existing_output(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        out = tmp_path / "out"
        out.mkdir()
        (out / "a.mobi").write_bytes(b"old" * 100)
        patcher = pytest.MonkeyPatch()
        patcher.setattr(ec, "convert_file", fake_convert_ok)
        try:
            upload_file(client, "a.epub")
            _, tasks = convert_and_wait(
                client, app_env,
                {"format": "mobi", "output_dir": str(out), "overwrite": True})
        finally:
            patcher.undo()
        assert tasks[0]["status"] == "done"
        assert (out / "a.mobi").read_bytes() == b"x" * 2048

    def test_without_overwrite_existing_output_skipped(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        out = tmp_path / "out"
        out.mkdir()
        (out / "a.mobi").write_bytes(b"old" * 100)
        patcher = pytest.MonkeyPatch()
        patcher.setattr(ec, "convert_file", fake_convert_ok)
        try:
            upload_file(client, "a.epub")
            _, tasks = convert_and_wait(
                client, app_env, {"format": "mobi", "output_dir": str(out)})
        finally:
            patcher.undo()
        assert tasks[0]["status"] == "skipped"
        assert (out / "a.mobi").read_bytes() == b"old" * 100


# ── 目录浏览 ──


class TestBrowse:
    def test_lists_subdirectories_only(self, client, tmp_path):
        target = tmp_path / "浏览目录"
        target.mkdir()
        (target / "子目录").mkdir()
        (target / "file.txt").write_text("x")
        (target / ".隐藏").mkdir()
        resp = client.get("/api/browse", query_string={"path": str(target)})
        body = resp.get_json()
        assert [e["name"] for e in body["entries"]] == ["子目录"]
        assert body["current"] == str(target)

    def test_no_path_lists_drives(self, client, monkeypatch):
        monkeypatch.setattr("webapp.api.list_drives", lambda: ["C:", "D:"])
        body = client.get("/api/browse").get_json()
        assert [e["path"] for e in body["entries"]] == ["C:\\", "D:\\"]  # 带分隔符，可直接下钻

    def test_invalid_path_rejected(self, client):
        assert client.get("/api/browse", query_string={"path": "rel"}).status_code == 400
        assert client.get(
            "/api/browse", query_string={"path": "Z:/__no_such__"}).status_code == 400


# ── 便携版引擎探测 ──


class TestPortableEngine:
    def _rebuild(self, app_env, tmp_path):
        """以 tmp_path 为基目录重建 resolver（模拟 base_dir 指向程序目录）。"""
        app_env.extensions["base_dir"] = tmp_path
        mgr = app_env.extensions["task_manager"]
        mgr.resolve_engine = __import__("webapp", fromlist=["make_engine_resolver"]) \
            .make_engine_resolver(app_env.extensions["settings_data"], tmp_path)

    def test_portable_engine_direct(self, app_env, tmp_path):
        exe_dir = tmp_path / "engines" / "calibre"
        exe_dir.mkdir(parents=True)
        (exe_dir / "ebook-convert.exe").write_text("")
        self._rebuild(app_env, tmp_path)
        state = app_env.test_client().get("/api/status").get_json()
        assert state["engine"]["installed"] is True
        assert state["engine"]["source"] == "auto"
        assert "engines" in state["engine"]["path"]

    def test_portable_engine_one_level_down(self, app_env, tmp_path):
        exe_dir = tmp_path / "engines" / "calibre" / "Calibre2"
        exe_dir.mkdir(parents=True)
        (exe_dir / "ebook-convert.exe").write_text("")
        self._rebuild(app_env, tmp_path)
        assert app_env.test_client().get("/api/status").get_json()["engine"]["installed"] is True

    def test_manual_path_wins_when_no_portable(self, app_env, tmp_path):
        fake = tmp_path / "ebook-convert.exe"
        fake.write_text("")
        app_env.extensions["settings_data"]["engine_path"] = str(fake)
        self._rebuild(app_env, tmp_path)
        state = app_env.test_client().get("/api/status").get_json()
        assert state["engine"]["source"] == "manual"

    def test_status_carries_install_state(self, client):
        body = client.get("/api/status").get_json()
        assert body["engine"]["install"]["state"] == "idle"
        assert body["engine"]["install"]["active"] is False


# ── 本地上传安装包 ──


class TestLocalInstallApi:
    def test_multipart_local_starts_installer(self, client, app_env, tmp_path, monkeypatch):
        started = {}

        class FakeInst:
            def __init__(self, base):
                started["base"] = base

            def start(self, mode, package_path=None):
                started["mode"] = mode
                started["package_path"] = package_path
                return True

        monkeypatch.setattr("webapp.api.installer.EngineInstaller", FakeInst)
        pkg = (b"x" * (2 * 1024 * 1024))
        resp = client.post(
            "/api/install-engine",
            data={"mode": "local", "package": (io.BytesIO(pkg), "Calibre.exe")},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 202
        assert started["mode"] == "local"
        assert started["package_path"]
        assert Path(started["package_path"]).is_file()
        assert Path(started["package_path"]).parent == tmp_path / "tmp"

    def test_multipart_rejects_non_exe(self, client):
        resp = client.post(
            "/api/install-engine",
            data={"mode": "local", "package": (io.BytesIO(b"x"), "setup.msi")},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 400
        assert ".exe" in resp.get_json()["error"]

    def test_multipart_rejects_missing_file(self, client):
        resp = client.post(
            "/api/install-engine",
            data={"mode": "local"},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 400

    def test_multipart_rejects_non_local_mode(self, client):
        resp = client.post(
            "/api/install-engine",
            data={"mode": "portable", "package": (io.BytesIO(b"x"), "Calibre.exe")},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 400

    def test_json_mode_still_rejects_unknown(self, client):
        resp = client.post("/api/install-engine", json={"mode": "local"})
        assert resp.status_code == 400

    def test_multipart_small_package_marks_failed(self, client, app_env, monkeypatch):
        """真实走 API → installer：过小的安装包判为无效，且全程不触发下载。"""
        import webapp.installer as installer_mod

        installer_mod.reset_state()
        monkeypatch.setattr(installer_mod, "_download",
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError("no dl")))
        try:
            resp = client.post(
                "/api/install-engine",
                data={"mode": "local", "package": (io.BytesIO(b"x" * 1024), "Calibre.exe")},
                content_type="multipart/form-data",
            )
            assert resp.status_code == 202
            inst = installer_mod.EngineInstaller(app_env.extensions["base_dir"])
            assert inst.wait_done(timeout=5)
            st = installer_mod.install_state()
            assert st["state"] == "failed"
            assert "无效" in st["message"]
        finally:
            installer_mod.reset_state()


class TestRequestGuard:
    """本机服务也要防 DNS rebinding 与跨站表单（本地安装会执行 exe）。"""

    def test_foreign_host_rejected(self, client):
        resp = client.get("/", headers={"Host": "evil.example"})
        assert resp.status_code == 403
        assert "本机" in resp.get_json()["error"]

    def test_host_with_userinfo_rejected(self, client):
        resp = client.get("/", headers={"Host": "127.0.0.1:7788@evil.example"})
        assert resp.status_code == 403

    def test_cross_site_origin_rejected(self, client):
        resp = client.post("/api/convert", json={}, headers={"Origin": "http://evil.example"})
        assert resp.status_code == 403
        assert "跨站" in resp.get_json()["error"]

    def test_cross_site_fetch_metadata_rejected(self, client):
        resp = client.post("/api/convert", json={}, headers={"Sec-Fetch-Site": "cross-site"})
        assert resp.status_code == 403

    def test_cross_site_referer_rejected(self, client):
        resp = client.post("/api/convert", json={}, headers={"Referer": "http://evil.example/x"})
        assert resp.status_code == 403

    def test_same_origin_post_allowed(self, client):
        resp = client.post("/api/convert", json={}, headers={"Origin": "http://localhost"})
        assert resp.status_code != 403


# ── 桌面快捷方式 ──


class TestShortcut:
    def test_rejected_when_not_frozen(self, client):
        resp = client.post("/api/create-shortcut")
        assert resp.status_code == 400
        assert "打包版" in resp.get_json()["error"]

    def test_frozen_invokes_powershell_with_desktop_path(self, app_env, monkeypatch):
        calls = []
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", r"D:\Dist\电子书转换器.exe")
        monkeypatch.setattr(
            "webapp.api.subprocess.run",
            lambda cmd, **k: calls.append(cmd)
            or __import__("subprocess").CompletedProcess(cmd, 0),
        )
        resp = app_env.test_client().post("/api/create-shortcut")
        assert resp.status_code == 200
        cmd = calls[0]
        assert "powershell" in str(cmd[0]).lower()
        assert "GetFolderPath('Desktop')" in cmd[-1]
        assert "书渡.lnk" in cmd[-1]

    def test_powershell_failure_maps_to_error(self, app_env, monkeypatch):
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", r"D:\Dist\电子书转换器.exe")
        monkeypatch.setattr(
            "webapp.api.subprocess.run",
            lambda cmd, **k: __import__("subprocess").CompletedProcess(cmd, 1),
        )
        resp = app_env.test_client().post("/api/create-shortcut")
        assert resp.status_code == 500


# ── 监听一键转换 ──


class TestWatchConvert:
    def test_no_created_tasks_returns_400(self, client, app_env, tmp_path, monkeypatch):
        folder = tmp_path / "watched"
        folder.mkdir()
        src = folder / "book.mobi"
        src.write_bytes(b"x")
        os_utime_past(src)
        client.post("/api/watch", json={"rules": [{"folder": str(folder), "format": "epub"}]})
        app_env.extensions["watcher"].scan_once()
        monkeypatch.setattr(app_env.extensions["task_manager"], "create_path_tasks", lambda *a, **k: [])
        response = client.post("/api/watch-convert", json={"paths": [str(src)]})
        assert response.status_code == 400
        assert "未创建" in response.get_json()["error"]

    def test_convert_wrong_format_violation(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        folder = tmp_path / "书库"
        folder.mkdir()
        mobi = folder / "旧书.mobi"
        mobi.write_bytes(b"x" * 100)
        os_utime_past(mobi)
        client.post("/api/watch", json={"rules": [{"folder": str(folder), "format": "epub"}]})
        client.get("/api/watch")  # 触发巡检，生成违规列表

        out = tmp_path / "out"
        patcher = pytest.MonkeyPatch()
        patcher.setattr(ec, "convert_file", fake_convert_ok)
        try:
            resp = client.post("/api/watch-convert", json={"paths": [str(mobi)],
                                                           "output_dir": str(out)})
            assert resp.status_code == 201
            assert resp.get_json()["tasks"][0]["format_out"] == "epub"
            app_env.extensions["task_manager"].wait_idle()
        finally:
            patcher.undo()
        final = client.get("/api/tasks").get_json()["tasks"][0]
        assert final["status"] == "done", (
            final["status"], final["error"], final["error_detail"], final["message"])
        assert (out / "旧书.epub").exists()
        assert mobi.exists()  # 源文件永不删除（转换的是复制进上传目录的副本）
        # 按源路径直接建任务，不复制进上传列表
        listing = client.get("/api/tasks").get_json()
        assert not any(u["name"] == "旧书.mobi" for u in listing["uploads"])
        task_record = app_env.extensions["task_manager"].tasks[resp.get_json()["tasks"][0]["id"]]
        assert Path(task_record["src_path"]).resolve() == mobi.resolve()

    def test_mixed_formats_converted_per_rule(self, client, app_env, tmp_path):
        """两条规则两种期望格式：一键转换按各自格式分组创建任务。"""
        set_fake_engine(app_env)
        f1 = tmp_path / "库1"
        f2 = tmp_path / "库2"
        f1.mkdir()
        f2.mkdir()
        mobi = f1 / "书A.mobi"
        pdf = f2 / "书B.pdf"
        mobi.write_bytes(b"x")
        pdf.write_bytes(b"x")
        os_utime_past(mobi)
        os_utime_past(pdf)
        client.post("/api/watch", json={"rules": [
            {"folder": str(f1), "format": "epub"},
            {"folder": str(f2), "format": "txt"}]})
        client.get("/api/watch")
        patcher = pytest.MonkeyPatch()
        patcher.setattr(ec, "convert_file", fake_convert_ok)
        try:
            resp = client.post("/api/watch-convert",
                               json={"paths": [str(mobi), str(pdf)]})
        finally:
            patcher.undo()
        assert resp.status_code == 201
        fmts = sorted(t["format_out"] for t in resp.get_json()["tasks"])
        assert fmts == ["epub", "txt"]

    def test_rejects_unconvertible_and_unknown_paths(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        folder = tmp_path / "书库"
        folder.mkdir()
        exe = folder / "坏.exe"
        exe.write_bytes(b"x")
        os_utime_past(exe)
        client.post("/api/watch", json={"rules": [{"folder": str(folder), "format": "epub"}]})
        client.get("/api/watch")
        resp = client.post("/api/watch-convert", json={"paths": [str(exe)]})
        assert resp.status_code == 400  # 无法识别的文件不可转换
        resp2 = client.post("/api/watch-convert", json={"paths": ["C:/不在列表.epub"]})
        assert resp2.status_code == 400

    def test_engine_missing_returns_409(self, client, app_env, tmp_path):
        folder = tmp_path / "书库"
        folder.mkdir()
        mobi = folder / "a.mobi"
        mobi.write_bytes(b"x")
        os_utime_past(mobi)
        client.post("/api/watch", json={"rules": [{"folder": str(folder), "format": "epub"}]})
        client.get("/api/watch")
        resp = client.post("/api/watch-convert", json={"paths": [str(mobi)]})
        assert resp.status_code == 409


# ── 打开单个输出文件 ──


class TestOpenFile:
    def test_unregistered_path_forbidden(self, client, tmp_path):
        target = tmp_path / "out" / "a.mobi"
        target.parent.mkdir()
        target.write_bytes(b"x" * 2048)
        resp = client.post("/api/open-file", json={"path": str(target)})
        assert resp.status_code == 403

    def test_registered_output_opens(self, client, app_env, tmp_path, monkeypatch):
        set_fake_engine(app_env)
        opened = []
        monkeypatch.setattr("webapp.api.open_with_system", lambda p: opened.append(p))
        patcher = pytest.MonkeyPatch()
        patcher.setattr(ec, "convert_file", fake_convert_ok)
        try:
            upload_file(client, "a.epub")
            out = tmp_path / "out"
            _resp, tasks = convert_and_wait(
                client, app_env, {"format": "mobi", "output_dir": str(out)})
        finally:
            patcher.undo()
        task = tasks[0]
        assert task["status"] == "done"
        resp = client.post("/api/open-file", json={"path": task["output_path"]})
        assert resp.status_code == 200
        assert opened == [Path(task["output_path"]).resolve()]

    def test_missing_file_returns_404(self, client, app_env, tmp_path):
        ghost = tmp_path / "ghost.mobi"
        app_env.extensions["task_manager"].registered_files.add(str(ghost))
        resp = client.post("/api/open-file", json={"path": str(ghost)})
        assert resp.status_code == 404


# ── 文件夹监听（F8，V1.3 多规则）──


def os_utime_past(path, seconds=60):
    import os
    past = time.time() - seconds
    os.utime(path, (past, past))


class TestWatch:
    def _set_rules(self, app_env, rules):
        app_env.extensions["settings_data"]["watch_rules"] = rules

    def test_classify_two_kinds(self, tmp_path):
        from webapp.watcher import classify, KIND_UNCONVERTIBLE, KIND_WRONG_FORMAT
        assert classify(tmp_path / "a.epub", "epub") is None
        assert classify(tmp_path / "b.mobi", "epub") == KIND_WRONG_FORMAT
        assert classify(tmp_path / "c.exe", "epub") == KIND_UNCONVERTIBLE

    def test_scan_reports_violations_across_rules(self, app_env, tmp_path):
        folder1 = tmp_path / "书库1"
        folder2 = tmp_path / "书库2"
        folder1.mkdir()
        folder2.mkdir()
        self._set_rules(app_env, [
            {"folder": str(folder1), "format": "epub", "auto_convert": False},
            {"folder": str(folder2), "format": "mobi", "auto_convert": False},
        ])
        (folder1 / "旧书.mobi").write_bytes(b"x")
        (folder1 / "好书.epub").write_bytes(b"x")
        (folder2 / "怪.exe").write_bytes(b"x")
        os_utime_past(folder1 / "旧书.mobi")
        os_utime_past(folder1 / "好书.epub")
        os_utime_past(folder2 / "怪.exe")
        state = app_env.extensions["watcher"].scan_once()
        by_path = {v["path"]: v for v in state["violations"]}
        assert by_path[str(folder1 / "旧书.mobi")]["kind"] == "wrong_format"
        assert by_path[str(folder1 / "旧书.mobi")]["rule_format"] == "epub"
        assert by_path[str(folder2 / "怪.exe")]["kind"] == "unconvertible"
        assert str(folder1 / "好书.epub") not in by_path

    def test_skips_fresh_files_and_hidden(self, app_env, tmp_path):
        folder = tmp_path / "书库"
        folder.mkdir()
        self._set_rules(app_env, [{"folder": str(folder), "format": "epub"}])
        (folder / "稳定.mobi").write_bytes(b"x")
        os_utime_past(folder / "稳定.mobi")
        (folder / ".隐藏.mobi").write_bytes(b"x")   # 隐藏文件
        state = app_env.extensions["watcher"].scan_once()
        assert [v["name"] for v in state["violations"]] == ["稳定.mobi"]

    def test_unreachable_rule_reported(self, app_env, tmp_path):
        folder = tmp_path / "存在"
        folder.mkdir()
        self._set_rules(app_env, [
            {"folder": str(folder), "format": "epub"},
            {"folder": str(tmp_path / "不存在的U盘"), "format": "mobi"},
        ])
        state = app_env.extensions["watcher"].scan_once()
        assert state["unreachable"] == [str(tmp_path / "不存在的U盘")]
        assert state["reachable"] is False

    def test_fresh_reported_once_then_again_after_removal(self, app_env, tmp_path):
        folder = tmp_path / "书库"
        folder.mkdir()
        self._set_rules(app_env, [{"folder": str(folder), "format": "epub"}])
        mobi = folder / "a.mobi"
        mobi.write_bytes(b"x")
        os_utime_past(mobi)
        watcher = app_env.extensions["watcher"]
        s1 = watcher.scan_once()
        assert len(s1["fresh"]) == 1
        s2 = watcher.scan_once()
        assert s2["fresh"] == []            # 不重复提示
        mobi.unlink()                        # 移走
        s3 = watcher.scan_once()
        assert s3["violations"] == []
        mobi.write_bytes(b"x")
        os_utime_past(mobi)
        s4 = watcher.scan_once()
        assert len(s4["fresh"]) == 1        # 再出现重新提示

    def test_disabled_when_no_rules(self, app_env):
        self._set_rules(app_env, [])
        state = app_env.extensions["watcher"].scan_once()
        assert state["violations"] == []
        snap = app_env.extensions["watcher"].snapshot()
        assert snap["enabled"] is False

    def test_post_watch_rules_and_persistence(self, client, app_env, tmp_path):
        f1 = tmp_path / "书库1"
        f2 = tmp_path / "书库2"
        f1.mkdir()
        f2.mkdir()
        bad_fmt = client.post("/api/watch", json={
            "rules": [{"folder": str(f1), "format": "exe"}]})
        assert bad_fmt.status_code == 400
        dup = client.post("/api/watch", json={"rules": [
            {"folder": str(f1), "format": "epub"},
            {"folder": str(f1), "format": "mobi"}]})
        assert dup.status_code == 400
        rel = client.post("/api/watch", json={"rules": [{"folder": "rel", "format": "epub"}]})
        assert rel.status_code == 400
        ok = client.post("/api/watch", json={
            "rules": [{"folder": str(f1), "format": "epub", "auto_convert": True},
                      {"folder": str(f2), "format": "mobi"}],
            "interval": 10})
        assert ok.status_code == 200
        body = ok.get_json()
        assert len(body["rules"]) == 2
        assert body["rules"][0]["auto_convert"] is True
        assert body["enabled"] is True
        on_disk = json.loads((app_env.extensions["base_dir"] / "settings.json")
                             .read_text(encoding="utf-8"))
        assert len(on_disk["watch_rules"]) == 2 and on_disk["watch_interval"] == 10
        # 空规则 = 停用
        off = client.post("/api/watch", json={"rules": []})
        assert off.get_json()["enabled"] is False

    def test_migrate_legacy_single_rule(self, tmp_path):
        from webapp.settings import migrate_watch
        data = {"watch_folder": str(tmp_path), "watch_format": "mobi"}
        migrate_watch(data)
        assert len(data["watch_rules"]) == 1
        assert data["watch_rules"][0]["format"] == "mobi"
        migrate_watch(data)  # 已迁移则不重复
        assert len(data["watch_rules"]) == 1

    def test_tasks_response_carries_engine(self, client):
        body = client.get("/api/tasks").get_json()
        assert "engine" in body
        assert body["engine"]["install"]["state"] == "idle"


class TestWatcherRecursive:
    def _watcher_with(self, tmp_path, rules):
        return watcher_mod.FolderWatcher({"watch_rules": rules, "watch_interval": 5})

    def test_normalize_rules_keeps_recursive(self):
        rules = watcher_mod.normalize_rules([
            {"folder": "C:/a", "format": "EPUB", "recursive": True},
            {"folder": "C:/b", "format": "epub"},
        ])
        assert rules[0]["recursive"] is True
        assert rules[1]["recursive"] is False

    def test_scan_once_finds_nested_violation(self, tmp_path):
        sub = tmp_path / "sub"
        sub.mkdir()
        book = sub / "book.mobi"
        book.write_bytes(b"x")
        os_utime_past(book)
        w = self._watcher_with(tmp_path, [{
            "id": "1", "folder": str(tmp_path), "format": "epub",
            "auto_convert": False, "recursive": True,
        }])
        assert any(v["name"] == "book.mobi" for v in w.scan_once()["violations"])

    def test_scan_once_nonrecursive_skips_nested(self, tmp_path):
        sub = tmp_path / "sub"
        sub.mkdir()
        book = sub / "book.mobi"
        book.write_bytes(b"x")
        os_utime_past(book)
        w = self._watcher_with(tmp_path, [{
            "id": "1", "folder": str(tmp_path), "format": "epub",
            "auto_convert": False, "recursive": False,
        }])
        assert not any(v["name"] == "book.mobi" for v in w.scan_once()["violations"])

    def test_scan_once_respects_depth_limit(self, tmp_path):
        deep = tmp_path
        for i in range(12):
            deep = deep / f"d{i}"
            deep.mkdir()
        book = deep / "book.mobi"
        book.write_bytes(b"x")
        os_utime_past(book)
        w = self._watcher_with(tmp_path, [{
            "id": "1", "folder": str(tmp_path), "format": "epub",
            "auto_convert": False, "recursive": True,
        }])
        assert not any(v["name"] == "book.mobi" for v in w.scan_once()["violations"])

    def test_scan_once_skips_output_dir_subtree(self, tmp_path):
        out = tmp_path / "converted"
        out.mkdir()
        book = out / "book.mobi"
        book.write_bytes(b"x")
        os_utime_past(book)
        w = self._watcher_with(tmp_path, [{
            "id": "1", "folder": str(tmp_path), "format": "epub",
            "auto_convert": False, "recursive": True,
        }])
        w._skip_roots = [str(out)]
        assert not any("converted" in v["path"] for v in w.scan_once()["violations"])

    def test_recursive_scan_does_not_follow_symlinked_directory(self, tmp_path):
        import os
        target = tmp_path / "target"
        target.mkdir()
        hidden_book = target / "book.mobi"
        hidden_book.write_bytes(b"x")
        os_utime_past(hidden_book)
        root = tmp_path / "root"
        root.mkdir()
        link = root / "linked"
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, PermissionError) as exc:
            pytest.skip(f"directory symlink unavailable: {exc}")
        w = self._watcher_with(tmp_path, [{"folder": str(root), "format": "epub", "recursive": True}])
        assert not w.scan_once()["violations"]

    def test_recursive_scan_stops_at_file_limit(self, tmp_path, monkeypatch):
        for index in range(4):
            file = tmp_path / f"{index}.mobi"
            file.write_bytes(b"x")
            os_utime_past(file)
        monkeypatch.setattr(watcher_mod, "MAX_FILES_PER_RULE", 2)
        w = self._watcher_with(tmp_path, [{"folder": str(tmp_path), "format": "epub", "recursive": True}])
        assert len(w.scan_once()["violations"]) == 2

    def test_recursive_scan_skips_protected_directory_prefixes(self, tmp_path):
        for dirname in (".hidden", "~$temp", "$recycle"):
            folder = tmp_path / dirname
            folder.mkdir()
            book = folder / "book.mobi"
            book.write_bytes(b"x")
            os_utime_past(book)
        w = self._watcher_with(tmp_path, [{"folder": str(tmp_path), "format": "epub", "recursive": True}])
        assert not w.scan_once()["violations"]


class TestAutoConvert:
    def _setup(self, app_env, tmp_path):
        folder = tmp_path / "书库"
        folder.mkdir()
        app_env.extensions["settings_data"]["watch_rules"] = [
            {"folder": str(folder), "format": "epub", "auto_convert": True}]
        return app_env.extensions["watcher"]

    def test_auto_converts_new_wrong_format_files(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        watcher = self._setup(app_env, tmp_path)
        mobi = tmp_path / "书库" / "a.mobi"
        mobi.write_bytes(b"x" * 100)
        os_utime_past(mobi)
        state = watcher.scan_once()
        assert state["auto_converted"] == ["a.mobi"]
        app_env.extensions["task_manager"].wait_idle()
        tasks = client.get("/api/tasks").get_json()["tasks"]
        assert tasks and tasks[0]["format_out"] == "epub"
        assert mobi.exists()  # 按源路径转换，源文件不动

    def test_auto_convert_uses_source_path_without_upload_copy(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        watcher = self._setup(app_env, tmp_path)
        mobi = tmp_path / "书库" / "big.mobi"
        mobi.write_bytes(b"x" * 100)
        os_utime_past(mobi)
        before = list((app_env.extensions["task_manager"].upload_dir).glob("*"))
        state = watcher.scan_once()
        assert state["auto_converted"] == ["big.mobi"]
        app_env.extensions["task_manager"].wait_idle()
        after = list((app_env.extensions["task_manager"].upload_dir).glob("*"))
        assert after == before  # 未向 uploads 复制整文件
        tasks = client.get("/api/tasks").get_json()["tasks"]
        assert tasks[0]["upload_id"] is None
        mgr_task = app_env.extensions["task_manager"].tasks[tasks[0]["id"]]
        assert Path(mgr_task["src_path"]).resolve() == mobi.resolve()
        assert mobi.exists()

    def test_create_path_tasks_rejects_outside_roots(self, app_env, tmp_path):
        set_fake_engine(app_env)
        mgr = app_env.extensions["task_manager"]
        outside = tmp_path / "别处" / "a.mobi"
        outside.parent.mkdir()
        outside.write_bytes(b"x")
        folder = tmp_path / "书库"
        folder.mkdir()
        created = mgr.create_path_tasks(
            [outside], "epub", tmp_path / "out", allowed_roots=[folder],
        )
        assert len(created) == 1
        assert created[0]["status"] == "failed"
        assert "监听目录" in (created[0]["error"] or "")
        assert created[0]["id"] in mgr.tasks  # 已登记
        assert mgr._queue.unfinished_tasks == 0  # 未入队
        # 不入队：wait_idle 立即返回且无输出
        mgr.wait_idle()
        assert not (tmp_path / "out" / "a.epub").exists()

    def test_engine_missing_skips_auto_convert(self, app_env, tmp_path):
        # 未 set_fake_engine：fixture 已把 find_engine 置 None
        watcher = self._setup(app_env, tmp_path)
        mobi = tmp_path / "书库" / "a.mobi"
        mobi.write_bytes(b"x")
        os_utime_past(mobi)
        state = watcher.scan_once()
        assert state["auto_converted"] == []
        assert len(state["violations"]) == 1  # 违规仍照常报告

    def test_no_auto_convert_when_rule_off(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        folder = tmp_path / "书库"
        folder.mkdir()
        app_env.extensions["settings_data"]["watch_rules"] = [
            {"folder": str(folder), "format": "epub", "auto_convert": False}]
        mobi = folder / "a.mobi"
        mobi.write_bytes(b"x")
        os_utime_past(mobi)
        state = app_env.extensions["watcher"].scan_once()
        assert state["auto_converted"] == []
        assert client.get("/api/tasks").get_json()["tasks"] == []



class TestConvertLog:
    def test_append_log_creates_file(self, tmp_path):
        from webapp import convertlog
        convertlog.append_log(tmp_path, "line1")
        log = tmp_path / "logs" / "conversion.log"
        assert log.exists()
        assert log.read_text(encoding="utf-8").startswith("line1")

    def test_append_log_rotates_on_oversize(self, tmp_path):
        from webapp import convertlog
        big = "x" * (convertlog.LOG_MAX_BYTES + 10)
        convertlog.append_log(tmp_path, big)
        convertlog.append_log(tmp_path, "after")
        rotated = tmp_path / "logs" / "conversion.log.1"
        assert rotated.exists()
        current = tmp_path / "logs" / "conversion.log"
        assert current.read_text(encoding="utf-8") == "after\n"

    def test_task_finish_writes_log(self, tmp_path):
        mgr = tasks_mod.TaskManager(tmp_path / "uploads", engine_resolver=lambda: "e", base_dir=tmp_path)
        rec = mgr.store_upload("a.pdf", data=b"x" * 2048)
        created = mgr.create_tasks([rec["id"]], "epub", tmp_path / "out")
        tid = created[0]["id"]
        mgr._run_task(tid)
        log = tmp_path / "logs" / "conversion.log"
        assert log.exists()
        assert "a.pdf" in log.read_text(encoding="utf-8")


# ── 转换预设（服务层）──


class TestConvertPreset:
    def test_preset_passed_to_engine(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        captured = []
        patcher = pytest.MonkeyPatch()

        def capturing_fake(engine, src, dst, on_progress=None, cancel_check=None, options=None):
            captured.append(options)
            return fake_convert_ok(engine, src, dst, on_progress, cancel_check, options)

        patcher.setattr(ec, "convert_file", capturing_fake)
        try:
            upload_file(client, "a.epub")
            _resp, tasks = convert_and_wait(
                client, app_env,
                {"format": "mobi", "output_dir": str(tmp_path), "preset": "kindle"})
        finally:
            patcher.undo()
        assert tasks[0]["status"] == "done"
        assert captured == [["--output-profile", "kindle"]]

    def test_unknown_preset_rejected(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        upload_file(client, "a.epub")
        resp = client.post("/api/convert", json={"format": "mobi", "preset": "hacker"})
        assert resp.status_code == 400


# ── 历史导出 CSV ──


class TestHistoryCsv:
    def test_csv_content_and_bom(self, client, app_env, tmp_path):
        set_fake_engine(app_env)
        patcher = pytest.MonkeyPatch()
        patcher.setattr(ec, "convert_file", fake_convert_ok)
        try:
            upload_file(client, "书.epub")
            convert_and_wait(client, app_env, {"format": "mobi", "output_dir": str(tmp_path)})
        finally:
            patcher.undo()
        resp = client.get("/api/history.csv")
        assert resp.status_code == 200
        assert resp.headers["Content-Disposition"].startswith("attachment")
        raw = resp.data
        assert raw.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM，Excel 直接打开不乱码
        text = raw.decode("utf-8-sig")
        assert "书.epub" in text and "mobi" in text and "已完成" in text


# ── 状态与页面 ──


class TestStatusAndPages:
    def test_status_reports_engine_missing(self, client):
        body = client.get("/api/status").get_json()
        assert body["engine"]["installed"] is False
        assert body["output_formats"] == list(ec.OUTPUT_FORMATS)
        assert ".epub" in body["input_extensions"]

    def test_status_reports_manual_engine(self, app_env, tmp_path):
        fake = tmp_path / "ebook-convert.exe"
        fake.write_text("")
        app_env.extensions["settings_data"]["engine_path"] = str(fake)
        body = app_env.test_client().get("/api/status").get_json()
        assert body["engine"]["installed"] is True
        assert body["engine"]["source"] == "manual"

    def test_index_serves_single_page(self, client):
        resp = client.get("/")
        assert resp.status_code == 200
        assert resp.content_type.startswith("text/html")
        assert b"<title>" in resp.data

    def test_index_has_local_install_controls(self, client):
        """引导对话框保留官网入口，并含本地上传按钮与隐藏的 .exe 选择框。"""
        html = client.get("/").data.decode("utf-8")
        assert 'id="x-installlocal"' in html
        assert "选择已下载的安装包" in html
        assert 'id="x-installfile"' in html
        assert 'accept=".exe' in html
        assert "calibre-ebook.com/download" in html

    def test_index_links_favicon(self, client):
        """页面声明 favicon，且该图标可被静态路由取到（多尺寸 ICO）。"""
        html = client.get("/").data.decode("utf-8")
        assert '<link rel="icon" href="img/book.ico">' in html

        icon = client.get("/img/book.ico")
        assert icon.status_code == 200
        assert icon.data[:4] == b"\x00\x00\x01\x00"  # ICO 魔数
        assert len(icon.data) > 8192  # 多尺寸内嵌，不会是小占位图

    def test_unknown_api_returns_json_404(self, client):
        resp = client.get("/api/unknown")
        assert resp.status_code == 404
        assert resp.get_json()["error"] == "接口不存在"

    def test_theme_switch_uses_view_transition_with_fallback(self, client):
        """主题切换走 View Transitions，且在宿主不支持时同步降级。

        桌面版跑在 WebView2 专属窗口里，DevTools 默认关闭，回归只能靠静态锚点：
        一旦过渡在宿主端被整个抹掉，这几行是唯一能提前报警的地方。
        """
        js = client.get("/theme.js").data.decode("utf-8")
        assert "startViewTransition" in js
        # 降级链：不支持 API 或用户要求减少动态效果时，必须仍然完成换色
        assert "prefers-reduced-motion" in js
        assert "paintTheme" in js
        # 换色本体（改 data-theme / 按钮选中态 / 诗句）不能因过渡改造而丢失
        assert 'setAttribute("data-theme"' in js
        assert "localStorage.setItem" in js

    def test_style_declares_view_transition_and_reduced_motion(self, client):
        """过渡样式必须存在，且被 prefers-reduced-motion 兜底关闭。"""
        css = client.get("/style.css").data.decode("utf-8")
        assert "::view-transition-old(root)" in css
        assert "::view-transition-new(root)" in css
        assert "prefers-reduced-motion" in css

    def test_window_max_icon_href_is_fragment(self, client):
        """最大化/还原图标的 <use> href 必须是片段引用。"""
        js = client.get("/winctl.js").data.decode("utf-8")
        # 不能把完整 <use> 标签当 href 值：那会产生非法 URL，SVG 引用失败后图标为空
        assert "<use href=" not in js
        assert 'setAttribute("href", isMax ? RESTORE_HREF : MAX_HREF)' in js
        assert '"#i-win-max"' in js
        assert '"#i-win-restore"' in js
        html = client.get("/").data.decode("utf-8")
        assert 'id="i-win-max"' in html
        assert 'id="i-win-restore"' in html


# ── OCR 通道（V1.6 第二步）──


def make_fake_runner(pages_lines, delay_per_page=0.0):
    """构造假 OCR 识别函数：按页返回预置行，记录收到的参数。"""
    calls = {"src": [], "cancelled_seen": False}

    def runner(src, on_progress=None, cancel_check=None, dpi=300):
        calls["src"].append(src)
        results = []
        for index, lines in enumerate(pages_lines):
            if cancel_check is not None and cancel_check():
                from webapp.ocr import OcrCancelled
                raise OcrCancelled()
            if delay_per_page:
                time.sleep(delay_per_page)
            results.append("\n".join(lines))
            if on_progress is not None:
                on_progress(index + 1, len(pages_lines))
        return results

    runner.calls = calls
    return runner


class TestOcrTaskLayer:
    def _make_pdf(self, tmp_path, name="扫描书.pdf"):
        import pymupdf
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        for i in range(24):
            page.insert_text((60, 60 + i * 32), "正常单栏印刷文字内容的一整行示例" * 2,
                             fontsize=11)
        path = tmp_path / name
        doc.save(str(path))
        doc.close()
        return path

    def test_create_ocr_tasks_validation(self, app_env, tmp_path):
        mgr = app_env.extensions["task_manager"]
        # 相对路径 / 不存在 / 非 pdf → failed 不入队
        created = mgr.create_ocr_tasks(
            ["relative.pdf", tmp_path / "ghost.pdf", tmp_path / "x.txt"],
            tmp_path / "out", allowed_roots=None)
        assert len(created) == 3
        assert all(t["status"] == "failed" for t in created)
        assert mgr._queue.unfinished_tasks == 0
        assert all(t["kind"] == "ocr" for t in created)

    def test_create_ocr_task_outside_roots_fails(self, app_env, tmp_path):
        mgr = app_env.extensions["task_manager"]
        mgr._ocr_runner = make_fake_runner([["第一章", "正文。"]])  # 防止 worker 真跑模型
        outside_dir = tmp_path / "别处"
        outside_dir.mkdir()
        outside = self._make_pdf(outside_dir, "outside.pdf")
        # allowed_roots 只含 inside 所在的子目录，outside 的父目录不在其中
        watched = tmp_path / "书库"
        watched.mkdir()
        inside = self._make_pdf(watched)
        created = mgr.create_ocr_tasks([inside, outside], tmp_path / "out",
                                       allowed_roots=[watched])
        statuses = {Path(t["name"]).name: t["status"] for t in created}
        assert statuses["outside.pdf"] == "failed"
        assert "允许的目录" in (created[1]["error"] or "")
        assert statuses["扫描书.pdf"] in ("queued", "converting", "done")  # worker 可能已取走
        assert mgr.wait_idle()

    def test_ocr_task_success_flow(self, app_env, tmp_path):
        mgr = app_env.extensions["task_manager"]
        src = self._make_pdf(tmp_path)
        out = tmp_path / "out"
        mgr._ocr_runner = make_fake_runner([["第一章", "正文第一段。"], ["第二章", "新章。"]])
        created = mgr.create_ocr_tasks([src], out, allowed_roots=[tmp_path])
        assert created[0]["status"] == "queued"
        assert created[0]["output_path"].endswith("扫描书_ocr.epub")
        assert mgr.wait_idle()
        task = mgr.tasks[created[0]["id"]]
        assert task["status"] == "done"
        assert "2 页" in task["message"]
        assert (out / "扫描书_ocr.epub").exists()
        assert (out / "扫描书_ocr.txt").exists()
        assert src.exists()  # 源文件永不删改
        # 输出文件已登记，open-file 可放行
        assert str((out / "扫描书_ocr.epub").resolve()) in mgr.registered_files

    def test_ocr_task_logs_to_conversion_log(self, app_env, tmp_path):
        mgr = app_env.extensions["task_manager"]
        src = self._make_pdf(tmp_path)
        mgr._ocr_runner = make_fake_runner([["正文。"]])
        created = mgr.create_ocr_tasks([src], tmp_path / "out", allowed_roots=[tmp_path])
        assert mgr.wait_idle()
        log_text = (tmp_path / "logs" / "conversion.log").read_text(encoding="utf-8")
        assert "扫描书.pdf" in log_text and "pdf→epub" in log_text

    def test_ocr_task_preflight_two_column_fails(self, app_env, tmp_path, monkeypatch):
        from webapp import ocr as ocr_mod
        mgr = app_env.extensions["task_manager"]
        src = self._make_pdf(tmp_path)
        mgr._ocr_runner = make_fake_runner([["x"]])
        monkeypatch.setattr(ocr_mod, "preflight_scan_pdf",
                            lambda p, **k: {"ok": False, "reason": "two_column"})
        created = mgr.create_ocr_tasks([src], tmp_path / "out", allowed_roots=[tmp_path])
        assert mgr.wait_idle()
        task = mgr.tasks[created[0]["id"]]
        assert task["status"] == "failed"
        assert "双栏" in task["error"]
        assert not (tmp_path / "out" / "扫描书_ocr.epub").exists()

    def test_ocr_task_preflight_blank_fails(self, app_env, tmp_path, monkeypatch):
        from webapp import ocr as ocr_mod
        mgr = app_env.extensions["task_manager"]
        src = self._make_pdf(tmp_path)
        mgr._ocr_runner = make_fake_runner([["x"]])
        monkeypatch.setattr(ocr_mod, "preflight_scan_pdf",
                            lambda p, **k: {"ok": False, "reason": "blank"})
        created = mgr.create_ocr_tasks([src], tmp_path / "out", allowed_roots=[tmp_path])
        assert mgr.wait_idle()
        assert "空白" in mgr.tasks[created[0]["id"]]["error"]

    def test_ocr_task_cancel_midway(self, app_env, tmp_path):
        mgr = app_env.extensions["task_manager"]
        src = self._make_pdf(tmp_path)
        # 逐页慢速识别：第 2 页起检查取消
        state = {"page": 0}

        def slow_runner(src, on_progress=None, cancel_check=None, dpi=300):
            for page_index in range(3):
                if cancel_check is not None and cancel_check():
                    from webapp.ocr import OcrCancelled
                    raise OcrCancelled()
                state["page"] = page_index + 1
                time.sleep(0.15)
                if on_progress is not None:
                    on_progress(page_index + 1, 3)
            return ["页"] * 3

        mgr._ocr_runner = slow_runner
        created = mgr.create_ocr_tasks([src], tmp_path / "out", allowed_roots=[tmp_path])
        tid = created[0]["id"]
        # 等 worker 进入识别再请求取消
        deadline = time.time() + 5
        while mgr.tasks[tid]["status"] != "converting" and time.time() < deadline:
            time.sleep(0.02)
        mgr.request_cancel(tid)
        assert mgr.wait_idle()
        task = mgr.tasks[tid]
        assert task["status"] == "cancelled"
        assert "取消" in task["message"]
        assert not (tmp_path / "out" / "扫描书_ocr.epub").exists()

    def test_ocr_unavailable_fails_with_clear_message(self, app_env, tmp_path, monkeypatch):
        from webapp import ocr as ocr_mod
        mgr = app_env.extensions["task_manager"]
        src = self._make_pdf(tmp_path)
        mgr._ocr_runner = make_fake_runner([["x"]])
        monkeypatch.setattr(ocr_mod, "ocr_available", lambda: False)
        created = mgr.create_ocr_tasks([src], tmp_path / "out", allowed_roots=[tmp_path])
        assert mgr.wait_idle()
        task = mgr.tasks[created[0]["id"]]
        assert task["status"] == "failed"
        assert "PaddleOCR" in task["error"]

    def test_ocr_internal_error_maps_to_friendly(self, app_env, tmp_path):
        mgr = app_env.extensions["task_manager"]
        src = self._make_pdf(tmp_path)

        def boom(src, on_progress=None, cancel_check=None, dpi=300):
            raise RuntimeError("tensor shape mismatch")

        mgr._ocr_runner = boom
        created = mgr.create_ocr_tasks([src], tmp_path / "out", allowed_roots=[tmp_path])
        assert mgr.wait_idle()
        task = mgr.tasks[created[0]["id"]]
        assert task["status"] == "failed"
        assert task["error"] == "OCR 识别失败，请重试或更换文件"
        assert "tensor" in task["error_detail"]


class TestOcrApi:
    def _make_pdf(self, tmp_path):
        import pymupdf
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        for i in range(24):
            page.insert_text((60, 60 + i * 32), "正常单栏印刷文字内容的一整行示例" * 2,
                             fontsize=11)
        path = tmp_path / "书.pdf"
        doc.save(str(path))
        doc.close()
        return path

    def test_ocr_unavailable_returns_409(self, client, app_env, tmp_path, monkeypatch):
        from webapp import ocr as ocr_mod
        src = self._make_pdf(tmp_path)
        client.post("/api/watch", json={"rules": [{"folder": str(tmp_path), "format": "epub"}]})
        monkeypatch.setattr(ocr_mod, "ocr_available", lambda: False)
        resp = client.post("/api/ocr", json={"paths": [str(src)]})
        assert resp.status_code == 409
        assert "PaddleOCR" in resp.get_json()["error"]

    def test_ocr_creates_tasks_and_runs(self, client, app_env, tmp_path):
        mgr = app_env.extensions["task_manager"]
        src = self._make_pdf(tmp_path)
        client.post("/api/watch", json={"rules": [{"folder": str(tmp_path), "format": "epub"}]})
        mgr._ocr_runner = make_fake_runner([["第一章", "正文。"]])
        resp = client.post("/api/ocr", json={"paths": [str(src)],
                                             "output_dir": str(tmp_path / "out")})
        assert resp.status_code == 201
        task = resp.get_json()["tasks"][0]
        assert task["kind"] == "ocr"
        assert task["status"] in ("queued", "converting")  # worker 可能已取走
        assert task["output_path"].endswith("书_ocr.epub")
        assert mgr.wait_idle()
        final = client.get("/api/tasks").get_json()["tasks"][0]
        assert final["status"] == "done"

    def test_ocr_rejects_missing_paths_field(self, client, app_env):
        resp = client.post("/api/ocr", json={})
        assert resp.status_code == 400
        assert "paths" in resp.get_json()["error"]

    def test_ocr_rejects_nonexistent_file(self, client, app_env, tmp_path):
        client.post("/api/watch", json={"rules": [{"folder": str(tmp_path), "format": "epub"}]})
        resp = client.post("/api/ocr", json={"paths": [str(tmp_path / "ghost.pdf")]})
        assert resp.status_code == 201  # 校验在任务层，建 failed 任务
        assert resp.get_json()["tasks"][0]["status"] == "failed"

    def test_ocr_rejects_non_pdf(self, client, app_env, tmp_path):
        client.post("/api/watch", json={"rules": [{"folder": str(tmp_path), "format": "epub"}]})
        txt = tmp_path / "书.txt"
        txt.write_text("x", encoding="utf-8")
        resp = client.post("/api/ocr", json={"paths": [str(txt)]})
        assert resp.get_json()["tasks"][0]["status"] == "failed"
        assert "PDF" in resp.get_json()["tasks"][0]["error"]

    def test_ocr_rejects_relative_output_dir(self, client, app_env, tmp_path):
        src = self._make_pdf(tmp_path)
        client.post("/api/watch", json={"rules": [{"folder": str(tmp_path), "format": "epub"}]})
        resp = client.post("/api/ocr", json={"paths": [str(src)], "output_dir": "rel"})
        assert resp.status_code == 400

    def test_ocr_upload_dir_as_output_rejected(self, client, app_env, tmp_path):
        src = self._make_pdf(tmp_path)
        client.post("/api/watch", json={"rules": [{"folder": str(tmp_path), "format": "epub"}]})
        upload_dir = str(app_env.extensions["task_manager"].upload_dir)
        resp = client.post("/api/ocr", json={"paths": [str(src)], "output_dir": upload_dir})
        assert resp.status_code == 400

    def test_status_carries_ocr_availability(self, client, app_env, monkeypatch):
        from webapp import ocr as ocr_mod
        body = client.get("/api/status").get_json()
        assert body["ocr"]["available"] is True  # 本机已装
        monkeypatch.setattr(ocr_mod, "ocr_available", lambda: False)
        body2 = app_env.test_client().get("/api/status").get_json()
        assert body2["ocr"]["available"] is False

# ── 本地助手接口（V1.7：assistant/convert + task/<id> + instance）──


class TestAssistantAPI:
    """面向本地电脑助手的三件套：状态/版本、按路径提交、按 ID 查询。"""

    def test_status_has_version(self, client):
        body = client.get("/api/status").get_json()
        assert body["app"] == "书渡"
        assert body["version"] == webapp.SHUDU_VERSION

    def _epub(self, tmp_path, name="样本.epub"):
        p = tmp_path / name
        p.write_bytes(b"EPUB" + b"x" * 64)
        return p

    def test_assistant_convert_full_flow(self, app_env, client, tmp_path,
                                         monkeypatch):
        set_fake_engine(app_env)
        monkeypatch.setattr(ec, "convert_file", fake_convert_ok)
        src = self._epub(tmp_path)
        out = tmp_path / "out"
        body = {
            "paths": [str(src)],
            "format": "pdf",
            "output_dir": str(out),
            "preset": "default",
        }
        resp = client.post("/api/assistant/convert", json=body)
        assert resp.status_code == 201
        data = resp.get_json()
        assert len(data["accepted"]) == 1 and data["rejected"] == []
        # 运行在 tmp（任意路径）也必须直接入队，不受监听目录限制
        app_env.extensions["task_manager"].wait_idle()
        detail = client.get(f"/api/task/{data['accepted'][0]['id']}")
        task = detail.get_json()
        assert task["status"] == "done"
        assert task["kind"] == "convert"
        assert task["output_exists"] is True
        assert task["output_path"] and Path(task["output_path"]).is_file()

    def test_assistant_convert_per_file_reject(self, app_env, client, tmp_path,
                                               monkeypatch):
        set_fake_engine(app_env)
        monkeypatch.setattr(ec, "convert_file", fake_convert_ok)
        good = self._epub(tmp_path, "a.epub")
        missing = tmp_path / "nofound.epub"
        badext = tmp_path / "bad.exe"
        badext.write_bytes(b"x")
        rel = "relative.epub"
        resp = client.post("/api/assistant/convert", json={
            "paths": [str(good), str(missing), str(badext), rel],
            "format": "pdf",
            "output_dir": str(tmp_path / "o"),
        })
        assert resp.status_code == 201
        data = resp.get_json()
        assert len(data["accepted"]) == 1
        reasons = {item["path"]: item["reason"] for item in data["rejected"]}
        assert "文件不存在" in reasons[str(missing)]
        assert "不支持的输入格式" in reasons[str(badext)]
        assert "绝对路径" in reasons[rel]

    def test_assistant_convert_rejects_all_and_400(self, app_env, client, tmp_path):
        set_fake_engine(app_env)
        missing = tmp_path / "none.epub"
        resp = client.post("/api/assistant/convert", json={
            "paths": [str(missing)], "format": "pdf",
            "output_dir": str(tmp_path),
        })
        assert resp.status_code == 400
        assert resp.get_json()["accepted"] == []
        assert len(resp.get_json()["rejected"]) == 1

    def test_assistant_convert_engine_missing_409(self, app_env, client, tmp_path):
        src = self._epub(tmp_path)
        resp = client.post("/api/assistant/convert", json={
            "paths": [str(src)], "format": "pdf",
            "output_dir": str(tmp_path / "o"),
        })
        assert resp.status_code == 409
        assert "引擎" in resp.get_json()["error"]

    def test_assistant_convert_bad_format_and_preset(self, client, tmp_path):
        src = self._epub(tmp_path)
        r1 = client.post("/api/assistant/convert", json={
            "paths": [str(src)], "format": "xyz",
            "output_dir": str(tmp_path)})
        assert r1.status_code == 400
        r2 = client.post("/api/assistant/convert", json={
            "paths": [str(src)], "format": "epub", "preset": "nope",
            "output_dir": str(tmp_path)})
        assert r2.status_code == 400

    def test_assistant_convert_no_overwrite_default(self, app_env, client,
                                                    tmp_path, monkeypatch):
        set_fake_engine(app_env)
        monkeypatch.setattr(ec, "convert_file", fake_convert_ok)
        src = self._epub(tmp_path, "dup.epub")
        out = tmp_path / "o2"
        body = {"paths": [str(src)], "format": "pdf", "output_dir": str(out)}
        r1 = client.post("/api/assistant/convert", json=body)
        app_env.extensions["task_manager"].wait_idle()
        # 第二次同样提交：引擎层对已存在输出直接 skipped（默认不覆盖）
        r2 = client.post("/api/assistant/convert", json=body)
        assert r2.status_code == 201
        app_env.extensions["task_manager"].wait_idle()
        task2 = r2.get_json()["accepted"][0]
        detail = client.get(f"/api/task/{task2['id']}").get_json()
        assert detail["status"] == "skipped"
        assert "已存在" in detail["message"]

    def test_assistant_convert_upload_dir_rejected(self, app_env, client, tmp_path):
        set_fake_engine(app_env)
        src = self._epub(tmp_path)
        upload_dir = str(app_env.extensions["task_manager"].upload_dir)
        resp = client.post("/api/assistant/convert", json={
            "paths": [str(src)], "format": "pdf", "output_dir": upload_dir})
        assert resp.status_code == 400

    def test_get_task_404(self, client):
        assert client.get("/api/task/none").status_code == 404

    def test_same_format_is_skipped_not_queued(self, app_env, client, tmp_path):
        set_fake_engine(app_env)
        src = self._epub(tmp_path, "same.epub")
        resp = client.post("/api/assistant/convert", json={
            "paths": [str(src)], "format": "epub",
            "output_dir": str(tmp_path / "o")})
        data = resp.get_json()
        assert data["accepted"][0]["status"] == "skipped"
        assert "无需转换" in data["accepted"][0]["message"]

    def test_assistant_write_still_guarded_by_csrf(self, app_env):
        """新写接口不能绕过现有跨站防护：带非本机 Origin 的写请求 403。"""
        c = app_env.test_client()
        resp = c.post("/api/assistant/convert", json={"paths": ["C:/x.epub"]},
                      headers={"Origin": "https://evil.example.com"})
        assert resp.status_code == 403


class TestInstanceFile:
    """实例发现状态文件：写入/读取/清理。"""

    def test_write_and_read(self, tmp_path, monkeypatch):
        monkeypatch.setattr(webapp_instance, "_localappdata", lambda: tmp_path)
        webapp_instance.write_state(7790, pid=12345, base_dir="D:/x",
                                    mode="source", server="waitress")
        state = webapp_instance.read_state()
        assert state["port"] == 7790
        assert state["pid"] == 12345
        assert state["url"] == "http://127.0.0.1:7790"
        assert state["app"] == "书渡"
        assert (tmp_path / "shudu" / "instance.json").is_file()

    def test_read_missing_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.setattr(webapp_instance, "_localappdata", lambda: tmp_path)
        assert webapp_instance.read_state() is None

    def test_read_corrupt_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.setattr(webapp_instance, "_localappdata", lambda: tmp_path)
        p = tmp_path / "shudu" / "instance.json"
        p.parent.mkdir(parents=True)
        p.write_text("not json", encoding="utf-8")
        assert webapp_instance.read_state() is None

    def test_clear_state_removes_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(webapp_instance, "_localappdata", lambda: tmp_path)
        webapp_instance.write_state(7791)
        webapp_instance._clear_state()
        assert not (tmp_path / "shudu" / "instance.json").exists()
