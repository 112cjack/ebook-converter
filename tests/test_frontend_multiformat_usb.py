# -*- coding: utf-8 -*-
"""前端契约回归：多格式输出与 USB 监听（2026-12-23）。

只做静态锚点断言（桌面窗口版无 DevTools，静态锚点是唯一能提前报警的地方），
交互级验证见交付说明中的端到端脚本（mock + 真实后端 CDP 测试）。
"""

from pathlib import Path

import pytest

import ebook_converter as ec
from webapp import create_app


STATIC = Path(__file__).resolve().parent.parent / "webapp" / "static"
_CLIENT = {}


def get_client():
    """模块级共享测试客户端（只读静态资源，不写磁盘）。"""
    if "client" not in _CLIENT:
        app = create_app(testing=True)
        _CLIENT["app"] = app
        _CLIENT["client"] = app.test_client()
    return _CLIENT["client"]


@pytest.fixture(scope="module", autouse=True)
def _stop_watcher():
    yield
    app = _CLIENT.get("app")
    if app is not None:
        app.extensions["watcher"].stop()


def asset(name):
    resp = get_client().get("/" + name)
    assert resp.status_code == 200
    return resp.data.decode("utf-8")


# ── 多格式输出 ──


def test_index_has_multi_format_controls():
    html = asset("index.html")
    # 多选提示 + 预计任务数区域 + 分组容器
    assert 'id="x-plan"' in html
    assert "可多选" in html
    assert 'id="x-list"' in html
    # 三段提示文案来自同一处（render.js 填充）
    assert 'id="x-go"' in html


def test_seg_buttons_support_multi_select():
    js = asset("render.js")
    # 多选切换（不再是单选 state.to = fmt）
    assert "function toggleFormat" in js
    assert "aria-pressed" in js
    assert "selectedFormats" in js
    # 预计任务数
    assert "function planTasks" in js
    assert "预计 " in js
    assert "尚未选择输出格式" in js


def test_list_groups_by_source_and_format_with_task_ids():
    js = asset("render.js")
    # 按源文件分组、按 format_out 取最新尝试
    assert "function latestPerFormat" in js
    assert "function renderGroup" in js
    assert "function renderFormatRow" in js
    # 操作绑定 task.id（行上带 data-task-id，不再按 upload 单条渲染）
    assert "row.dataset.taskId = task.id" in js
    assert "row.dataset.format = task.format_out" in js
    # 保留旧接口但不再是数据源
    assert "S.latestPerFormat = latestPerFormat" in js
    assert "S.taskById = taskById" in js


def test_actions_post_formats_array_and_retry_by_format():
    js = asset("actions.js")
    # 单选传 format，多选传 formats 数组
    assert "body.formats = item.formats" in js
    assert "body.format = item.formats[0]" in js
    # 只重试失败格式：从任务对象读取 preset/output_dir/overwrite 原参数
    assert "function retryTask" in js
    assert "task.preset" in js
    assert "task.output_dir" in js
    # 单项取消绑定 task.id
    assert "task_id: taskId" in js


def test_css_keeps_body_transparent_and_row_grid():
    css = asset("style.css")
    # 铁律：body 背景必须 transparent（否则背景图被盖住）
    assert "background: transparent;" in css
    assert ".x-texbg" in css
    # 组头仍用 5 列显式 grid，防止历史重叠事故回归
    assert ".x-row{" in css
    assert "grid-template-columns: 4px minmax(0, 1fr) auto minmax(0, auto) auto;" in css


# ── USB 独立监听 ──


def test_usb_script_is_referenced_and_loaded():
    html = asset("index.html")
    assert 'src="usb.js"' in html
    js = asset("usb.js")
    assert "Shudu" in js
    assert "/api/usb" in js


def test_usb_panel_and_card_shells_exist():
    html = asset("index.html")
    assert 'id="x-usbcard"' in html
    assert 'id="x-usbrules"' in html
    assert 'id="x-usbaddrule"' in html
    assert 'id="x-usbdevs"' in html
    assert 'id="x-usbevents"' in html
    assert 'id="x-usbnote"' in html
    # 独立于文件夹监听（两种规则都在设置里，但 USB 是独立字段）
    assert "USB 设备监听" in html
    assert "默认关闭" in html


def test_usb_requires_explicit_enable_and_handles_404():
    js = asset("usb.js")
    # 默认不启用：只渲染 enabled===true 为准，新增规则 enabled:false
    assert "enabled: false" in js
    assert "r.enabled" in js
    # 后端不支持 /api/usb（404）时明确提示，不阻塞普通转换
    assert 'err.status === 404' in js
    assert "usbUnsupported" in js
    assert "当前后端未提供 USB 监听接口" in js
    # 拔盘保留规则：设备离线只是展示标记
    assert "离线" in js
    # 全量保存 {"rules": [...]}
    assert 'JSON.stringify({ rules: rules })' in js


def test_status_advertises_multi_formats():
    body = get_client().get("/api/status").get_json()
    assert len(body["output_formats"]) >= 10
    assert list(body["output_formats"]) == list(ec.OUTPUT_FORMATS)
