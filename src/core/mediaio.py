# -*- coding: utf-8 -*-
"""测试用图像 IO 与图案生成（不依赖 numpy/PIL，全 stdlib）。

ffmpeg 对 PPM 输入输出都是无损的（rgb24），因此可以用 PPM 做像素级
黄金测试：写一个已知像素值的 PPM -> ffmpeg 走一遍管线 -> 读回 PPM 比对。
"""
from __future__ import annotations

import struct
from pathlib import Path
from typing import Iterable


def write_ppm(path: Path | str, width: int, height: int, pixels: bytes) -> Path:
    """写二进制 PPM (P6)。pixels 必须是 RGB 顺序的 width*height*3 字节。"""
    if len(pixels) != width * height * 3:
        raise ValueError(f"像素数据长度错误: {len(pixels)} != {width*height*3}")
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "wb") as f:
        f.write(b"P6\n%d %d\n255\n" % (width, height))
        f.write(pixels)
    return p


def read_ppm(path: Path | str) -> tuple[int, int, bytes]:
    """读 P6 PPM，返回 (宽, 高, RGB 字节)。"""
    data = Path(path).read_bytes()
    if not data.startswith(b"P6"):
        raise ValueError("不是 P6 PPM")
    pos = 2
    fields: list[int] = []
    while len(fields) < 3:
        while data[pos:pos + 1].isspace():
            pos += 1
        if data[pos:pos + 1] == b"#":
            while data[pos:pos + 1] not in (b"\n", b""):
                pos += 1
            continue
        start = pos
        while data[pos:pos + 1] and not data[pos:pos + 1].isspace():
            pos += 1
        fields.append(int(data[start:pos]))
    pos += 1  # 单个空白
    w, h, maxv = fields
    if maxv != 255:
        raise ValueError(f"仅支持 8bit PPM，当前 maxval={maxv}")
    return w, h, data[pos:pos + w * h * 3]


def make_ramp(width: int = 512, height: int = 64) -> bytes:
    """水平灰阶斜坡 + 三条通道独立斜坡，覆盖 0-255 全部码值。"""
    px = bytearray()
    for y in range(height):
        band = y * 3 // height  # 0,1,2
        for x in range(width):
            v = round(x * 255 / (width - 1))
            if band == 0:
                px += bytes((v, v, v))
            elif band == 1:
                px += bytes((v, 0, 0))
            else:
                px += bytes((0, 0, v))
    return bytes(px)


def make_color_grid(width: int = 96, height: int = 96) -> bytes:
    """4x4 网格，每格一种饱和色/肤色/记忆色，用于色偏与饱和度测试。"""
    colors = [
        (255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0),
        (0, 255, 255), (255, 0, 255), (128, 128, 128), (255, 255, 255),
        (0, 0, 0), (224, 172, 138), (173, 140, 120), (120, 90, 70),
        (60, 120, 60), (90, 140, 200), (200, 160, 60), (30, 30, 60),
    ]
    px = bytearray()
    for y in range(height):
        for x in range(width):
            idx = (y * 4 // height) * 4 + (x * 4 // width)
            px += bytes(colors[idx])
    return bytes(px)


def make_bars(width: int = 640, height: int = 360) -> bytes:
    """简易彩条（含黑、白、灰与三原色），给演示和肉眼检查用。"""
    bars = [(255, 255, 255), (255, 255, 0), (0, 255, 255), (0, 255, 0),
            (255, 0, 255), (255, 0, 0), (0, 0, 255), (0, 0, 0),
            (40, 40, 40), (80, 80, 80), (128, 128, 128), (200, 200, 200)]
    px = bytearray()
    for y in range(height):
        for x in range(width):
            px += bytes(bars[x * len(bars) // width])
    return bytes(px)


def make_gradient_2d(width: int = 256, height: int = 256) -> bytes:
    """二维渐变（红/绿轴），能一眼看出 3D LUT 的串色与插值问题。"""
    px = bytearray()
    for y in range(height):
        g = round(y * 255 / (height - 1))
        for x in range(width):
            r = round(x * 255 / (width - 1))
            px += bytes((r, g, 255 - r))
    return bytes(px)


def make_log_test_pattern(lin_to_log, width: int = 512, height: int = 64) -> bytes:
    """生成 log 编码的斜坡，用来测「log 素材还原」链路。

    同时给出参考线性值（返回 bytes 与期望的线性反射率数组）。
    """
    px = bytearray()
    for x in range(width):
        lin = x / (width - 1)
        v = max(0, min(255, round(lin_to_log(lin) * 255)))
        px += bytes((v, v, v))
    return bytes(px)


def dm(path: Path | str) -> str:
    """把 Windows 路径转成 ffmpeg 滤镜字符串里的安全形式。"""
    return str(Path(path).resolve()).replace("\\", "/").replace(":", r"\:")


def hexdump_brief(b: bytes, n: int = 16) -> str:
    return " ".join(f"{x:02x}" for x in b[:n]) + (" ..." if len(b) > n else "")
