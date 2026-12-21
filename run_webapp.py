# -*- coding: utf-8 -*-
"""PyInstaller 打包入口。

桌面模式（默认）：用 pywebview 开一个专属应用窗口（无地址栏、无控制台），
关窗即退出程序。Calibre 本体不打包，运行时自动探测并引导安装。

回退链：pywebview 不可用 → 系统默认浏览器打开（原行为）。
"""

import threading
import time
import urllib.request


def _wait_http(port, timeout=10.0):
    """轮询直到本机 HTTP 服务可达，返回 True/False。"""
    url = f"http://127.0.0.1:{port}/"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0):
                return True
        except Exception:
            time.sleep(0.15)
    return False


def _serve_bg(app, port):
    """窗口模式：HTTP 服务在后台线程常驻（waitress 阻塞直至进程退出）。"""
    from webapp.app import serve
    serve(app, port)


class _WindowApi:
    """暴露给页面 JS 的窗口控制 API（半无边框模式：隐藏标题栏，保留边框）。

    前端用法（pywebview 注入全局对象 window.pywebview）：
      window.pywebview.api.minimize()
      window.pywebview.api.toggle_maximize()
      window.pywebview.api.is_maximized()   # 返回 bool（Promise）
      window.pywebview.api.close_window()
    拖拽：给页面顶部标题区元素加 class="pywebview-drag-region"。

    注意：pywebview 调用 js_api 方法时会附带额外参数，所有方法必须兼容 *args。
    """

    def __init__(self):
        self._max = False  # 自持最大化状态（pywebview Window 无公开只读属性）

    def minimize(self, *args):
        import webview
        if webview.windows:
            webview.windows[0].minimize()

    def toggle_maximize(self, *args):
        import webview
        if webview.windows:
            win = webview.windows[0]
            if self._max:
                win.restore()
                self._max = False
            else:
                win.maximize()
                self._max = True

    def is_maximized(self, *args):
        return self._max

    def close_window(self, *args):
        import webview
        if webview.windows:
            webview.windows[0].destroy()


def main():
    from webapp.app import create_app, find_free_port, DEFAULT_PORT, PORT_TRIES

    app = create_app()
    port = find_free_port()
    if port is None:
        print(f"错误：端口 {DEFAULT_PORT}~{DEFAULT_PORT + PORT_TRIES - 1} 均被占用，无法启动。")
        return 1
    url = f"http://127.0.0.1:{port}"

    # 实例发现：写入稳定状态文件（%LOCALAPPDATA%/shudu/instance.json），
    # 本地助手读它即可探知端口，避免连错服务或重复启动
    from webapp import instance
    instance.write_state(port, mode="frozen" if getattr(sys, "frozen", False) else "source")

    # 先试桌面窗口模式（pywebview）
    try:
        import webview
    except ImportError:
        webview = None

    if webview is not None:
        threading.Thread(target=_serve_bg, args=(app, port), daemon=True).start()
        if _wait_http(port):
            print("=== 书渡 · 本地电子书转换 ===")
            print(f"服务地址: {url}  （仅本机访问，不监听局域网）")
            print("已进入桌面窗口模式；关闭窗口即退出程序；转换过程中请勿关闭窗口。")
            webview.create_window(
                "书渡 · 本地电子书转换",
                url,
                width=1280, height=860,
                min_size=(980, 640),
                frameless=True,
                js_api=_WindowApi(),
            )
            webview.start(gui="edgechromium")
            print("窗口已关闭，程序退出。")
            return 0
        print("服务启动失败，回退到浏览器模式。")

    # 回退：浏览器模式（原行为）
    import webbrowser
    from webapp.app import serve
    print("=== 书渡 · 本地电子书转换 ===")
    print(f"服务地址: {url}  （仅本机访问，不监听局域网）")
    print("浏览器未自动打开时，请手动复制上面的地址到浏览器。")
    print("关闭本窗口即退出程序；转换过程中请勿关闭。")
    threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    server = serve(app, port)
    print(f"服务已停止（{server}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
