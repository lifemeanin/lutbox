# -*- coding: utf-8 -*-
"""退出 LUTBox（双击这个文件）。

因为启动器是 pythonw（无窗口）在后台跑，所以需要一个能把它关掉的入口。
会依次尝试各端口上的 /api/quit 接口。
"""
from __future__ import annotations

import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG_DIR = HERE / "build"
PORT_FILE = LOG_DIR / "LUTBox-端口.txt"


def msg(text, title="LUTBox", error=False):
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, title, 0x10 if error else 0x40)
    except Exception:
        pass


def main():
    ports = []
    try:
        if PORT_FILE.exists():
            ports.append(int(PORT_FILE.read_text().strip()))
    except Exception:
        pass
    ports.extend(p for p in range(8765, 8786) if p not in ports)

    for p in ports:
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{p}/api/quit", method="POST")
            with urllib.request.urlopen(req, timeout=2) as r:
                if r.status == 200:
                    try:
                        PORT_FILE.unlink()
                    except Exception:
                        pass
                    msg("LUTBox 已退出。")
                    return 0
        except Exception:
            continue
    msg("没有发现正在运行的 LUTBox。", "LUTBox")
    return 0


if __name__ == "__main__":
    sys.exit(main())
