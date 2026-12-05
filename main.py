# -*- coding: utf-8 -*-
"""LUTBox 启动器（命令行入口）。

用法
----
    python main.py                   启动界面（自动开浏览器）
    python main.py serve --port 8787 指定端口
    python main.py selftest          运行全部自检（模拟验证）
    python main.py doctor            环境体检
    python main.py probe <文件>      查看素材信息（ARW/视频）
    python main.py grade <输入> [-o 输出] [--lut x.cube] [--profile slog3] [--strength 0.8]
                                     命令行批量调色（不开界面）
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path

CORE = Path(__file__).resolve().parent / "src"
sys.path.insert(0, str(CORE))

APP_TITLE = "LUTBox · 跨相机 LUT / 滤镜工作台"


def _banner():
    print()
    print("  ╔══════════════════════════════════════════════════════╗")
    print("  ║   LUTBox  ·  跨相机 LUT / 滤镜工作台                 ║")
    print("  ╚══════════════════════════════════════════════════════╝")
    print()


def _pause_if_interactive():
    """没有终端（被双击/后台启动）时不要等回车，避免 EOFError。"""
    try:
        if sys.stdin and sys.stdin.isatty():
            input("\n  按回车键退出…")
    except Exception:
        pass


def cmd_serve(args):
    from core import ffmpeg as ffmod
    from core import server as srv

    _banner()
    info = ffmod.find_ffmpeg()
    if info is None:
        print("  [错误] 没有找到可用的 ffmpeg（需要带 lut3d 滤镜的版本）。")
        print("         请把 ffmpeg.exe 放到本程序的 bin\\ 目录，")
        print("         或设置环境变量 LUTBOX_FFMPEG 指向 ffmpeg.exe。")
        _pause_if_interactive()
        return 1
    print(f"  ffmpeg : {info.path}")
    print(f"           版本 {info.version} · lut3d={info.has_lut3d} · "
          f"编码器 {info.video_encoder()[0]}")
    print(f"  LUT 库 : {srv.STATE.library.root}")
    print(f"  导出到 : {srv.STATE.export_dir}")
    print()

    httpd = srv.serve(port=args.port)
    port = httpd.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    print(f"  界面地址: {url}")
    print("  （浏览器已自动打开；关闭此窗口即退出程序）")
    print()
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    def shutdown(signum=None, frame=None):
        print("\n  正在退出…")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    try:
        import signal
        signal.signal(signal.SIGINT, shutdown)
        signal.signal(signal.SIGTERM, shutdown)
    except Exception:
        pass
    try:
        httpd.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            httpd.server_close()
        except Exception:
            pass
        print("  已退出。")
    return 0


def cmd_selftest(args):
    """跑全部自检脚本，汇总成一份可读报告。"""
    print("=" * 66)
    print("  LUTBox 自检（模拟验证）")
    print("=" * 66)
    tests = [
        ("色彩引擎数学", "tests/test_colorscience.py"),
        ("ffmpeg 管线", "tests/test_ffmpeg.py"),
        ("端到端处理", "tests/test_pipeline.py"),
        ("精细调整参数", "tests/test_adjust.py"),
        ("导出格式", "tests/test_formats.py"),
        ("LUT 库", "tests/test_library.py"),
        ("ARW 解析", "tests/test_real_media.py"),
        ("全 RAW 解码", "tests/test_raw_full.py"),
        ("RAW 亮度对齐", "tests/test_raw_brightness.py"),
        ("服务端接口", "tests/test_server.py"),
    ]
    root = Path(__file__).resolve().parent
    summary = []
    for name, rel in tests:
        path = root / rel
        print(f"\n>>> {name}  ({rel})")
        print("-" * 66)
        if not path.exists():
            print(f"    跳过：文件不存在 {path}")
            summary.append((name, None))
            continue
        t0 = time.time()
        code = run_script(path)
        dt = time.time() - t0
        summary.append((name, code == 0))
        print(f"--- {name}: {'通过' if code == 0 else '失败'} ({dt:.1f}s)")

    print("\n" + "=" * 66)
    print("  自检汇总")
    print("=" * 66)
    ok = 0
    for name, res in summary:
        mark = "✓ 通过" if res else ("— 跳过" if res is None else "✗ 失败")
        print(f"  {mark:8s}  {name}")
        if res:
            ok += 1
    total = sum(1 for _, r in summary if r is not None)
    print(f"\n  合计：{ok}/{total} 个测试套件通过")
    print("=" * 66)
    return 0 if ok == total else 1


def run_script(path: Path) -> int:
    """用子进程跑测试脚本（隔离环境变量与异常）。"""
    import subprocess
    env = dict(os.environ)
    env["PYTHONPATH"] = str(CORE) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run([sys.executable, str(path)], env=env,
                          cwd=str(path.parent.parent))
    return proc.returncode


def cmd_doctor(args):
    from core import ffmpeg as ffmod
    from core import pipeline as pl
    from core import rawdecoder as rd

    print("=" * 60)
    print("  环境体检")
    print("=" * 60)
    print(f"  Python   : {sys.version.split()[0]}  ({sys.executable})")
    print(f"  平台     : {sys.platform}")
    info = ffmod.find_ffmpeg()
    if info:
        print(f"  ffmpeg   : {info.path}")
        print(f"             版本 {info.version}")
        print(f"             lut3d={info.has_lut3d}  libx264={info.has_libx264}  "
              f"h264_amf={info.has_amf}")
        print(f"             视频编码器：{info.video_encoder()[0]}")
    else:
        print("  ffmpeg   : 未找到！（无法处理任何素材）")
    print(f"  rawpy    : {'可用' if rd.rawpy_available() else '不可用（将使用 ARW 内嵌预览）'}")
    print(f"  工作目录 : {Path.cwd()}")
    try:
        from core import library as libm
        libm.ensure_dirs()
        print(f"  LUT 库   : {libm.DATA_DIR}")
        print(f"  内置风格 : {len(libm.BUILTIN_STYLES)} 个")
    except Exception as e:
        print(f"  LUT 库   : 初始化失败 {e}")
    try:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        print(f"  网络     : 本机端口可用（示例 {port}）")
    except Exception as e:
        print(f"  网络     : 异常 {e}")
    print("=" * 60)
    return 0 if info else 1


def cmd_probe(args):
    from core import pipeline as pl
    from core import rawdecoder as rd
    p = Path(args.file)
    if not p.exists():
        print(f"文件不存在: {p}")
        return 1
    if p.suffix.lower() in (".arw", ".dng", ".tif", ".tiff"):
        print(rd.describe(p))
    elif pl.is_video(p):
        info = pl.probe_video(p)
        print(f"文件: {p.name}")
        print(f"  视频: {info.width}x{info.height} @ {info.fps}fps  "
              f"{info.duration:.2f}s  编码 {info.vcodec}")
        print(f"  音频: {'有' if info.has_audio else '无'}")
    else:
        w, h = pl.image_size(p)
        print(f"文件: {p.name}")
        print(f"  图片: {w}x{h}")
    return 0


def cmd_grade(args):
    from core import colorscience as cs
    from core import pipeline as pl
    from core import rawdecoder as rd

    src = Path(args.input)
    if not src.exists():
        print(f"文件不存在: {src}")
        return 1
    out = Path(args.output) if args.output else src.with_name(
        src.stem + "_LUTBox" + (".mp4" if pl.is_video(src) else ".jpg"))
    recipe = pl.Recipe(source_profile=args.profile,
                       lut_path=Path(args.lut) if args.lut else None,
                       strength=args.strength, exposure=args.exposure)
    if src.suffix.lower() in (".arw", ".dng"):
        print("从 RAW 提取内嵌预览…")
        prev = rd.extract_preview(src, src.with_name(src.stem + "_preview.jpg"))
        if prev is None:
            print("无法提取预览")
            return 1
        src = prev
    if pl.is_video(src):
        r = pl.render_video(src, out, recipe, pl.VideoExport(out=out))
    else:
        r = pl.render_photo(src, out, recipe)
    print(("成功: " if r.ok else "失败: ") + str(out if r.ok else r.stderr_tail[-500:]))
    print(f"用时 {r.seconds:.2f}s")
    return 0 if r.ok else 1


def _fix_console_encoding() -> None:
    """把标准输出/错误切到 UTF-8。

    Windows 控制台默认不是 UTF-8（英文系统是 cp1252，中文系统是 cp936），
    这时 print 中文会抛 UnicodeEncodeError 直接崩掉——CI 上就是这样挂的。
    切换后即使终端不支持中文，也只是显示乱码，不会中断程序。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            reconfigure = getattr(stream, "reconfigure", None)
            if reconfigure is not None:
                reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main():
    _fix_console_encoding()
    ap = argparse.ArgumentParser(description="LUTBox — 跨相机 LUT / 滤镜工作台")
    sub = ap.add_subparsers(dest="cmd")

    p_serve = sub.add_parser("serve", help="启动界面")
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.add_argument("--no-browser", action="store_true")
    p_serve.set_defaults(func=cmd_serve)

    p_st = sub.add_parser("selftest", help="运行全部自检")
    p_st.set_defaults(func=cmd_selftest)

    p_doc = sub.add_parser("doctor", help="环境体检")
    p_doc.set_defaults(func=cmd_doctor)

    p_pr = sub.add_parser("probe", help="查看素材信息")
    p_pr.add_argument("file")
    p_pr.set_defaults(func=cmd_probe)

    p_gr = sub.add_parser("grade", help="命令行调色")
    p_gr.add_argument("input")
    p_gr.add_argument("-o", "--output", default=None)
    p_gr.add_argument("--lut", default=None)
    p_gr.add_argument("--profile", default="srgb",
                      choices=["srgb", "slog2", "slog3", "hlg", "hlg709"])
    p_gr.add_argument("--strength", type=float, default=1.0)
    p_gr.add_argument("--exposure", type=float, default=1.0)
    p_gr.set_defaults(func=cmd_grade)

    args = ap.parse_args()
    if not args.cmd:
        # 双击启动：默认开界面
        args = ap.parse_args(["serve"])
    try:
        return args.func(args)
    except Exception as e:
        print("\n  出错了：", e)
        traceback.print_exc()
        _pause_if_interactive()
        return 1


if __name__ == "__main__":
    sys.exit(main())
