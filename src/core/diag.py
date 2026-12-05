# -*- coding: utf-8 -*-
"""轻量诊断输出。

为什么用 print 而不是 logging：
  - 用 `启动 LUTBox.pyw` 启动时没有控制台，但启动脚本已经把
    stdout/stderr 重定向到 build/LUTBox-运行日志.txt，所以 print 就够了；
  - 用 `python main.py serve` 启动时直接看控制台。

设置 LUTBOX_DEBUG=1 会额外打印完整堆栈，方便排查。
"""
from __future__ import annotations

import os
import traceback

_DEBUG = os.environ.get("LUTBOX_DEBUG") == "1"


def warn(where: str, exc: BaseException | None = None) -> None:
    """记一条「被静默吞掉」的失败，避免用户数据莫名丢失时毫无线索。"""
    if exc is None:
        print(f"[warn] {where}")
    else:
        print(f"[warn] {where}: {type(exc).__name__}: {exc}")
    if _DEBUG and exc is not None:
        traceback.print_exception(type(exc), exc, exc.__traceback__)
