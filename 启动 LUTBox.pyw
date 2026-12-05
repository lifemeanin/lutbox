# -*- coding: utf-8 -*-
"""LUTBox 启动器（双击这个文件即可）。

为什么是 .pyw 而不是 .bat：
    这台机器启用了 Smart App Control，策略会拦截 .bat / .cmd / .lnk / .ps1
    这类「脚本文件」的启动（报 WinError 4558 / 应用程序控制策略不允许此文件）。
    实测 .pyw 不受拦截（它关联到 pythonw.exe，走正常程序启动路径），
    并且 pythonw 没有黑窗口，体验更像一个真正的桌面软件。

行为：
    * 已在运行  -> 直接打开浏览器，不重复启动
    * 未运行    -> 启动服务 -> 打开浏览器 -> 后台常驻
    * 出错      -> 弹出系统消息框说明原因（并把详情写进日志）
    * 退出      -> 在网页右下角点「退出程序」，或双击「退出 LUTBox.pyw」
"""
from __future__ import annotations

import os
import sys
import traceback
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "src"
LOG_DIR = HERE / "build"
LOG_FILE = LOG_DIR / "LUTBox-运行日志.txt"
PORT_FILE = LOG_DIR / "LUTBox-端口.txt"
DEFAULT_PORTS = range(8765, 8786)

sys.path.insert(0, str(SRC))


# ---------------------------------------------------------------- 工具

def show_message(text: str, title: str = "LUTBox", error: bool = False):
    """无控制台环境下用系统消息框告知用户。"""
    try:
        import ctypes
        flags = 0x10 if error else 0x40     # MB_ICONERROR / MB_ICONINFORMATION
        ctypes.windll.user32.MessageBoxW(0, text, title, flags)
    except Exception:
        pass


def log(text: str):
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(text.rstrip() + "\n")
    except Exception:
        pass


def redirect_stdout():
    """pythonw 没有 stdout/stderr，重定向到日志，避免 print 报错。"""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        f = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
        sys.stdout = f
        sys.stderr = f
    except Exception:
        pass


def find_running_port() -> int | None:
    """看是否有已经跑着的 LUTBox 实例。"""
    import json
    import urllib.request
    # 先读上次记录的端口
    ports = []
    try:
        if PORT_FILE.exists():
            ports.append(int(PORT_FILE.read_text().strip()))
    except Exception:
        pass
    ports.extend(p for p in DEFAULT_PORTS if p not in ports)
    for p in ports:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{p}/api/health", timeout=0.6) as r:
                data = json.loads(r.read().decode("utf-8"))
                if data.get("ok"):
                    return p
        except Exception:
            continue
    return None


# ---------------------------------------------------------------- 主流程

def main() -> int:
    redirect_stdout()
    log("=" * 60)
    log("启动 LUTBox")

    # 1. 已经有实例在跑 -> 直接开浏览器
    running = find_running_port()
    if running:
        url = f"http://127.0.0.1:{running}/"
        log(f"检测到已运行实例，直接打开 {url}")
        webbrowser.open(url)
        show_message(f"LUTBox 已经在运行了，已在浏览器中打开：\n\n{url}", "LUTBox")
        return 0

    # 2. 检查 ffmpeg
    try:
        from core import ffmpeg as ffmod
        info = ffmod.find_ffmpeg()
    except Exception as e:
        log(traceback.format_exc())
        show_message(f"加载核心模块失败：\n{e}\n\n详情见日志：\n{LOG_FILE}", "LUTBox 启动失败", True)
        return 1

    if info is None:
        show_message(
            "没有找到可用的 ffmpeg。\n\n"
            "请把 ffmpeg.exe 放进本程序的 bin 文件夹，\n"
            f"或设置环境变量 LUTBOX_FFMPEG 指向它。\n\n日志：{LOG_FILE}",
            "LUTBox 启动失败", True)
        return 1

    log(f"ffmpeg: {info.path}  版本 {info.version}  编码器 {info.video_encoder()[0]}")

    # 3. 启动服务
    try:
        from core import server as srv
        httpd = srv.serve(port=DEFAULT_PORTS.start)
        port = httpd.server_address[1]
    except Exception as e:
        log(traceback.format_exc())
        show_message(f"启动本地服务失败：\n{e}\n\n日志：{LOG_FILE}", "LUTBox 启动失败", True)
        return 1

    url = f"http://127.0.0.1:{port}/"
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        PORT_FILE.write_text(str(port), encoding="utf-8")
    except Exception:
        pass
    log(f"服务已启动: {url}")

    # 4. 打开浏览器
    try:
        webbrowser.open(url)
    except Exception:
        log("浏览器打开失败")

    # 5. 常驻
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    except Exception:
        log(traceback.format_exc())
    finally:
        try:
            httpd.server_close()
        except Exception:
            pass
        log("服务已停止")
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except Exception:
        log(traceback.format_exc())
        show_message(
            "启动时发生未预期的错误。\n\n"
            f"详情已写入日志：\n{LOG_FILE}",
            "LUTBox 启动失败", True)
        code = 1
    sys.exit(code)
