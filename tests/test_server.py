# -*- coding: utf-8 -*-
"""服务端接口端到端测试（真实 HTTP）。

存在意义：第 3 轮发现「预览界面空白」的根因是 URL 里出现两个问号
（/file?p=xxx?t=123，令牌被拼进了 p 的值），而接口本身返回 200，
前端只是拿不到图，**没有任何报错**。这类静默失败必须用真实 HTTP 测试守住。

覆盖：
  * URL 形状（只有一个 ?）
  * /api/health /api/state /api/luts /api/recent
  * /api/open（真实 ARW）+ EXIF
  * /api/preview + 返回的两张图必须真的能下载（HTTP 200 + 是 JPEG）
  * /api/thumb（ARW / JPEG / 视频）
  * /api/browse（缩略图地址 + 尺寸 + 时间）
  * /api/recipe（参数修改）
  * /api/quit
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

PORT = 8813
BASE = f"http://127.0.0.1:{PORT}"
# 样片目录：可用 LUTBOX_SAMPLE_DIR 覆盖；没有样片时相关套件自动跳过
sys.path.insert(0, str(HERE))
from sample_media import sample_dir  # noqa: E402

ARW_DIR = sample_dir()
RESULTS: list[dict] = []
SERVER = None
THREAD = None


def check(name, ok, detail="", value=None):
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail, "value": value})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))


def req(path: str, method="GET", body: dict | None = None, timeout=120):
    url = BASE + path
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        raw = resp.read()
        return resp.status, resp.headers.get("Content-Type", ""), raw


def api(path, method="GET", body=None):
    st, ct, raw = req(path, method, body)
    return st, json.loads(raw.decode("utf-8"))


def start_server():
    global SERVER, THREAD
    from core import server as srv
    # 隔离设置文件：测试会清空「最近打开」，绝不能影响用户真实数据
    import tempfile
    tmp_dir = Path(tempfile.mkdtemp(prefix="lutbox-test-"))
    srv.STATE.settings_file = tmp_dir / "settings.json"
    srv.STATE._recent_cache = []
    SERVER = srv.serve(port=PORT, auto_port=False)
    THREAD = threading.Thread(target=SERVER.serve_forever, kwargs={"poll_interval": 0.2},
                              daemon=True)
    THREAD.start()
    for _ in range(40):
        try:
            with urllib.request.urlopen(BASE + "/api/health", timeout=0.5):
                return True
        except Exception:
            time.sleep(0.1)
    return False


def test_url_shape():
    from core import server as srv
    p = Path("C:/x/y/processed.jpg")
    u1 = srv._url_for(p)
    u2 = srv._url_for_v(p, 123)
    check("_url_for 只有一个问号", u1.count("?") == 1, u1)
    check("_url_for_v 仍只有一个问号（令牌用 & 拼接）",
          u2.count("?") == 1 and "&v=123" in u2, u2)


def test_health():
    st, j = api("/api/health")
    check("/api/health 正常", st == 200 and j.get("ok") is True,
          f"ffmpeg={Path(j.get('ffmpeg', '')).name} encoder={j.get('encoder')}")
    check("health 报告 lut3d 可用", j.get("lut3d") is True)


def test_luts():
    st, j = api("/api/luts")
    n = len(j.get("luts") or [])
    check("/api/luts 返回内置风格", st == 200 and n >= 15, f"{n} 个")


def test_open_arw():
    files = sorted(ARW_DIR.glob("*.ARW"))
    if not files:
        check("打开 ARW", False, "测试素材不存在")
        return None
    st, j = api("/api/open", "POST", {"path": str(files[0])})
    s = j.get("selection") or {}
    check("/api/open 打开真实 ARW", st == 200 and j.get("ok"),
          f"{s.get('title')} {s.get('raw_width')}x{s.get('raw_height')}")
    check("ARW 传感器尺寸正确", s.get("raw_width", 0) >= 6000,
          f"{s.get('raw_width')}x{s.get('raw_height')}")
    ex = s.get("exif") or {}
    check("ARW EXIF 相机型号", "ILCE-6400" in str(ex.get("model", "")), str(ex.get("model")))
    check("ARW EXIF 拍摄参数（ISO/快门/光圈）",
          bool(ex.get("iso")) and bool(ex.get("shutter")) and bool(ex.get("aperture")),
          f"ISO {ex.get('iso')} {ex.get('shutter')} {ex.get('aperture')}")
    check("选择结果带缩略图地址", "/api/thumb" in str(s.get("thumb", "")), str(s.get("thumb")))
    check("选择结果带文件大小", int(s.get("file_size") or 0) > 1024 * 1024,
          f"{(s.get('file_size') or 0) / 1048576:.1f}MB")
    return files[0]


def test_preview_downloadable():
    st, j = api("/api/preview", "POST", {})
    check("/api/preview 返回成功", st == 200 and j.get("ok"),
          f"{j.get('width')}x{j.get('height')}")
    for key in ("processed", "original"):
        url = j.get(key)
        if not url:
            check(f"{key} 图 URL 存在", False)
            continue
        try:
            s, ct, raw = req(url, timeout=60)
            ok = s == 200 and len(raw) > 2000 and "image" in ct
            check(f"{key} 图可真实下载（HTTP 200 + JPEG）", ok,
                  f"HTTP {s} {len(raw)//1024}KB {ct}")
        except Exception as e:
            check(f"{key} 图可真实下载（HTTP 200 + JPEG）", False, str(e))


def test_thumb():
    st, j = api("/api/browse?p=" + urllib.parse.quote(str(ARW_DIR)))
    items = [i for i in (j.get("items") or []) if i.get("kind") != "dir"]
    check("/api/browse 返回媒体条目", len(items) > 0, f"{len(items)} 项")
    if not items:
        return
    with_thumb = [i for i in items if i.get("thumb")]
    check("/api/browse 每条都带缩略图地址", len(with_thumb) == len(items),
          f"{len(with_thumb)}/{len(items)}")
    dims = [i for i in items if i.get("width")]
    check("/api/browse 带图片尺寸", len(dims) == len(items),
          f"{len(dims)}/{len(items)}，例：{items[0].get('width')}x{items[0].get('height')}")
    dated = [i for i in items if i.get("mtime")]
    check("/api/browse 带修改时间", len(dated) == len(items), f"{len(dated)}/{len(items)}")

    # 素材可能在任意磁盘/任意目录：不能只允许主目录下的几个媒体文件夹
    st, j = api("/api/browse?p=" + urllib.parse.quote(str(Path.home())))
    check("可浏览用户主目录（不受目录白名单限制）", st == 200 and j.get("ok") is True,
          j.get("error") or f"{len(j.get('items', []))} 项")

    st, j2 = api("/api/browse?p=" + urllib.parse.quote("C:\\"))
    roots = [x.get("name") for x in (j2.get("roots") or [])]
    drives = [n for n in roots if n and len(n) == 2 and n[1] == ":"]
    check("快捷入口包含盘符", len(drives) >= 1, " / ".join(roots))
    check("磁盘根没有「上一级」", j2.get("parent") == "", repr(j2.get("parent")))

    # 非媒体文件不能被本地 HTTP 接口读出去
    tmpdir = HERE / "out"
    tmpdir.mkdir(parents=True, exist_ok=True)
    secret = tmpdir / "secret.txt"
    secret.write_text("nope", encoding="utf-8")
    try:
        urllib.request.urlopen(
            BASE + "/file?p=" + urllib.parse.quote(str(secret)), timeout=10).read()
        check("/file 拒绝非媒体文件", False, "竟然读到了内容")
    except urllib.error.HTTPError as e:
        check("/file 拒绝非媒体文件", e.code == 403, f"HTTP {e.code}")
    except Exception as e:
        check("/file 拒绝非媒体文件", False, str(e)[:80])

    # 抽查三种类型缩略图
    for target in (items[0], *[i for i in items if i.get("is_raw")][:1],
                   *[i for i in items if i.get("kind") == "video"][:1]):
        if not target:
            continue
        try:
            s, ct, raw = req(target["thumb"], timeout=60)
            check(f"缩略图可用: {target['name']}", s == 200 and len(raw) > 500,
                  f"HTTP {s} {len(raw)//1024}KB")
        except Exception as e:
            check(f"缩略图可用: {target['name']}", False, str(e))


def test_recipe():
    st, j = api("/api/recipe", "POST", {"strength": 0.6, "source_profile": "slog3"})
    r = j.get("recipe") or {}
    check("/api/recipe 修改参数", st == 200 and abs(r.get("strength", 0) - 0.6) < 1e-6
          and r.get("source_profile") == "slog3",
          f"strength={r.get('strength')} profile={r.get('source_profile')}")
    st, j = api("/api/recipe", "POST", {"strength": 1.0, "source_profile": "srgb"})


def test_recent():
    st, j = api("/api/recent")
    items = j.get("items") or []
    check("/api/recent 记录最近打开", st == 200 and len(items) >= 1,
          f"{len(items)} 条，最新={items[0].get('title') if items else '无'}")

    # 单条移除
    if items:
        victim = items[0].get("path")
        st, j = api("/api/recent/remove", "POST", {"path": victim})
        left = j.get("items") or []
        check("/api/recent/remove 移除单条", st == 200 and j.get("ok") is True
              and all(x.get("path") != victim for x in left),
              f"剩 {len(left)} 条")

    # 清空
    st, j = api("/api/recent/clear", "POST", {})
    check("/api/recent/clear 清空列表", st == 200 and j.get("ok") is True
          and (j.get("items") or []) == [], str(j))
    st, j = api("/api/recent")
    check("清空后 /api/recent 返回空", (j.get("items") or []) == [], str(j))

    # 清理不应该删除文件
    files = sorted(ARW_DIR.glob("*.ARW"))
    if files:
        check("清空记录不会删除原始文件", files[0].exists(), files[0].name)


def test_settings_memory():
    """导出目录可切换 + 上次打开的素材会记住（参考 Windows 的行为）。"""
    from core import rawdecoder as rd
    from core import server as srv

    # ---- RAW 全品牌：浏览/打开都要认这些扩展名 ----
    need = [".arw", ".dng", ".cr2", ".cr3", ".nef", ".raf", ".orf",
            ".rw2", ".pef", ".srw", ".x3f", ".3fr", ".iiq", ".mrw", ".erf"]
    missing = [e for e in need if e not in rd.RAW_EXT]
    check("支持主流品牌 RAW 扩展名", not missing, f"{len(rd.RAW_EXT)} 种")
    check("浏览列表包含 RAW", ".cr2" in srv.IMAGE_EXT, "")

    # ---- 导出目录 ----
    d = HERE / "out" / "导出目标"
    d.mkdir(parents=True, exist_ok=True)
    st, j = api("/api/export_dir", "POST", {"path": str(d)})
    check("可设置导出目录", st == 200 and j.get("ok") is True, str(j.get("export_dir"))[-24:])
    st, j = api("/api/export_dir", "POST", {"path": ""})
    check("空路径被拒绝（不能落到当前目录）", j.get("ok") is False, str(j.get("error")))
    st, j = api("/api/export_dir", "POST", {"path": str(HERE / "绝对不存在")})
    check("不存在的目录被拒绝", j.get("ok") is False, str(j.get("error"))[:24])

    # ---- 上次素材 ----
    st, j = api("/api/state")
    last = j.get("last_media") or ""
    check("/api/state 带 last_media 字段", "last_media" in (j or {}), last[-24:] or "（空）")
    st, b = api("/api/browse?p=")
    if last:
        check("浏览默认打开上次素材所在目录",
              Path(b.get("path")) == Path(last).parent, str(b.get("path")))


def test_preview_not_stale():
    """换素材后「原图」不能还停在上一个素材上。

    曾经用「original.jpg 是否比底图旧」来决定要不要重写；一旦新素材的底图
    是早先生成的缓存（mtime 更早），就永远不覆盖 —— 对比视图左半边残留上一个素材。
    """
    import hashlib

    from core import ffmpeg as ff

    d = HERE / "out"
    d.mkdir(parents=True, exist_ok=True)
    a = d / "stale_a.jpg"
    b = d / "stale_b.jpg"
    ff.run_ffmpeg(["-y", "-f", "lavfi", "-i", "color=c=0xCC3322:s=360x240",
                   "-frames:v", "1", str(a)])
    ff.run_ffmpeg(["-y", "-f", "lavfi", "-i", "color=c=0x2233CC:s=360x240",
                   "-frames:v", "1", str(b)])

    def digest(url: str) -> str:
        st, ct, raw = req(url, timeout=60)
        return hashlib.md5(raw).hexdigest()

    def original_of(path) -> str:
        api("/api/open", "POST", {"path": str(path)})
        st, j = api("/api/preview", "POST", {"photo_mode": True})
        return digest(j["original"])

    h1 = original_of(a)
    h2 = original_of(b)
    check("换素材后「原图」内容确实变了", h1 != h2, f"{h1[:8]} vs {h2[:8]}")
    # 这一步是旧实现的必错路径：a 的底图是缓存（mtime 更早），旧代码不会覆盖
    h3 = original_of(a)
    check("切回上一个素材，「原图」恢复正确", h3 == h1, f"{h3[:8]} vs {h1[:8]}")


def test_close_media():
    """关闭当前素材：状态清空、前端回到初始界面。"""
    st, j = api("/api/close", "POST", {})
    check("/api/close 返回成功且清空选择", st == 200 and j.get("ok") and j.get("selection") is None,
          str(j))
    st, j = api("/api/state")
    check("/api/state 里 selection 已为空", j.get("selection") is None,
          str(j.get("selection")))
    # 关闭后再预览应该被拒绝（没有素材）
    st, j = api("/api/preview", "POST", {})
    check("关闭后预览返回明确错误", j.get("ok") is False and "选择" in str(j.get("error", "")),
          str(j.get("error")))
    # 关闭后还能重新打开
    files = sorted(ARW_DIR.glob("*.ARW"))
    if files:
        st, j = api("/api/open", "POST", {"path": str(files[0])})
        check("关闭后可重新打开素材", st == 200 and j.get("ok"),
              (j.get("selection") or {}).get("title"))


def test_static():
    for path, kw in (("/", b"LUTBox"), ("/static/app.js", b"refreshPreview"),
                     ("/static/style.css", b"--accent")):
        try:
            s, ct, raw = req(path)
            check(f"静态资源 {path}", s == 200 and kw in raw, f"HTTP {s} {len(raw)}B")
        except Exception as e:
            check(f"静态资源 {path}", False, str(e))


def test_quit():
    try:
        st, j = api("/api/quit", "POST")
        check("/api/quit 接受退出请求", st == 200 and j.get("ok"), str(j))
    except Exception as e:
        check("/api/quit 接受退出请求", False, str(e))
    time.sleep(2.0)
    try:
        urllib.request.urlopen(BASE + "/api/health", timeout=1)
        check("退出后服务已停止", False, "仍在响应")
    except Exception:
        check("退出后服务已停止", True)


def main():
    print("=" * 64)
    print("LUTBox 服务端接口测试")
    print("=" * 64)
    if not start_server():
        print("无法启动测试服务")
        return 1
    try:
        test_url_shape()
        test_health()
        test_luts()
        test_open_arw()
        test_preview_downloadable()
        test_thumb()
        test_recipe()
        test_recent()
        test_settings_memory()
        test_preview_not_stale()
        test_close_media()
        test_static()
        test_quit()
    finally:
        try:
            if SERVER is not None:
                SERVER.shutdown()
        except Exception:
            pass

    failed = [r for r in RESULTS if not r["ok"]]
    print("=" * 64)
    print(f"共 {len(RESULTS)} 项，通过 {len(RESULTS)-len(failed)}，失败 {len(failed)}")
    for r in failed:
        print(f"  FAIL: {r['name']} ({r['detail']})")
    (HERE / "out" / "server").mkdir(parents=True, exist_ok=True)
    (HERE / "out" / "server" / "report.json").write_text(
        json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    import urllib.parse  # noqa: F401
    sys.exit(main())
