# -*- coding: utf-8 -*-
"""实例发现：向本地助手提供"程序正在运行、端口多少"的可靠探知手段。

pywebview 桌面模式 + 端口从 7788 起动态分配（可能 7789/7790...），
外部助手无法仅凭端口号确定连到的是书渡。本模块在每次服务启动时把
pid / 端口 / URL / 启动时间写入一个稳定的状态文件（非敏感信息），
进程退出后文件随之清空；助手"读文件 → 连不上 → 程序未运行"即可。

状态文件位置：%LOCALAPPDATA%/shudu/instance.json（打包版与源码版一致）。
"""

import atexit
import json
import os
import sys
import time
from pathlib import Path

_lock = __import__("threading").Lock()
_active_path = None


def _localappdata():
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base)
    # 非 Windows 回退：XDG 数据目录或临时目录
    base = os.environ.get("XDG_DATA_HOME")
    if base:
        return Path(base)
    return Path.home() / ".local" / "share"


def state_path():
    """状态文件路径（目录固定，不随基目录变化）。"""
    return _localappdata() / "shudu" / "instance.json"


def write_state(port, pid=None, base_dir=None, mode="source", server="waitress"):
    """服务启动后写入实例状态。重复调用覆盖（只保留最新实例，单实例场景）。"""
    global _active_path
    if pid is None:
        pid = os.getpid()
    state = {
        "app": "书渡",
        "pid": int(pid),
        "port": int(port),
        "url": f"http://127.0.0.1:{port}",
        "started_at": int(time.time()),
        "mode": mode,        # source=源码版 / frozen=打包版
        "server": server,    # waitress / flask-dev
        "base_dir": str(base_dir) if base_dir else "",
    }
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        _active_path = path
        path.write_text(
            json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        atexit.register(_clear_state)


def _clear_state():
    """进程退出时清掉状态文件（注册在 write_state 里）。"""
    global _active_path
    with _lock:
        path = _active_path or state_path()
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        _active_path = None


def read_state():
    """读取状态文件内容；文件不存在/损坏/字段缺失时返回 None。"""
    try:
        raw = state_path().read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        if not all(k in data for k in ("app", "pid", "port", "url")):
            return None
        return data
    except (OSError, ValueError):
        return None


def is_running():
    """按状态文件判断程序是否在运行（探测端口可达性）。"""
    state = read_state()
    if state is None:
        return False
    import socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(0.3)
        sock.connect(("127.0.0.1", int(state["port"])))
        return True
    except OSError:
        return False
    finally:
        sock.close()
