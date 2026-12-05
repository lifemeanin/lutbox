# -*- coding: utf-8 -*-
"""ffmpeg 定位与调用封装。

本机现实：python 子进程的 stdio 管道被沙箱封禁，但只要把 output 重定向到
文件就能跑。因此这里统一用文件重定向 + 轮询日志的方式来执行 ffmpeg，
既能在开发期被自动化测试驱动，也能在用户机器上正常工作。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

APP_DIR = Path(__file__).resolve().parent.parent.parent   # 项目根目录（src\core\x.py -> 上三级）

# ---------------------------------------------------------------- 查找 ffmpeg

_SEARCH_NAMES = ("ffmpeg.exe", "ffmpeg")


def _candidates() -> Iterable[Path]:
    env = os.environ.get("LUTBOX_FFMPEG")
    if env:
        yield Path(env)
    envdir = os.environ.get("LUTBOX_FFMPEG_DIR")
    if envdir:
        yield Path(envdir) / "ffmpeg.exe"

    # 应用自带的 bin 目录（打包时把 ffmpeg 放这里）
    yield APP_DIR / "bin" / "ffmpeg.exe"
    yield APP_DIR / "vendor" / "ffmpeg" / "bin" / "ffmpeg.exe"

    # PATH
    exe = shutil.which("ffmpeg")
    if exe:
        yield Path(exe)

    # 常见位置（含剪辑软件自带的构建）
    roots = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links",
        Path("C:/ffmpeg/bin"),
        Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "ffmpeg" / "bin",
        Path(os.environ.get("ProgramData", "C:/ProgramData")) / "chocolatey" / "bin",
    ]
    for r in roots:
        yield r / "ffmpeg.exe"

    # 剪映 / CapCut 系列（用户机器上已验证存在，含 lut3d + h264_amf）
    for base in (Path("D:/软件"), Path("C:/软件"), Path("D:/Program Files"),
                 Path("C:/Program Files"), Path(os.environ.get("LOCALAPPDATA", ""))):
        if not base.is_dir():
            continue
        try:
            for child in base.iterdir():
                if not child.is_dir():
                    continue
                if "jianying" in child.name.lower() or "capcut" in child.name.lower():
                    for sub in child.iterdir():
                        p = sub / "ffmpeg.exe"
                        if p.is_file():
                            yield p
        except OSError:
            continue


@dataclass
class FFmpegInfo:
    path: Path
    version: str
    has_lut3d: bool
    has_amf: bool
    has_libx264: bool
    has_zscale: bool
    encoders: tuple[str, ...] = ()

    def video_encoder(self, prefer: str = "quality") -> tuple[str, list[str]]:
        """选视频编码器。

        prefer="quality"：优先 libx264（画质最好，慢）
        prefer="speed"  ：优先硬件编码（快 1.5-2 倍，画质略逊）
        """
        if prefer == "speed" and self.has_amf:
            return "h264_amf", ["-quality", "quality", "-b:v", "28M"]
        if self.has_libx264:
            return "libx264", ["-preset", "medium", "-crf", "18"]
        if self.has_amf:
            return "h264_amf", ["-b:v", "20M", "-maxrate", "30M", "-bufsize", "30M"]
        return "mpeg4", ["-q:v", "2"]


_cache: dict[str, FFmpegInfo] = {}


def temp_dir(prefix: str = "") -> Path:
    """工作用临时目录：优先用程序目录下的 build/tmp（沙箱/权限更稳），
    不可写时退回系统临时目录。"""
    for base in (APP_DIR / "build" / "tmp", Path(tempfile.gettempdir())):
        try:
            d = base / f"{prefix}{os.getpid()}_{int(time.time()*1000) % 1000000}"
            d.mkdir(parents=True, exist_ok=True)
            probe = d / ".probe"
            probe.write_bytes(b"1")
            probe.unlink()
            return d
        except OSError:
            continue
    raise RuntimeError("没有可写的临时目录")


def _run_capture(exe: str, args: Sequence[str], timeout: float = 30.0) -> tuple[int, str, str]:
    """运行子进程并把 stdout/stderr 落到临时文件（绕开管道限制）。"""
    tmpdir = temp_dir("ff-")
    out_p, err_p = tmpdir / "out.txt", tmpdir / "err.txt"
    try:
        with open(out_p, "wb") as fo, open(err_p, "wb") as fe:
            proc = subprocess.Popen(
                [exe, *args],
                stdout=fo,
                stderr=fe,
                stdin=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                code = -9
        out = out_p.read_bytes().decode("utf-8", "replace")
        err = err_p.read_bytes().decode("utf-8", "replace")
        return code, out, err
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def find_ffmpeg(force: bool = False) -> FFmpegInfo | None:
    key = "info"
    if not force and key in _cache:
        return _cache[key]
    seen: set[str] = set()
    for cand in _candidates():
        try:
            p = cand.expanduser().resolve()
        except OSError:
            continue
        s = str(p).lower()
        if s in seen or not p.is_file():
            continue
        seen.add(s)
        code, out, err = _run_capture(str(p), ["-hide_banner", "-version"], timeout=20)
        if code != 0:
            continue
        text = out + err
        m = re.search(r"ffmpeg version (\S+)", text)
        version = m.group(1) if m else "unknown"
        c2, o2, e2 = _run_capture(str(p), ["-hide_banner", "-filters"], timeout=30)
        filters = o2 + e2
        c3, o3, e3 = _run_capture(str(p), ["-hide_banner", "-encoders"], timeout=30)
        encs = o3 + e3
        info = FFmpegInfo(
            path=p,
            version=version,
            has_lut3d=bool(re.search(r"\blut3d\b", filters)),
            has_amf=bool(re.search(r"\bh264_amf\b", encs)),
            has_libx264=bool(re.search(r"\blibx264\b", encs)),
            has_zscale=bool(re.search(r"\bzscale\b", filters)),
            encoders=tuple(re.findall(r"^\s*V\S*\s+(\w+)", encs, re.M)),
        )
        if info.has_lut3d:
            _cache[key] = info
            return info
    _cache[key] = None  # type: ignore[assignment]
    return None


def require_ffmpeg() -> FFmpegInfo:
    info = find_ffmpeg()
    if info is None:
        raise RuntimeError(
            "没有找到可用的 ffmpeg（需要带 lut3d 滤镜的版本）。\n"
            "解决办法：把 ffmpeg.exe 放到本程序的 bin\\ 目录，或设置环境变量 "
            "LUTBOX_FFMPEG 指向 ffmpeg.exe。"
        )
    return info


# ---------------------------------------------------------------- 执行一次滤镜

@dataclass
class RunResult:
    ok: bool
    seconds: float
    stderr_tail: str
    cmd: list[str] = field(default_factory=list)


def run_ffmpeg(args: Sequence[str], timeout: float = 3600.0, on_progress=None) -> RunResult:
    """执行 ffmpeg；stderr 落盘，支持进度回调（解析 time=）。

    注意轮询间隔：ffmpeg 处理单张图只要 30ms 左右，如果轮询间隔过大，
    「等待」本身就会变成主要延迟。这里用 5ms 起步的自适应间隔。
    """
    info = require_ffmpeg()
    t0 = time.time()
    tmpdir = temp_dir("run-")
    err_p = tmpdir / "err.txt"
    out_p = tmpdir / "out.txt"
    cmd = [str(info.path), "-hide_banner", "-nostdin", *args]
    try:
        with open(out_p, "wb") as fo, open(err_p, "wb") as fe:
            proc = subprocess.Popen(
                cmd, stdout=fo, stderr=fe, stdin=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            interval = 0.005
            while proc.poll() is None:
                if time.time() - t0 > timeout:
                    proc.kill()
                    break
                if on_progress:
                    try:
                        chunk = err_p.read_bytes().decode("utf-8", "replace")
                    except OSError:
                        chunk = ""
                    if "time=" in chunk:
                        m = re.findall(r"time=(\d+):(\d+):(\d+\.\d+)", chunk)
                        if m:
                            h, mi, s = m[-1]
                            on_progress(int(h) * 3600 + int(mi) * 60 + float(s))
                time.sleep(interval)
                interval = min(0.05, interval * 1.6)
            code = proc.wait()
        err_text = err_p.read_bytes().decode("utf-8", "replace")
        return RunResult(ok=code == 0, seconds=time.time() - t0,
                         stderr_tail=err_text[-1200:], cmd=cmd)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def escape_filter_path(p: Path | str) -> str:
    """把路径转成可嵌进 -vf 字符串的形式。

    Windows 上必须：
      1. 反斜杠 -> 正斜杠（否则 '\\L' 之类会被当成转义序列）
      2. 盘符冒号 -> "\\:"（滤镜选项解析里冒号是分隔符）
    返回的字符串还需被单引号包裹使用，例如 file='C\\:/path/x.cube'。
    """
    s = str(p).replace("\\", "/")
    s = s.replace(":", r"\:")
    return s
