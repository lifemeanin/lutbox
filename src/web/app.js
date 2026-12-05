/* LUTBox 前端控制器 —— 纯原生 JS，无构建步骤 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const state = {
    recipes: {},
    luts: [],
    groups: [],
    activeGroup: "",
    selection: null,
    recipe: {},
    viewMode: "split",
    pending: 0,
    lastCache: "",
    videoProxy: "",
    videoProxyOriginal: "",
    motionNoOriginal: false,
    exporting: false,
  };

  // ---------------------------------------------------------------- 工具
  async function api(path, opts = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...opts,
    });
    let data;
    try {
      data = await res.json();
    } catch (e) {
      throw new Error(`服务返回异常 (${res.status})`);
    }
    if (!res.ok || data.ok === false) {
      throw new Error(data.error || `请求失败 (${res.status})`);
    }
    return data;
  }

  let toastTimer = null;
  function toast(msg, kind = "") {
    const el = $("toast");
    el.textContent = msg;
    el.className = `toast ${kind}`;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 2800);
  }

  function fmtSize(n) {
    if (!n) return "";
    if (n > 1048576) return (n / 1048576).toFixed(1) + "MB";
    return Math.round(n / 1024) + "KB";
  }

  function debounce(fn, ms) {
    let t = null;
    return (...args) => {
      clearTimeout(t);
      t = setTimeout(() => fn(...args), ms);
    };
  }

  // ---------------------------------------------------------------- 初始化
  async function init() {
    initTheme();
    bindEvents();
    bindPressFX();
    try {
      const st = await api("/api/state");
      state.recipe = st.recipe;
      state.selection = st.selection;
      $("exportDir").value = st.export_dir || "";
      state.exportDir = st.export_dir || "";
      renderProfiles(st.profiles);
      if (st.ffmpeg && st.ffmpeg.found) {
        const sys = $("sysStatus");
        sys.textContent = `ffmpeg 就绪 · 编码器 ${st.ffmpeg.encoder}`;
        sys.className = "pill ok";
      } else {
        const sys = $("sysStatus");
        sys.textContent = "未找到 ffmpeg，无法渲染";
        sys.className = "pill bad";
      }
      await loadLuts();
      await loadRecent();
      buildAdjustUI();
      if (state.selection) {
        applySelection(state.selection);
        // 刷新页面后必须重新拉一次预览图，否则中间区域会是空的
        refreshPreview();
      } else if (st.last_media) {
        // 接着上次打开的素材（参考 Windows「重新打开上次的文档」）
        setTimeout(() => openFile(st.last_media, true), 240);
      }
      syncRecipeUI();
    } catch (e) {
      toast("初始化失败：" + e.message, "bad");
      $("sysStatus").textContent = "服务不可用";
      $("sysStatus").className = "pill bad";
    }
  }

  // ---------------------------------------------------------------- 源档案
  function renderProfiles(profiles) {
    state.profiles = profiles || [];
    const box = $("profileList");
    box.innerHTML = "";
    profiles.forEach((p) => {
      const div = document.createElement("div");
      div.className = "profile-item";
      div.dataset.key = p.key;
      const tag = p.key === "raw" ? "RAW" : (p.group === "log" ? "LOG" : "标准");
      // 用 class 而不是内联颜色，否则换主题时这个角标不会跟着变
      const tagCls = p.group === "log" ? "" : ` class="g std"`;
      div.innerHTML = `<span class="dot"></span><span class="n">${p.name}</span>
        <span${tagCls}>${tag}</span>`;
      div.title = p.note || "";
      div.onclick = () => setRecipe({ source_profile: p.key });
      box.appendChild(div);
    });
    syncProfileActive();
    renderPipeline();
  }

  // 色彩链读数：把「当前真实生效的处理链」用等宽字显示出来。
  // 这是本界面唯一的签名元素：一眼回答「我现在看的到底是什么」。
  function renderPipeline() {
    const t = $("pipelineText");
    if (!t) return;
    const sel = state.selection;
    if (!sel) {
      t.textContent = "等待素材";
      return;
    }
    const r = state.recipe || {};
    const parts = [];
    const prof = (state.profiles || []).find((p) => p.key === r.source_profile);
    // 读数里用短名（去掉括号注释），保证一行放得下
    const profName = prof ? String(prof.name).replace(/[（(].*?[)）]/g, "").trim()
                          : (r.source_profile || "标准");
    parts.push(profName);
    const lut = (state.luts || []).find((l) => l.id === r.lut_id);
    parts.push(lut ? lut.name : "原片");
    if (lut) parts.push(Math.round((r.strength ?? 1) * 100) + "%");
    const ev = Math.log2(Math.max(1e-6, r.exposure ?? 1));
    if (Math.abs(ev) > 0.05) parts.push((ev > 0 ? "+" : "") + ev.toFixed(1) + "EV");
    const adjN = Object.values(r.adjust || {})
      .filter((v) => Math.abs(Number(v) || 0) >= 0.5).length;
    if (adjN) parts.push("调整×" + adjN);
    parts.push((r.gamma || "bt709") === "bt709" ? "BT.709" : "γ2.2");
    parts.push(sel.kind === "video"
      ? "视频 " + String(r.video_format || "mp4").toUpperCase()
      : String(r.photo_format || "jpg").toUpperCase());
    t.textContent = parts.join("  ·  ");
  }

  function syncProfileActive() {
    const key = state.recipe.source_profile;
    document.querySelectorAll(".profile-item").forEach((el) => {
      el.classList.toggle("active", el.dataset.key === key);
    });
    const map = {
      srgb: "相机直出 / JPEG：无需 log 还原",
      raw: "RAW 素材：LibRaw 已解码成 sRGB，无需 log 还原",
      slog2: "S-Log2 素材：会先还原成标准显示色再套 LUT",
      slog3: "S-Log3 素材：会先还原成标准显示色再套 LUT",
      hlg: "HLG 素材：BT.2020 色域还原到 Rec.709",
      hlg709: "HLG + 709 色域素材",
    };
    $("profileNote").textContent = map[key] || "";
  }

  // ---------------------------------------------------------------- LUT 库
  async function loadLuts() {
    const data = await api("/api/luts");
    state.luts = data.luts || [];
    state.groups = data.groups || [];
    $("lutCount").textContent = state.luts.length + " 个";
    renderGroups();
    renderLutList();
  }

  function renderGroups() {
    const box = $("lutGroups");
    box.innerHTML = "";
    const mk = (label, val) => {
      const b = document.createElement("button");
      b.textContent = label;
      b.className = state.activeGroup === val ? "active" : "";
      b.onclick = () => {
        state.activeGroup = val;
        renderGroups();
        renderLutList();
      };
      box.appendChild(b);
    };
    mk("全部", "");
    state.groups.forEach((g) => mk(g, g));
  }

  function renderLutList() {
    const q = ($("lutSearch").value || "").trim().toLowerCase();
    const box = $("lutList");
    box.innerHTML = "";
    const list = state.luts.filter((l) => {
      if (state.activeGroup && l.group !== state.activeGroup) return false;
      if (!q) return true;
      return (l.name + " " + l.group + " " + (l.desc || "")).toLowerCase().includes(q);
    });
    if (!list.length) {
      box.innerHTML = `<div style="color:#6d7a8c;font-size:12px;padding:12px;text-align:center">没有匹配的 LUT</div>`;
      return;
    }
    list.forEach((l) => {
      const selKind = state.selection ? state.selection.kind : null;
      // 运动相机风格只用于视频；照片场景下标记为不可用
      const incompatible = l.media && l.media !== "both" && l.media !== selKind;
      const item = document.createElement("div");
      item.className = "lut-item" + (state.recipe.lut_id === l.id ? " active" : "") +
                       (incompatible ? " dim" : "");
      item.dataset.id = l.id;
      item.title = incompatible
        ? `「${l.name}」仅用于${l.media === "video" ? "视频" : "照片"}素材`
        : (l.desc || l.name);
      const tag = l.media === "video"
        ? '<span class="lut-tag v">仅视频</span>'
        : l.media === "photo" ? '<span class="lut-tag p">仅照片</span>' : "";
      item.innerHTML = `
        <img class="lut-thumb" src="" alt="" loading="lazy">
        <div class="lut-meta">
          <div class="n">${escapeHtml(l.name)}${tag}</div>
          <div class="d">${escapeHtml(l.desc || l.group)}</div>
        </div>
        ${l.builtin ? "" : '<button class="del" title="删除">✕</button>'}`;
      item.onclick = (ev) => {
        if (ev.target.classList.contains("del")) {
          ev.stopPropagation();
          deleteLut(l);
          return;
        }
        if (incompatible) {
          toast(`「${l.name}」只能用在${l.media === "video" ? "视频" : "照片"}素材上`, "bad");
          return;
        }
        setRecipe({ lut_id: l.id });
      };
      box.appendChild(item);
      loadThumb(l.id, item.querySelector(".lut-thumb"));
    });
  }

  const thumbCache = new Set();
  async function loadThumb(id, imgEl) {
    if (!imgEl) return;
    try {
      const r = await api(`/api/lut/preview?id=${encodeURIComponent(id)}`);
      if (r.ok && r.url) {
        // 服务端返回的 URL 已带 &v=<文件修改时间>，色卡更新后会自动失效
        imgEl.src = r.url;
      } else {
        imgEl.style.background = "#222";
      }
    } catch (e) {
      imgEl.style.background = "#222";
    }
  }

  async function deleteLut(l) {
    if (!confirm(`删除 LUT「${l.name}」？（会从库里移除文件）`)) return;
    try {
      await api("/api/lut/delete", { method: "POST", body: JSON.stringify({ id: l.id, delete_file: true }) });
      toast("已删除", "ok");
      if (state.recipe.lut_id === l.id) await setRecipe({ lut_id: "" });
      await loadLuts();
    } catch (e) {
      toast("删除失败：" + e.message, "bad");
    }
  }

  // ---------------------------------------------------------------- 素材
  async function openFile(path, restoring = false) {
    if (!path) return;
    try {
      const data = await api("/api/open", {
        method: "POST",
        body: JSON.stringify({ path }),
      });
      state.selection = data.selection;
      applySelection(data.selection);
      await refreshPreview();
      loadRecent();
      toast(restoring ? "接着上次打开的素材：" + state.selection.title
                      : "已载入：" + state.selection.title, "ok");
    } catch (e) {
      toast((restoring ? "上次的素材打不开了：" : "打开失败：") + e.message, "bad");
    }
  }

  function applySelection(sel) {
    // 换素材时先退出上一段素材的动效对比，避免残留旧画面
    if (state.videoProxy) exitMotion();
    $("placeholder").classList.add("hidden");
    $("viewer").classList.remove("hidden");
    $("btnExport").disabled = false;
    $("btnExport2").disabled = false;
    renderMediaInfo(sel);
    // 已选中素材时收起大块拖放区，把高度让给下面的 LUT 库
    $("dropzone").classList.add("compact");
    const isVideo = sel.kind === "video";
    $("btnVideoMode").classList.toggle("hidden", !isVideo);
    $("btnReveal").classList.toggle("hidden", !isVideo);
    $("btnCloseMedia").classList.remove("hidden");
    // 素材类型变了，LUT 的可用状态可能变（运动相机风格仅视频）
    renderLutList();
    // 按素材类型切换「照片 / 视频」专属设置
    document.body.classList.toggle("media-photo", sel.kind === "photo");
    document.body.classList.toggle("media-video", sel.kind === "video");
    refreshFormatUI();
    renderPipeline();
  }

  // ---------------------------------------------------------------- 界面主题
  // 三套风格只换颜色令牌，不动任何结构；选择结果存在本机浏览器里
  const THEMES = {
    pixel: "/static/theme-pixel.css",       // 像素（默认）
    light: "/static/theme-light.css",       // 纸面（浅色 · 纸质纹理）
    film: "/static/theme-film.css",         // 胶片（暖褐 · 颗粒 · 快门）
    glass: "/static/theme-glass.css",       // 玻璃（拟态玻璃 · 液态流动）
  };
  // 旧版存过的主题名，自动迁移
  const THEME_ALIAS = { dark: "pixel", graphite: "glass" };

  function applyTheme(name) {
    name = THEME_ALIAS[name] || name;
    if (!(name in THEMES)) name = "pixel";
    document.documentElement.dataset.theme = name;
    const href = THEMES[name];
    let link = document.getElementById("themeLink");
    if (!href) {
      if (link) link.remove();
    } else {
      if (!link) {
        link = document.createElement("link");
        link.id = "themeLink";
        link.rel = "stylesheet";
        document.head.appendChild(link);
      }
      link.href = href;
    }
    try { localStorage.setItem("lutboxTheme", name); } catch (e) {}
    document.querySelectorAll("#themePop button").forEach((b) =>
      b.classList.toggle("active", b.dataset.theme === name));
    const btn = $("btnTheme");
    if (btn) {
      btn.setAttribute("aria-expanded", "false");
      btn.textContent = "主题 ▾";
    }
    closeThemeMenu();
    // 换主题会改画布底色，分割线位置按新尺寸重算一次
    if (typeof applyViewClip === "function") applyViewClip();
  }

  function openThemeMenu() {
    const pop = $("themePop");
    if (!pop) return;
    pop.classList.remove("hidden");
    $("btnTheme").setAttribute("aria-expanded", "true");
  }

  function closeThemeMenu() {
    const pop = $("themePop");
    if (pop && !pop.classList.contains("hidden")) pop.classList.add("hidden");
    const btn = $("btnTheme");
    if (btn) btn.setAttribute("aria-expanded", "false");
  }

  function toggleThemeMenu() {
    const pop = $("themePop");
    if (!pop) return;
    if (pop.classList.contains("hidden")) openThemeMenu();
    else closeThemeMenu();
  }

  function initTheme() {
    let want = "";
    try { want = new URLSearchParams(location.search).get("theme") || ""; } catch (e) {}
    if (!want) {
      try { want = localStorage.getItem("lutboxTheme") || "pixel"; } catch (e) { want = "pixel"; }
    }
    want = THEME_ALIAS[want] || want;
    applyTheme(want in THEMES ? want : "pixel");
  }

  // ---------------------------------------------------------------- 点击手感
  // 三套主题各自的按压动效。都能关：系统开了"减少动态效果"就全部跳过。
  const REDUCED = () => {
    try { return window.matchMedia("(prefers-reduced-motion: reduce)").matches; }
    catch (e) { return false; }
  };

  /** 像素风：把按钮切成 8×3 个小方块，错峰消散 */
  function pixelDissolve(el) {
    if (REDUCED()) return;
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) return;
    const cols = 8, rows = 3;
    const frag = document.createElement("div");
    frag.className = "px-frag";
    // 碎片沿用按钮自身底色，视觉上像"这个按钮碎掉了"
    let bg = "";
    try { bg = getComputedStyle(el).backgroundColor; } catch (e) {}
    if (!bg || bg === "rgba(0, 0, 0, 0)" || bg === "transparent") bg = "";
    frag.style.cssText =
      `left:${r.left}px;top:${r.top}px;width:${r.width}px;height:${r.height}px;` +
      (bg ? `--frag-bg:${bg};` : "");
    const w = r.width / cols, h = r.height / rows;
    const cells = [];
    for (let y = 0; y < rows; y++) for (let x = 0; x < cols; x++) cells.push([x, y]);
    for (let i = cells.length - 1; i > 0; i--) {   // 打乱 = 消散而不是"擦除"
      const j = (Math.random() * (i + 1)) | 0;
      const tmp = cells[i]; cells[i] = cells[j]; cells[j] = tmp;
    }
    cells.forEach((c, i) => {
      const d = document.createElement("i");
      d.style.cssText =
        `left:${c[0] * w}px;top:${c[1] * h}px;` +
        `width:${w + 1}px;height:${h + 1}px;` +
        `animation-delay:${(i % 12) * 16}ms`;
      frag.appendChild(d);
    });
    document.body.appendChild(frag);
    setTimeout(() => frag.remove(), 640);
  }

  /** 玻璃风：从点击点扩散一圈液态涟漪 */
  function liquidPress(el, ev) {
    if (REDUCED()) return;
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) return;
    const size = Math.max(r.width, r.height) * 1.7;
    const cx = (ev && ev.clientX ? ev.clientX : r.left + r.width / 2) - r.left;
    const cy = (ev && ev.clientY ? ev.clientY : r.top + r.height / 2) - r.top;
    const d = document.createElement("span");
    d.className = "liquid-ripple";
    d.style.cssText = `width:${size}px;height:${size}px;` +
      `left:${cx - size / 2}px;top:${cy - size / 2}px`;
    el.appendChild(d);
    setTimeout(() => d.remove(), 720);
  }

  function bindPressFX() {
    document.addEventListener("pointerdown", (e) => {
      const t = e.target.closest(".btn, .mini, .primary-mini, .seg button");
      if (!t || t.disabled) return;
      const name = document.documentElement.dataset.theme || "pixel";
      if (name === "pixel") pixelDissolve(t);
      else if (name === "glass") liquidPress(t, e);
      // 纸面：纸张下压由 CSS :active 完成，不需要 JS
    }, { passive: true });
  }

  // ---------------------------------------------------------------- 导出格式
  const PHOTO_FORMATS = {
    jpg: { ext: "jpg", label: "JPG", lossy: true,
           tip: "全分辨率 JPG，体积小、最通用（微信/网页/冲印）" },
    png: { ext: "png", label: "PNG", lossy: false,
           tip: "全分辨率 PNG，无损；文件较大，适合再编辑" },
    tiff: { ext: "tiff", label: "TIFF", lossy: false,
            tip: "全分辨率 TIFF，无损归档/印刷；文件很大" },
    webp: { ext: "webp", label: "WebP", lossy: true,
            tip: "全分辨率 WebP，压缩率最高；部分老软件不认" },
  };
  const VIDEO_FORMATS = {
    mp4: { ext: "mp4", label: "MP4", tip: "H.264 MP4，B站/抖音/手机都能播" },
    mov: { ext: "mov", label: "MOV", tip: "H.264 MOV，Mac / Final Cut 友好" },
    prores: { ext: "mov", label: "ProRes", tip: "ProRes 422 HQ，剪辑用中间格式；体积很大" },
    webm: { ext: "webm", label: "WebM", tip: "VP9 WebM，免版权；编码较慢" },
  };

  function refreshFormatUI() {
    const sel = state.selection;
    const isVideo = sel && sel.kind === "video";
    const isPhoto = sel && sel.kind === "photo";
    const pf = PHOTO_FORMATS[state.recipe.photo_format] || PHOTO_FORMATS.jpg;
    const vf = VIDEO_FORMATS[state.recipe.video_format] || VIDEO_FORMATS.mp4;

    // 质量档只对「有损」格式有意义（PNG/TIFF 无损、ProRes 固定质量）
    const lossy = isVideo ? vf.label !== "ProRes" : pf.lossy;
    if ($("qualityRow")) $("qualityRow").style.display = lossy ? "" : "none";
    if ($("qualityLabel")) $("qualityLabel").textContent = isVideo ? "视频质量" : "图片质量";

    // 导出按钮直接显示将要导出的格式，避免误按
    const btn = $("btnExport");
    const btn2 = $("btnExport2");
    const label = isVideo ? `导出 ${vf.label}`
                 : isPhoto ? `导出 ${pf.label}` : "导出成片";
    if (btn && !state.exporting) btn.textContent = label;
    if (btn2) btn2.textContent = label;

    const hint = $("exportHint");
    if (hint) {
      if (isVideo) {
        hint.innerHTML = `${escapeHtml(vf.tip)}<br/>预览与导出走同一条色彩链，所见即所得。`;
      } else if (isPhoto) {
        hint.innerHTML = `${escapeHtml(pf.tip)}<br/>预览与导出走同一条色彩链，所见即所得。`;
      } else {
        hint.innerHTML = "照片支持 JPG / PNG / TIFF / WebP；视频支持 MP4 / MOV / ProRes / WebM。<br/>预览与导出走同一条色彩链，所见即所得。";
      }
    }
    // 段落选中态
    document.querySelectorAll("#photoFmtSeg button").forEach((b) =>
      b.classList.toggle("active", b.dataset.f === (state.recipe.photo_format || "jpg")));
    document.querySelectorAll("#videoFmtSeg button").forEach((b) =>
      b.classList.toggle("active", b.dataset.f === (state.recipe.video_format || "mp4")));
  }

  /** 关闭当前素材，回到初始状态（不会删除任何文件）。 */
  async function closeMedia() {
    try {
      await api("/api/close", { method: "POST", body: "{}" });
    } catch (e) {
      /* 即使服务端失败，本地也要恢复正常界面 */
    }
    state.selection = null;
    // 停止并清空两段动效视频
    [$("videoPlayer"), $("videoPlayerOriginal")].forEach((v) => {
      if (!v) return;
      try { v.pause(); } catch (e) {}
      v.removeAttribute("src");
      try { v.load(); } catch (e) {}
    });
    state.videoProxy = "";
    state.videoProxyOriginal = "";
    $("motionStack").classList.add("hidden");
    $("imgStack").classList.remove("hidden");
    $("imgBefore").removeAttribute("src");
    $("imgAfter").removeAttribute("src");
    // 恢复初始界面
    $("viewer").classList.add("hidden");
    $("placeholder").classList.remove("hidden");
    $("mediaInfo").classList.add("hidden");
    $("mediaInfo").innerHTML = "";
    $("btnExport").disabled = true;
    $("btnExport2").disabled = true;
    $("dropzone").classList.remove("compact");
    $("btnVideoMode").classList.add("hidden");
    $("btnReveal").classList.add("hidden");
    $("btnCloseMedia").classList.add("hidden");
    $("exportResult").classList.add("hidden");
    $("btnVideoMode").textContent = "视频动效预览";
    setViewMode("split");
    renderLutList();
    document.body.classList.remove("media-photo", "media-video");
    refreshFormatUI();
    renderPipeline();
    toast("已关闭素材", "");
  }

  function renderMediaInfo(sel) {
    const info = $("mediaInfo");
    info.classList.remove("hidden");
    const exif = sel.exif || {};
    const rows = [];

    // 尺寸：RAW 显示传感器尺寸
    if (sel.is_raw && sel.raw_width) {
      rows.push(["传感器", `${sel.raw_width} × ${sel.raw_height}`, true]);
      rows.push(["像素", `${(sel.raw_width * sel.raw_height / 1e6).toFixed(1)} MP`]);
    } else if (sel.width) {
      rows.push(["尺寸", `${sel.width} × ${sel.height}`, true]);
      rows.push(["像素", `${(sel.width * sel.height / 1e6).toFixed(1)} MP`]);
    }
    if (sel.kind === "video") {
      if (sel.duration) rows.push(["时长", fmtDur(sel.duration)]);
      if (sel.has_audio) rows.push(["音频", "有"]);
    }
    if (sel.file_size) rows.push(["文件大小", fmtSize(sel.file_size)]);
    if (exif.model) rows.push(["相机", [exif.make, exif.model].filter(Boolean).join(" ")]);
    const shot = [exif.shutter, exif.aperture,
                  exif.iso ? "ISO " + exif.iso : "", exif.focal].filter(Boolean).join(" · ");
    if (shot) rows.push(["曝光", shot]);
    if (exif.lens) rows.push(["镜头", exif.lens]);
    if (exif.date) rows.push(["拍摄时间", exif.date]);

    const table = rows.map(([k, v, hi]) =>
      `<span class="k">${escapeHtml(k)}</span>
       <span class="v">${hi ? "<em>" + escapeHtml(v) + "</em>" : escapeHtml(v)}</span>`
    ).join("");

    const badge = sel.is_raw ? "RAW" : sel.kind === "video" ? "视频" : "";
    info.innerHTML = `
      <div class="media-head">
        <img src="${sel.thumb || ""}" alt="" onerror="this.style.visibility='hidden'">
        <div class="t">
          <b title="${escapeHtml(sel.title)}">${escapeHtml(sel.title)}</b>
          <span>${badge}${sel.raw_note ? " · " + escapeHtml(sel.raw_note) : ""}</span>
        </div>
      </div>
      <div class="info-table">${table}</div>`;
  }

  function fmtDur(s) {
    const m = Math.floor(s / 60);
    const sec = Math.floor(s % 60);
    return m > 0 ? `${m}分${sec}秒` : `${sec}秒`;
  }

  function fmtDate(ts) {
    const d = new Date(ts * 1000);
    const p = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }

  function fmtDateShort(ts) {
    const d = new Date(ts * 1000);
    const p = (n) => String(n).padStart(2, "0");
    const diff = (Date.now() - ts * 1000) / 86400000;
    if (diff < 1) return `今天 ${p(d.getHours())}:${p(d.getMinutes())}`;
    if (diff < 2) return `昨天 ${p(d.getHours())}:${p(d.getMinutes())}`;
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }

  // ---------------------------------------------------------------- 最近打开
  async function loadRecent() {
    try {
      const r = await api("/api/recent");
      renderRecent(r.items || []);
    } catch (e) {
      /* 最近列表不是关键功能，失败就静默 */
    }
  }

  function renderRecent(items) {
    const box = $("recentList");
    const strip = $("recentStrip");
    if (!box || !strip) return;
    // 没有记录时整条隐藏，不留一个空壳占位置
    if (!items || !items.length) {
      strip.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    strip.classList.remove("hidden");
    box.innerHTML = "";
    items.slice(0, 12).forEach((it) => {
      const row = document.createElement("div");
      row.className = "recent-item";
      row.title = (it.path || "") + (it.sub ? "\n" + it.sub : "");
      row.innerHTML = `<img src="${it.thumb || ""}" alt=""
          onerror="this.style.visibility='hidden'">
        <div class="rn">${escapeHtml(it.title || it.path)}</div>
        <button class="ri-del" title="从最近列表移除（不删除文件）">✕</button>`;
      row.onclick = (ev) => {
        if (ev.target.classList && ev.target.classList.contains("ri-del")) {
          ev.stopPropagation();
          removeRecent(it.path);
          return;
        }
        openFile(it.path);
      };
      box.appendChild(row);
    });
  }

  async function clearRecent() {
    if (!confirm("清空「最近打开」列表？\n\n只清除记录，不会删除你的图片或视频文件。")) return;
    try {
      await api("/api/recent/clear", { method: "POST", body: "{}" });
      renderRecent([]);
      toast("已清空最近记录", "ok");
    } catch (e) {
      toast("清除失败：" + e.message, "bad");
    }
  }

  async function removeRecent(path) {
    try {
      const r = await api("/api/recent/remove", {
        method: "POST",
        body: JSON.stringify({ path }),
      });
      renderRecent(r.items || []);
    } catch (e) {
      toast("移除失败：" + e.message, "bad");
    }
  }

  // ---------------------------------------------------------------- 预览
  let previewSeq = 0;
  async function refreshPreview() {
    if (!state.selection) return;
    const mySeq = ++previewSeq;
    $("busy").classList.remove("hidden");
    try {
      const data = await api("/api/preview", {
        method: "POST",
        body: JSON.stringify({ photo_mode: state.selection.kind === "video" && !state.videoProxy }),
      });
      if (mySeq !== previewSeq) return; // 有更新的请求，丢弃旧结果
      const before = $("imgBefore");
      const after = $("imgAfter");
      await Promise.all([
        loadImg(before, data.original),
        loadImg(after, data.processed),
      ]);
      state.lastCache = data.cache;
      // 图片尺寸变了要重新对齐（对比模式复位分割线，原图/效果模式保持铺满/收起）
      applyViewClip();
    } catch (e) {
      toast("渲染失败：" + e.message, "bad");
    } finally {
      if (mySeq === previewSeq) $("busy").classList.add("hidden");
    }
  }

  function loadImg(img, url) {
    return new Promise((resolve) => {
      img.onload = () => resolve();
      img.onerror = () => resolve();
      img.src = url + (url.includes("?") ? "&" : "?") + "t=" + Date.now();
    });
  }

  const schedulePreview = debounce(() => {
    // 参数变了，之前生成的动效预览就过期了（画面会骗人），直接退回静帧
    if (state.videoProxy) {
      exitMotion();
      toast("参数已变，已回到静帧对比；点「视频动效预览」可重新生成", "");
    }
    refreshPreview();
  }, 260);

  // ---------------------------------------------------------------- 参数
  async function setRecipe(patch, opts = {}) {
    const keys = Object.keys(patch);
    try {
      const data = await api("/api/recipe", {
        method: "POST",
        body: JSON.stringify(patch),
      });
      state.recipe = data.recipe;
      syncRecipeUI();
      if (keys.includes("lut_id")) {
        renderLutList();
        const cur = state.luts.find((l) => l.id === state.recipe.lut_id);
        $("curLutName").textContent = cur ? cur.name : "原片";
      }
      if (!opts.silent) schedulePreview();
    } catch (e) {
      toast("参数设置失败：" + e.message, "bad");
    }
  }

  function syncRecipeUI() {
    const r = state.recipe;
    $("strength").value = Math.round((r.strength ?? 1) * 100);
    $("strengthVal").textContent = Math.round((r.strength ?? 1) * 100) + "%";
    const ev = Math.log2(Math.max(0.25, r.exposure ?? 1));
    $("exposure").value = Math.max(-100, Math.min(100, Math.round(ev * 100)));
    $("exposureVal").textContent = ev.toFixed(1) + " EV";
    document.querySelectorAll("#gammaSeg button").forEach((b) =>
      b.classList.toggle("active", b.dataset.gamma === (r.gamma || "bt709")));
    document.querySelectorAll("#qualitySeg button").forEach((b) =>
      b.classList.toggle("active", b.dataset.q === (r.quality || "高")));
    document.querySelectorAll("#encoderSeg button").forEach((b) =>
      b.classList.toggle("active", b.dataset.speed === (r.speed_first ? "1" : "0")));
    $("keepAudio").checked = r.audio !== false;
    syncProfileActive();
    const cur = state.luts.find((l) => l.id === r.lut_id);
    $("curLutName").textContent = cur ? cur.name : "原片";
    if (typeof refreshFormatUI === "function") refreshFormatUI();
    if (typeof syncAdjustUI === "function") syncAdjustUI();
    if (typeof renderPipeline === "function") renderPipeline();
  }

  // ---------------------------------------------------------------- 精细调整
  // 每个参数：k=键名, label=中文名, min/max=滑杆范围, kind 决定如何取值与显示
  //   adjust 类直接进 /api/recipe 的 adjust 字典
  //   exposure 特殊：对应 Recipe.exposure（线性增益，值 = 2^EV）
  const ADJUST_SPEC = [
    { group: "基本", items: [
      { k: "exposure", label: "曝光", min: -200, max: 200, kind: "ev" },
      { k: "contrast", label: "对比度", min: -100, max: 100, kind: "bipolar" },
      { k: "saturation", label: "饱和度", min: -100, max: 100, kind: "bipolar" },
    ]},
    { group: "明暗", items: [
      { k: "highlights", label: "高光", min: -100, max: 100, kind: "bipolar" },
      { k: "shadows", label: "阴影", min: -100, max: 100, kind: "bipolar" },
      { k: "clarity", label: "清晰度", min: 0, max: 100, kind: "uni" },
    ]},
    { group: "色彩", items: [
      { k: "temperature", label: "色温", min: -100, max: 100, kind: "bipolar" },
      { k: "tint", label: "色调", min: -100, max: 100, kind: "bipolar" },
      { k: "hue", label: "色相", min: -180, max: 180, kind: "deg" },
    ]},
    { group: "质感", items: [
      { k: "denoise", label: "降噪", min: 0, max: 100, kind: "uni" },
      { k: "sharpen", label: "锐化", min: 0, max: 100, kind: "uni" },
      { k: "vignette", label: "暗角", min: 0, max: 100, kind: "uni" },
      { k: "grain", label: "颗粒", min: 0, max: 100, kind: "uni" },
    ]},
  ];

  function buildAdjustUI() {
    const body = $("adjustBody");
    if (!body) return;
    body.innerHTML = "";
    ADJUST_SPEC.forEach((g) => {
      const sec = document.createElement("div");
      sec.className = "adj-group";
      sec.innerHTML = `<h4>${g.group}</h4>`;
      g.items.forEach((it) => {
        const row = document.createElement("div");
        row.className = "adj-row";
        row.dataset.k = it.k;
        row.innerHTML = `
          <span class="lbl">${it.label}</span>
          <input type="range" min="${it.min}" max="${it.max}" value="0"
                 data-min="${it.min}" data-max="${it.max}">
          <output>0</output>`;
        const slider = row.querySelector("input");
        const out = row.querySelector("output");
        slider.addEventListener("input", () => {
          const raw = Number(slider.value);
          paintAdjustValue(it, raw, out, row);
          scheduleAdjust(it, raw);
        });
        // 双击恢复默认
        slider.addEventListener("dblclick", () => {
          slider.value = 0;
          paintAdjustValue(it, 0, out, row);
          applyAdjust(it, 0);
        });
        sec.appendChild(row);
      });
      body.appendChild(sec);
    });
    syncAdjustUI();
  }

  function adjustValueOf(it) {
    if (it.kind === "ev") {
      const e = state.recipe.exposure || 1;
      return Math.max(it.min, Math.min(it.max, Math.round(Math.log2(Math.max(1e-6, e)) * 100)));
    }
    return Number((state.recipe.adjust || {})[it.k] || 0);
  }

  function paintAdjustValue(it, raw, out, row) {
    if (it.kind === "ev") {
      const ev = raw / 100;
      out.textContent = (ev > 0 ? "+" : "") + ev.toFixed(1) + " EV";
    } else if (it.kind === "deg") {
      out.textContent = (raw > 0 ? "+" : "") + raw + "°";
    } else if (it.kind === "bipolar") {
      out.textContent = raw > 0 ? "+" + raw : String(raw);
    } else {
      out.textContent = String(raw);
    }
    row.classList.toggle("changed", raw !== 0);
  }

  function syncAdjustUI() {
    document.querySelectorAll(".adj-row").forEach((row) => {
      const k = row.dataset.k;
      const it = findAdjustSpec(k);
      if (!it) return;
      const v = adjustValueOf(it);
      const slider = row.querySelector("input");
      const out = row.querySelector("output");
      if (document.activeElement !== slider) slider.value = v;
      paintAdjustValue(it, v, out, row);
    });
    const n = Object.values(state.recipe.adjust || {})
      .filter((v) => Math.abs(Number(v) || 0) >= 0.5).length;
    const sum = $("adjustSummary");
    if (sum) {
      sum.textContent = n ? `已调整 ${n} 项` : "全部为默认值";
    }
    const btn = $("btnAdjust");
    if (btn) {
      btn.textContent = n
        ? `精细调整（已调 ${n} 项）`
        : "精细调整（对比度 / 色温 / 锐化 …）";
    }
  }

  function findAdjustSpec(k) {
    for (const g of ADJUST_SPEC) {
      const hit = g.items.find((x) => x.k === k);
      if (hit) return hit;
    }
    return null;
  }

  // 拖动时先更新本地显示，再防抖提交，避免每个像素都跑一次 ffmpeg
  const pendingAdjust = {};
  const flushAdjust = debounce(async () => {
    const patch = { ...pendingAdjust };
    Object.keys(pendingAdjust).forEach((k) => delete pendingAdjust[k]);
    if (!Object.keys(patch).length) return;
    try {
      const data = await api("/api/recipe", {
        method: "POST",
        body: JSON.stringify({ adjust: patch }),
      });
      state.recipe = data.recipe;
      syncAdjustUI();
      schedulePreview();
    } catch (e) {
      toast("调整失败：" + e.message, "bad");
    }
  }, 230);

  function scheduleAdjust(it, raw) {
    if (it.kind === "ev") {
      const gain = Math.pow(2, raw / 100);
      state.recipe.exposure = gain;
      debouncedExposure(gain);
      return;
    }
    state.recipe.adjust = { ...(state.recipe.adjust || {}), [it.k]: raw };
    pendingAdjust[it.k] = raw;
    flushAdjust();
    syncAdjustUI();
  }

  function applyAdjust(it, raw) {
    if (it.kind === "ev") {
      state.recipe.exposure = Math.pow(2, raw / 100);
      debouncedExposure(Math.pow(2, raw / 100));
      syncRecipeUI();
      return;
    }
    state.recipe.adjust = { ...(state.recipe.adjust || {}), [it.k]: raw };
    pendingAdjust[it.k] = raw;
    flushAdjust();
    syncAdjustUI();
  }

  const debouncedExposure = debounce(async (gain) => {
    try {
      const data = await api("/api/recipe", {
        method: "POST",
        body: JSON.stringify({ exposure: gain }),
      });
      state.recipe = data.recipe;
      syncRecipeUI();
      schedulePreview();
    } catch (e) {
      toast("曝光设置失败：" + e.message, "bad");
    }
  }, 230);

  async function resetAdjust() {
    try {
      const data = await api("/api/recipe", {
        method: "POST",
        body: JSON.stringify({ adjust_reset: true, exposure: 1.0 }),
      });
      state.recipe = data.recipe;
      syncRecipeUI();
      syncAdjustUI();
      schedulePreview();
      toast("精细调整已重置", "ok");
    } catch (e) {
      toast("重置失败：" + e.message, "bad");
    }
  }

  function openAdjust() {
    $("adjustDrawer").classList.remove("hidden");
    syncAdjustUI();
  }

  function closeAdjust() {
    $("adjustDrawer").classList.add("hidden");
  }
  // ---------------------------------------------------------------- 对比滑线
  // 结构：底层 imgAfter（效果图） + 覆盖层 afterClip（里面是 imgBefore 原图）
  // 用「覆盖层宽度」表达三种模式，而不是去隐藏覆盖层：
  //   对比 -> 宽度 = 分割比例，显示分割线
  //   原图 -> 宽度 = 100%（原图完全盖住效果图）
  //   效果 -> 宽度 = 0%（露出底层效果图）
  function setSplit(ratio, allowExtremes = false) {
    const lo = allowExtremes ? 0 : 0.02;
    const hi = allowExtremes ? 1 : 0.98;
    ratio = Math.max(lo, Math.min(hi, ratio));
    const pct = ratio * 100 + "%";
    // 静帧层和动效层共用同一个分割比例
    document.querySelectorAll("#viewer .after-clip").forEach((c) => { c.style.width = pct; });
    document.querySelectorAll("#viewer .split-line").forEach((l) => { l.style.left = pct; });
    const img = $("imgBefore");
    const afterImg = $("imgAfter");
    if (img && afterImg && afterImg.clientWidth) {
      // 让 before 图与 after 同尺寸对齐（否则裁切后边缘会错位）
      img.style.width = afterImg.clientWidth + "px";
      img.style.height = afterImg.clientHeight + "px";
    }
  }

  function applyViewClip() {
    if (state.viewMode === "before") setSplit(1, true);
    else if (state.viewMode === "after") setSplit(0, true);
    else setSplit(0.5);
  }

  function bindSplit() {
    document.querySelectorAll("#imgStack, #motionStack").forEach((stack) => {
      const line = stack.querySelector(".split-line");
      if (!line) return;
      let dragging = false;
      const move = (clientX) => {
        const rect = stack.getBoundingClientRect();
        if (!rect.width) return;
        setSplit((clientX - rect.left) / rect.width);
      };
      line.addEventListener("pointerdown", (e) => {
        dragging = true;
        line.setPointerCapture(e.pointerId);
        e.preventDefault();
      });
      line.addEventListener("pointermove", (e) => {
        if (dragging) move(e.clientX);
      });
      line.addEventListener("pointerup", () => (dragging = false));
      stack.addEventListener("pointerdown", (e) => {
        if (e.target === line || e.target.closest(".handle")) return;
        if (state.viewMode !== "split") return;   // 原图/效果模式下不要误拖出裁切线
        move(e.clientX);
      });
    });
    window.addEventListener("resize", () => applyViewClip());
  }

  function setViewMode(mode) {
    // 动效模式缺少「原图对照片」时，对比/原图只能用静帧，先退回静帧
    if (state.videoProxy && state.motionNoOriginal && mode !== "after") {
      exitMotion();
      toast("动效原图不可用，已切回静帧对比", "");
    }
    state.viewMode = mode;
    const v = $("viewer");
    v.classList.remove("mode-after", "mode-before");
    if (mode === "after") v.classList.add("mode-after");
    if (mode === "before") v.classList.add("mode-before");
    document.querySelectorAll("#viewMode button").forEach((b) =>
      b.classList.toggle("active", b.dataset.mode === mode));
    $("viewHint").textContent =
      mode === "split" ? "拖动中间竖线对比前后" :
      mode === "after" ? "当前显示：套用效果" : "当前显示：原图（未套 LUT / 未调整）";
    applyViewClip();
  }

  // ---------------------------------------------------------------- 导出
  async function doExport() {
    if (!state.selection || state.exporting) return;
    state.exporting = true;
    const btn = $("btnExport");
    const btn2 = $("btnExport2");
    btn.disabled = btn2.disabled = true;
    btn.textContent = "导出中…";
    $("exportResult").classList.add("hidden");
    try {
      const r = await api("/api/export", { method: "POST", body: JSON.stringify({}) });
      await pollJob(r.job);
    } catch (e) {
      showExportFail(e.message);
    } finally {
      state.exporting = false;
      btn.disabled = btn2.disabled = false;
      refreshFormatUI();
    }
  }

  async function pollJob(jid) {
    for (let i = 0; i < 3600; i++) {
      await sleep(700);
      const job = await api(`/api/jobs/${jid}`);
      if (job.state === "done") {
        showExportOk(job.result);
        return;
      }
      if (job.state === "failed") {
        showExportFail(job.error || (job.result && job.result.error) || "导出失败");
        return;
      }
    }
    showExportFail("导出超时");
  }

  function showExportOk(r) {
    const box = $("exportResult");
    box.classList.remove("hidden", "fail");
    const fname = String(r.path || "").split(/[\\/]/).pop();
    const fmt = (r.format || "").toUpperCase();
    box.innerHTML = `导出完成 · ${r.seconds}s${fmt ? " · " + fmt : ""}<br/>
      <b>${escapeHtml(fname)}</b><br/>
      ${r.width}×${r.height} · ${r.size_mb}MB
      ${r.raw_note ? "<br/>" + escapeHtml(r.raw_note) : ""}`;
    toast("导出完成 ✓", "ok");
    refreshFormatUI();
  }

  function showExportFail(msg) {
    const box = $("exportResult");
    box.classList.remove("hidden");
    box.classList.add("fail");
    box.innerHTML = "导出失败：" + escapeHtml(msg);
    toast("导出失败", "bad");
  }

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  // ---------------------------------------------------------------- 视频
  // 视频对比需要两段动效：效果 + 原图，用同一条分割线比对
  function enterMotion(url, originalUrl) {
    state.videoProxy = url || "";
    state.videoProxyOriginal = originalUrl || url || "";
    state.motionNoOriginal = !originalUrl;
    const vG = $("videoPlayer");
    const vO = $("videoPlayerOriginal");
    if (!vG || !vO) return;
    vG.src = state.videoProxy;
    vO.src = state.videoProxyOriginal;
    $("motionStack").classList.remove("hidden");
    $("imgStack").classList.add("hidden");
    applyViewClip();
    const p1 = vG.play(); if (p1 && p1.catch) p1.catch(() => {});
    const p2 = vO.play(); if (p2 && p2.catch) p2.catch(() => {});
  }

  function exitMotion() {
    state.videoProxy = "";
    state.videoProxyOriginal = "";
    [$("videoPlayer"), $("videoPlayerOriginal")].forEach((v) => {
      if (!v) return;
      try { v.pause(); } catch (e) {}
      v.removeAttribute("src");
      try { v.load(); } catch (e) {}
    });
    const ms = $("motionStack");
    if (ms) ms.classList.add("hidden");
    const is = $("imgStack");
    if (is) is.classList.remove("hidden");
    const btn = $("btnVideoMode");
    if (btn && state.selection && state.selection.kind === "video") {
      btn.textContent = "视频动效预览";
    }
    applyViewClip();
  }

  async function makeVideoProxy() {
    if (!state.selection || state.selection.kind !== "video") return;
    const btn = $("btnVideoMode");
    btn.disabled = true;
    btn.textContent = "生成中…（共两段，约 10-20 秒）";
    try {
      const r = await api("/api/proxy", {
        method: "POST",
        body: JSON.stringify({ seconds: 5, with_original: true }),
      });
      enterMotion(r.url, r.original_url);
      const two = !!r.original_url;
      const used = r.elapsed ? `（${r.elapsed}s）` : "";
      toast(two ? `动效对比已生成${used}：5 秒循环，可拖线对比前后`
                : "动效已生成（原图对照片生成失败，对比用静帧）", two ? "ok" : "");
      btn.textContent = "重新生成动效";
    } catch (e) {
      toast("动效预览失败：" + e.message, "bad");
      btn.textContent = "视频动效预览";
    } finally {
      btn.disabled = false;
    }
  }

  // ---------------------------------------------------------------- 文件浏览
  // mode = "file" 选素材 / "dir" 选导出文件夹（Windows 式：用同一个浏览器）
  let browseMode = "file";

  async function openBrowser(startPath, mode = "file") {
    browseMode = mode === "dir" ? "dir" : "file";
    const isDir = browseMode === "dir";
    $("modalTitle").textContent = isDir ? "选择导出文件夹" : "选择文件";
    $("modalFoot").classList.toggle("hidden", !isDir);
    $("modalCount").classList.toggle("hidden", isDir);
    $("modal").classList.remove("hidden");
    await browseTo(startPath || "");
  }

  async function browseTo(p) {
    try {
      const data = await api(`/api/browse?p=${encodeURIComponent(p || "")}`);
      state.lastBrowse = data.path;
      $("modalPath").textContent = data.path;
      $("modalPath").dataset.path = data.path;
      const roots = $("modalRoots");
      roots.innerHTML = "";
      (data.roots || []).forEach((r) => {
        const b = document.createElement("button");
        b.textContent = r.name;
        b.onclick = () => browseTo(r.path);
        roots.appendChild(b);
      });

      const list = $("modalList");
      list.className = "modal-list grid";
      list.innerHTML = "";
      $("modalCount").textContent = `${(data.items || []).length} 项`;

      // 选文件夹模式下只列目录（文件在这里没有意义）
      const isDirMode = browseMode === "dir";
      const shown = (data.items || []).filter(
        (it) => !isDirMode || it.kind === "dir");
      $("modalCount").textContent = isDirMode
        ? `${shown.length} 个文件夹` : `${(data.items || []).length} 项`;

      // 上一级（在磁盘根时隐藏，避免点了原地打转）
      const up = document.createElement("div");
      up.className = "media-card dir";
      up.innerHTML = `<span class="thumb-ph">↑</span>
        <div class="meta"><div class="nm">上一级</div>
        <div class="sub">${escapeHtml(shortPath(data.parent))}</div></div>`;
      up.onclick = () => browseTo(data.parent);
      if (!data.parent) up.style.display = "none";
      list.appendChild(up);

      shown.forEach((it) => {
        const card = document.createElement("div");
        if (it.kind === "dir") {
          card.className = "media-card dir";
          card.innerHTML = `<span class="thumb-ph">DIR</span>
            <div class="meta"><div class="nm">${escapeHtml(it.name)}</div>
            <div class="sub">${it.count ? it.count + " 个图片/视频" : "文件夹"}</div></div>`;
          card.onclick = () => browseTo(it.path);
        } else {
          card.className = "media-card";
          const badge = it.is_raw
            ? '<span class="badge raw">RAW</span>'
            : it.kind === "video"
              ? '<span class="badge vid">视频</span>'
              : "";
          // RAW 的显示尺寸是内嵌预览尺寸，标注清楚避免误解
          let line1 = "";
          if (it.is_raw) line1 = `RAW · ${fmtSize(it.size)}`;
          else if (it.kind === "video")
            line1 = [it.width ? `${it.width}×${it.height}` : "",
                     it.duration ? fmtDur(it.duration) : ""].filter(Boolean).join(" · ");
          else line1 = [it.width ? `${it.width}×${it.height}` : "",
                        fmtSize(it.size)].filter(Boolean).join(" · ");
          const line2 = it.mtime ? fmtDateShort(it.mtime) : "";
          card.innerHTML = `${badge}
            <img class="thumb" loading="lazy" src="${it.thumb}" alt=""
                 onerror="this.style.visibility='hidden'">
            <div class="meta">
              <div class="nm" title="${escapeHtml(it.name)}">${escapeHtml(it.name)}</div>
              <div class="sub">${escapeHtml(line1)}</div>
              ${line2 ? `<div class="sub">${escapeHtml(line2)}</div>` : ""}
            </div>`;
          card.onclick = () => {
            $("modal").classList.add("hidden");
            openFile(it.path);
          };
        }
        list.appendChild(card);
      });

      if (!shown.length) {
        list.innerHTML += `<div style="color:var(--fg-3);font-size:12px;
          padding:24px;width:100%;text-align:center">${
            isDirMode ? "这个文件夹下面没有子文件夹，可以直接选它"
                      : "这个文件夹里没有支持的图片或视频"}</div>`;
      }
    } catch (e) {
      toast("浏览失败：" + e.message, "bad");
    }
  }

  function shortPath(p) {
    if (!p) return "";
    const parts = String(p).split(/[\\/]/).filter(Boolean);
    return "…\\" + parts.slice(-2).join("\\");
  }

  // ---------------------------------------------------------------- 事件
  function bindEvents() {
    $("btnPick").onclick = () => openBrowser();
    $("btnPick2").onclick = () => openBrowser();
    $("btnOpen").onclick = () => openBrowser();
    $("btnQuit").onclick = async () => {
      if (!confirm("关闭 LUTBox？（浏览器页面可以留着，服务停掉后需重新启动程序）")) return;
      try {
        await fetch("/api/quit", { method: "POST" });
        document.body.innerHTML =
          '<div style="display:grid;place-items:center;height:100vh;color:#9aa7b8;' +
          'font:15px/2 \'Segoe UI\',\'Microsoft YaHei\',sans-serif;text-align:center">' +
          '<div><div style="font-size:34px;margin-bottom:10px">✓</div>' +
          'LUTBox 已退出<br><span style="font-size:12.5px;color:#6d7a8c">' +
          '如需再次使用，双击文件夹里的「启动 LUTBox.pyw」</span></div></div>';
      } catch (e) {
        toast("退出失败：" + e.message, "bad");
      }
    };
    $("modalClose").onclick = () => $("modal").classList.add("hidden");
    $("modal").addEventListener("click", (e) => {
      if (e.target === $("modal")) $("modal").classList.add("hidden");
    });

    // 精细调整抽屉
    $("btnAdjust").onclick = () => {
      if (!state.selection) {
        toast("先选一张照片或一段视频再调整", "bad");
        return;
      }
      openAdjust();
    };
    $("btnAdjustClose").onclick = closeAdjust;
    $("btnAdjustReset").onclick = resetAdjust;
    $("btnClearRecent").onclick = clearRecent;
    // 主题菜单
    $("btnTheme").onclick = (e) => { e.stopPropagation(); toggleThemeMenu(); };
    document.querySelectorAll("#themePop button").forEach((b) => {
      b.onclick = (e) => { e.stopPropagation(); applyTheme(b.dataset.theme); };
    });
    document.addEventListener("click", (e) => {
      if (!e.target.closest("#themeMenu")) closeThemeMenu();
    });
    // 导出目录：用同一个文件浏览器选（不用再复制粘贴路径）
    $("btnPickDir").onclick = () => openBrowser(state.exportDir || "", "dir");
    $("btnUseDir").onclick = async () => {
      const p = state.lastBrowse;
      if (!p) return;
      try {
        const r = await api("/api/export_dir", {
          method: "POST",
          body: JSON.stringify({ path: p }),
        });
        if (!r.ok) throw new Error(r.error || "设置失败");
        state.exportDir = r.export_dir;
        $("exportDir").value = r.export_dir;
        $("modal").classList.add("hidden");
        toast("导出位置已设为：" + r.export_dir, "ok");
      } catch (e) {
        toast("设置导出位置失败：" + e.message, "bad");
      }
    };
    $("adjustDrawer").addEventListener("click", (e) => {
      if (e.target === $("adjustDrawer")) closeAdjust();
    });

    $("filePathInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        const v = e.target.value.trim();
        if (v) openFile(v);
      }
    });

    // 拖放
    const dz = $("dropzone");
    ["dragenter", "dragover"].forEach((ev) =>
      document.addEventListener(ev, (e) => {
        e.preventDefault();
        dz.classList.add("over");
      }));
    ["dragleave", "drop"].forEach((ev) =>
      document.addEventListener(ev, (e) => {
        e.preventDefault();
        if (ev === "drop" || e.target === document.documentElement) dz.classList.remove("over");
      }));
    document.addEventListener("drop", async (e) => {
      const files = e.dataTransfer?.files;
      if (files && files.length) {
        const f = files[0];
        // 浏览器安全限制：拖入文件拿不到完整路径，提示用选择器
        toast("浏览器无法直接读取拖入文件的完整路径，已打开文件选择器", "");
        openBrowser();
      }
    });

    $("lutSearch").addEventListener("input", () => renderLutList());

    $("strength").addEventListener("input", (e) => {
      const v = Number(e.target.value) / 100;
      $("strengthVal").textContent = Math.round(v * 100) + "%";
      state.recipe.strength = v;
      setRecipe({ strength: v });
    });
    $("exposure").addEventListener("input", (e) => {
      const ev = Number(e.target.value) / 100;
      $("exposureVal").textContent = ev.toFixed(1) + " EV";
      state.recipe.exposure = Math.pow(2, ev);
      setRecipe({ exposure: Math.pow(2, ev) });
    });

    document.querySelectorAll("#gammaSeg button").forEach((b) => {
      b.onclick = () => setRecipe({ gamma: b.dataset.gamma });
    });
    document.querySelectorAll("#qualitySeg button").forEach((b) => {
      b.onclick = () => setRecipe({ quality: b.dataset.q }, { silent: true });
    });
    document.querySelectorAll("#encoderSeg button").forEach((b) => {
      b.onclick = () => setRecipe({ speed_first: b.dataset.speed === "1" },
                                  { silent: true });
    });
    // 导出格式：只影响导出，不需要重新渲染预览
    document.querySelectorAll("#photoFmtSeg button").forEach((b) => {
      b.onclick = () => {
        state.recipe.photo_format = b.dataset.f;
        setRecipe({ photo_format: b.dataset.f }, { silent: true });
      };
    });
    document.querySelectorAll("#videoFmtSeg button").forEach((b) => {
      b.onclick = () => {
        state.recipe.video_format = b.dataset.f;
        setRecipe({ video_format: b.dataset.f }, { silent: true });
      };
    });
    $("keepAudio").addEventListener("change", (e) => {
      setRecipe({ audio: e.target.checked }, { silent: true });
    });

    document.querySelectorAll("#viewMode button").forEach((b) => {
      b.onclick = () => setViewMode(b.dataset.mode);
    });

    $("btnExport").onclick = doExport;
    $("btnExport2").onclick = doExport;
    $("btnVideoMode").onclick = makeVideoProxy;
    $("btnCloseMedia").onclick = closeMedia;
    $("btnReveal").onclick = () => {
      if (state.selection) toast(state.selection.path, "");
    };
    $("btnImportLut").onclick = async () => {
      const p = prompt("输入 .cube 文件的完整路径（可以先把文件拖到桌面再复制路径）：");
      if (!p) return;
      try {
        const r = await api("/api/lut/import", { method: "POST", body: JSON.stringify({ path: p.trim() }) });
        toast("已导入：" + r.lut.name, "ok");
        await loadLuts();
        setRecipe({ lut_id: r.lut.id });
      } catch (e) {
        toast("导入失败：" + e.message, "bad");
      }
    };

    bindSplit();
    document.addEventListener("keydown", (e) => {
      if (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA") return;
      if (e.key === "1") setViewMode("before");
      if (e.key === "2") setViewMode("split");
      if (e.key === "3") setViewMode("after");
      if (e.key === "0") setViewMode("split");
      if (e.key === "Escape") {
        if (!$("themePop").classList.contains("hidden")) closeThemeMenu();
        else if (!$("adjustDrawer").classList.contains("hidden")) closeAdjust();
        else if (!$("modal").classList.contains("hidden")) $("modal").classList.add("hidden");
        else if (state.selection) closeMedia();
      }
    });
  }

  function escapeHtml(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
    ));
  }

  window.addEventListener("DOMContentLoaded", init);

  // 调试辅助：地址栏加 #scrolllut 会把 LUT 列表滚到底；#adjust 打开精细调整抽屉；
  // #view-before / #view-after / #view-split 切换查看模式（用于截图自检）
  window.addEventListener("load", () => {
    const h = location.hash;
    if (h === "#scrolllut") {
      setTimeout(() => {
        const l = document.getElementById("lutList");
        if (l) l.scrollTop = l.scrollHeight;
      }, 1200);
    }
    if (h === "#adjust") {
      setTimeout(() => {
        if (document.getElementById("adjustDrawer").classList.contains("hidden")) {
          document.getElementById("btnAdjust").click();
        }
      }, 1500);
    }
    const m = /^#view-(before|after|split)$/.exec(h);
    if (m) {
      setTimeout(() => {
        const btn = document.querySelector(`#viewMode button[data-mode="${m[1]}"]`);
        if (btn) btn.click();
      }, 2200);
    }
    if (h === "#motion") {
      setTimeout(() => {
        const btn = document.getElementById("btnVideoMode");
        if (btn && !btn.classList.contains("hidden")) btn.click();
      }, 2200);
    }
    // #fxdemo：自动点一下主按钮，用于截图/自检核对点击动效
    if (h === "#fxdemo") {
      setTimeout(() => {
        const b = document.getElementById("btnExport2");
        if (!b) return;
        const r = b.getBoundingClientRect();
        b.dispatchEvent(new PointerEvent("pointerdown", {
          bubbles: true, clientX: r.left + 40, clientY: r.top + 14,
        }));
        // 把动效产物数量写进 title，方便 --dump-dom 校验
        setTimeout(() => {
          const layer = document.querySelector(".px-frag");
          const rip = document.querySelector(".liquid-ripple");
          document.title = "FX " + JSON.stringify({
            fragLayers: document.querySelectorAll(".px-frag").length,
            fragCells: document.querySelectorAll(".px-frag i").length,
            ripples: document.querySelectorAll(".liquid-ripple").length,
            fragBox: layer ? [Math.round(layer.getBoundingClientRect().width),
                              Math.round(layer.getBoundingClientRect().height)] : null,
            theme: document.documentElement.dataset.theme,
            hasRipple: !!rip,
          });
        }, 60);
      }, 1200);
    }
    // #thememenu：打开主题菜单（截图自检用）
    if (h === "#thememenu") {
      setTimeout(() => openThemeMenu(), 1500);
    }
    // #dirpick：直接打开「选择导出文件夹」弹窗（截图自检用）
    if (h === "#dirpick") {
      setTimeout(() => openBrowser("C:\\Users", "dir"), 1200);
    }
    // #browse=<urlencoded path> 直接打开素材浏览弹窗（用于截图自检）
    if (h.startsWith("#browse=")) {
      let raw = h.slice(8);
      const wantMeasure = raw.endsWith("#measure");
      if (wantMeasure) raw = raw.slice(0, -8);
      const p = decodeURIComponent(raw);
      setTimeout(() => {
        document.getElementById("modal").classList.remove("hidden");
        browseTo(p);
      }, 1200);
      // 带 #measure 时把布局测量结果写进 title，便于用 --dump-dom 读取
      if (wantMeasure) {
        setTimeout(() => {
          try {
            const box = document.querySelector(".modal-box");
            const list = document.getElementById("modalList");
            const card = document.querySelector("#modalList .media-card:not(.dir)");
            const thumb = card && card.querySelector(".thumb");
            const cs = getComputedStyle(list);
            const tcs = thumb ? getComputedStyle(thumb) : null;
            const ccs = card ? getComputedStyle(card) : null;
            const out = {
              boxH: box && Math.round(box.getBoundingClientRect().height),
              listH: list && Math.round(list.getBoundingClientRect().height),
              listScrollH: list && Math.round(list.scrollHeight),
              listClientH: list && list.clientHeight,
              rows: cs.gridTemplateRows ? cs.gridTemplateRows.split(" ").length : 0,
              rowsRaw: (cs.gridTemplateRows || "").slice(0, 90),
              alignContent: cs.alignContent,
              alignItems: cs.alignItems,
              gridAutoRows: cs.gridAutoRows,
              listDisplay: cs.display,
              cardH: card ? Math.round(card.getBoundingClientRect().height) : 0,
              cardW: card ? Math.round(card.getBoundingClientRect().width) : 0,
              cardDisplay: ccs ? ccs.display : "",
              cardAlignSelf: ccs ? ccs.alignSelf : "",
              thumbH: thumb ? Math.round(thumb.getBoundingClientRect().height) : 0,
              thumbW: thumb ? Math.round(thumb.getBoundingClientRect().width) : 0,
              thumbAspect: tcs ? tcs.aspectRatio : "",
              thumbHeightCss: tcs ? tcs.height : "",
              thumbNatural: thumb ? `${thumb.naturalWidth}x${thumb.naturalHeight}` : "",
              thumbComplete: thumb ? thumb.complete : null,
              metaH: card && card.querySelector(".meta")
                ? Math.round(card.querySelector(".meta").getBoundingClientRect().height) : 0,
              cards: document.querySelectorAll("#modalList .media-card").length,
            };
            document.title = "MEASURE " + JSON.stringify(out);
          } catch (e) {
            document.title = "MEASURE_ERR " + e.message;
          }
        }, 4200);
      }
    }
  });
})();
