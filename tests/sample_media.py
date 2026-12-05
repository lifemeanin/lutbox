# -*- coding: utf-8 -*-
"""测试用样片的定位。

别人克隆仓库后通常没有我们调试用的那批 ARW/视频，
所以这里做三件事：
  1. 优先读环境变量 LUTBOX_SAMPLE_DIR（CI 里挂载样片用）；
  2. 其次用作者本机的 Pictures/2026-11-20；
  3. 都没有就在 Pictures 下浅扫一遍找任意 ARW。

找不到时各套件会自己打印「跳过」，而不是报一堆错误。
"""
from __future__ import annotations

import os
from pathlib import Path


def sample_dir() -> Path:
    """样片目录。"""
    env = os.environ.get("LUTBOX_SAMPLE_DIR")
    if env:
        p = Path(env)
        if p.is_dir():
            return p
    d = Path.home() / "Pictures" / "2026-11-20"
    if d.is_dir():
        return d
    return Path.home() / "Pictures"


def find_arw() -> Path | None:
    """找一个可用于测试的 RAW 文件。"""
    root = sample_dir()
    if not root.is_dir():
        return None
    for pat in ("*.ARW", "*.arw", "*.DNG", "*.dng"):
        hits = sorted(root.glob(pat))
        if hits:
            return hits[0]
    # 退一步：往下一层找
    for pat in ("*.ARW", "*.arw", "*.DNG", "*.dng"):
        hits = sorted(root.rglob(pat))
        if hits:
            return hits[0]
    return None


def find_video() -> Path | None:
    """找一个可用于测试的视频文件。"""
    for base in (sample_dir(), Path.home() / "Videos"):
        if not base.is_dir():
            continue
        for pat in ("*.mp4", "*.MP4", "*.mov", "*.MOV"):
            hits = sorted(base.rglob(pat))
            if hits:
                return hits[0]
    return None
