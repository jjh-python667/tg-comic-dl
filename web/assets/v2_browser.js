/* ==========================================================================
   tg-comic-dl v2.0 — Visual Resource Browser Controller
   Unifies all 10 download methods -> Visual Comment-Jump Inspector ->
   Locked Manifest Cart -> 7-Layer Anti-Misdownload Guards.
   Zero remote dependencies.
   ========================================================================== */
(function () {
  "use strict";

  const V2_NAV_ITEMS = [
    { id: "home", icon: "🏠", label: "首页", group: "发现与获取" },
    { id: "inspect", icon: "🔗", label: "解析链接", group: "发现与获取" },
    { id: "studio", icon: "🧠", label: "智能工作台", group: "发现与获取" },
    { id: "channels", icon: "📺", label: "我的频道", group: "发现与获取" },
    { id: "saved", icon: "⭐", label: "收藏夹", group: "发现与获取" },
    { id: "search", icon: "🔍", label: "搜索资源", group: "发现与获取" },
    { id: "subscriptions", icon: "🔔", label: "订阅追更", group: "发现与获取" },
    { id: "cart", icon: "🛒", label: "待下载", group: "决策与执行", badgeId: "v2NavCartBadge" },
    { id: "jobs", icon: "⬇", label: "下载任务", group: "决策与执行", badgeId: "v2NavJobsBadge" },
    { id: "library", icon: "📚", label: "本地资源", group: "资产与管理", badgeId: "v2NavLibBadge" },
    { id: "missing", icon: "🗂️", label: "缺集补全", group: "资产与管理", badgeId: "v2NavMissingBadge" },
    { id: "settings", icon: "⚙", label: "设置", group: "资产与管理" },
  ];

  const TEN_ENTRIES = [
    { id: "inspect", icon: "🔗", title: "链接解析", desc: "粘贴链接自动跳入评论区，展示真实文件与缩略图", badge: "常用" },
    { id: "channels", icon: "📺", title: "频道浏览", desc: "按时间、类型、关键词与体积筛选封面卡片", badge: "浏览" },
    { id: "inspect_comment", icon: "💬", title: "评论区精准下载", desc: "8 种独立范围，单条评论链接不误合并", badge: "精准" },
    { id: "search", icon: "🔍", title: "跨频道搜索", desc: "在已加入频道与本地缓存中一键搜关键词", badge: "检索" },
    { id: "channels_range", icon: "📦", title: "范围下载", desc: "按消息编号、日期或锚点前后批量拉取核对", badge: "批量" },
    { id: "saved", icon: "⭐", title: "收藏夹下载", desc: "增量同步手机转发与收藏，保留原转发来源", badge: "日常" },
    { id: "clipboard", icon: "📋", title: "剪贴板监听", desc: "默认关闭，开启后自动捕获、去重且不回环", badge: "日常" },
    { id: "subscriptions", icon: "🔔", title: "追更与检查", desc: "扫描水位与已交付记录分离，可暂停规则", badge: "追更" },
    { id: "inspect_drop", icon: "🧲", title: "文件拖入", desc: "拖入 TXT、CSV、TG导出 JSON、书签与 .url", badge: "迁入" },
    { id: "missing", icon: "🗂️", title: "缺集补全", desc: "扫描本地系列缺失话数与重复集，一键频道寻源", badge: "整理" },
  ];

  function isReadOnlyMode() {
    if (typeof window !== "undefined" && window.appStatus && window.appStatus.read_only) return true;
    if (typeof document !== "undefined" && document.body && (document.body.classList.contains("v2-readonly") || document.body.classList.contains("read-only"))) {
      return true;
    }
    return false;
  }

  const v2State = {
    view: "home",
    cart: null,
    plans: [],
    channels: [],
    selectedChannel: "",
    channelPosts: [],
    channelSelectedUrls: new Set(),
    channelOldestId: null,
    channelHasMore: false,
    rangePosts: [],
    savedItems: [],
    searchResults: [],
    searchWarnings: [],
    missingReport: null,
    missingCandidates: null,
    clipboardInbox: [],
    batchPreview: null,
    batchRequestSeq: 0,
    batchAbort: null,
    viewScrollY: {},
    homeDraft: "",
    homeHubDismissed: false,
    channelCompactList: false,
    theme: "dark",
    inspector: {
      open: false,
      requestSeq: 0,
      snapshot: null,
      scope: "post_and_comments",
      selectedIds: new Set(),
      selectionUndoStack: [],
      lastClickedItemId: "",
      renderLimit: 80,
      selectedSenders: new Set(),
      showAllFiles: false,
      showCommentClusters: false,
      editingCartId: null,
      filterKind: "all",
      filterRes: "all",
      filterKeyword: "",
      filterMinKb: 0,
      filterMaxMb: 0,
      includeUnknownSize: true,
      hideDownloaded: false,
      includeCoverWithComments: false,
      includeSuspectedAds: false,
      showDiagDetails: false,
      mainOnlyConfirmed: false,
      selectedSequelUrls: new Set(),
      reconfirmedDiff: false,
      cartUndoAvailable: false,
      lastFocusedTrigger: null,
      isComposingFilter: false,
    },
  };

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtBytes(bytes) {
    const n = Number(bytes || 0);
    if (!Number.isFinite(n) || n <= 0) return "0 B";
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    if (n < 1024 ** 3) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    return `${(n / 1024 ** 3).toFixed(2)} GB`;
  }

  function fmtDate(ts) {
    if (!ts) return "—";
    try {
      const d = new Date(Number(ts) * 1000);
      return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
    } catch {
      return "—";
    }
  }

  function fmtDuration(sec) {
    const s = Math.max(0, Math.round(Number(sec || 0)));
    if (!s) return "";
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${m}:${String(r).padStart(2, "0")}`;
  }

  function toast(msg) {
    if (typeof window.showToast === "function") window.showToast(msg);
  }

  async function req(url, opts) {
    if (typeof window.api === "function") return await window.api(url, opts);
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json" },
      ...(opts || {}),
    });
    return await res.json();
  }

  /* ------------------------------------------------------------------------
     Inspector Pure Filtering & Hidden-Selection Guard Logic (Testable!)
     ------------------------------------------------------------------------ */
  function getFilteredInspectorItems(insp) {
    const snap = insp.snapshot;
    if (!snap || !Array.isArray(snap.items)) return [];
    const kw = String(insp.filterKeyword || "").trim().toLowerCase();
    const minBytes = Math.max(0, Number(insp.filterMinKb || 0)) * 1024;
    const maxBytes = Math.max(0, Number(insp.filterMaxMb || 0)) * 1024 * 1024;
    return snap.items.filter((it) => {
      if (insp.filterKind !== "all" && it.kind !== insp.filterKind) return false;
      if (insp.filterRes !== "all") {
        if (insp.filterRes === "1080P+" && !["1080P", "2K", "4K"].includes(it.resolution_label)) return false;
        else if (insp.filterRes !== "1080P+" && it.resolution_label !== insp.filterRes) return false;
      }
      if (insp.hideDownloaded && it.already_downloaded) return false;
      // T13: Unknown-size toggle works independently even when min/max bounds are 0!
      if (!it.size_known) {
        if (!insp.includeUnknownSize) return false;
      } else if (minBytes > 0 || maxBytes > 0) {
        if (minBytes > 0 && Number(it.size_bytes || 0) < minBytes) return false;
        if (maxBytes > 0 && Number(it.size_bytes || 0) > maxBytes) return false;
      }
      if (kw) {
        const hay = `${it.filename || ""} ${it.caption || ""} ${it.sender_label || ""} ${it.group_label || ""}`.toLowerCase();
        if (!hay.includes(kw)) return false;
      }
      return true;
    });
  }

  function computeInspectorStats(insp) {
    const snap = insp.snapshot;
    const allItems = (snap && snap.items) || [];
    const visibleItems = getFilteredInspectorItems(insp);
    const visibleSet = new Set(visibleItems.map((x) => x.item_id));
    let selectedCount = 0;
    let selectedBytes = 0;
    let unknownCount = 0;
    let hiddenSelectedCount = 0;
    let selectedDownloadedCount = 0;
    let selectedAdCount = 0;
    for (const it of allItems) {
      if (!insp.selectedIds.has(it.item_id)) continue;
      selectedCount++;
      if (it.size_known) selectedBytes += Number(it.size_bytes || 0);
      else unknownCount++;
      if (!visibleSet.has(it.item_id)) hiddenSelectedCount++;
      if (it.already_downloaded) selectedDownloadedCount++;
      if (it.suspected_ad) selectedAdCount++;
    }
    return {
      totalCount: allItems.length,
      visibleCount: visibleItems.length,
      selectedCount,
      selectedBytes,
      unknownCount,
      hiddenSelectedCount,
      selectedDownloadedCount,
      selectedAdCount,
    };
  }

  /* ------------------------------------------------------------------------
     T12 Pure Multi-Link Extractor (Unified Input — never drops valid links,
     never sends private links to search, preserves line numbers & errors)
     ------------------------------------------------------------------------ */
  function extractUnifiedLinks(rawText) {
    const text = String(rawText || "");
    const lines = text.split(/\r?\n/);
    const linkRe = /(?:tg:\/\/(?:saved\/\d+|(?:resolve|privatepost)\?\S+)|(?:https?:\/\/)?(?:t\.me|telegram\.me|telegram\.dog|telegra\.ph|graph\.org|teletype\.in)\/[^\s<>"'\])]+|(?:trial|demo):\/\/[^\s]+)/gi;
    const candidates = [];
    const errors = [];
    const seenUrls = new Set();
    let duplicateCount = 0;

    lines.forEach((rawLine, idx) => {
      const lineNo = idx + 1;
      const trimmed = rawLine.trim();
      if (!trimmed) return;
      const matches = trimmed.match(linkRe);
      if (matches && matches.length) {
        for (const m of matches) {
          const clean = m.replace(/[.,;:!?，。；：！？)）\]】'"]+$/, "");
          const key = clean.toLowerCase();
          if (seenUrls.has(key)) {
            duplicateCount++;
            candidates.push({ url: clean, source_line: lineNo, status: "duplicate", duplicate_reason: "与上方链接重复" });
            continue;
          }
          seenUrls.add(key);
          candidates.push({ url: clean, source_line: lineNo, status: "ready" });
        }
      } else if (/^https?:\/\//i.test(trimmed) || /t\.me|telegram|telegra|graph\.org|tg:/i.test(trimmed)) {
        errors.push({ line: lineNo, raw: trimmed, reason: "链接格式不完整或无法识别" });
      }
    });

    const uniqueValid = candidates.filter((c) => c.status === "ready");
    return {
      candidates,
      uniqueUrls: uniqueValid.map((c) => c.url),
      errors,
      counts: {
        total_raw: candidates.length + errors.length,
        candidates: uniqueValid.length,
        duplicates: duplicateCount,
        invalid: errors.length,
      },
      hasAnyLinkLike: candidates.length > 0 || errors.length > 0,
    };
  }

  /* ------------------------------------------------------------------------
     P0 Pure Helpers (T01–T06, T10) — Exported for Unit & UI Contract Tests
     ------------------------------------------------------------------------ */
  function isSnapshotCommentsUnverified(snap) {
    if (!snap) return false;
    if (snap.scope_verified === false) return true;
    const st = String(snap.comment_scan_status || (snap.scan_diagnostics && snap.scan_diagnostics.status) || "").toLowerCase();
    if (["unverified", "partial", "truncated", "inaccessible", "error", "unknown"].includes(st)) return true;
    if (snap.requires_main_only_confirm) return true;
    const expected = Number(snap.expected_replies || (snap.scan_diagnostics && snap.scan_diagnostics.expected_replies) || 0);
    const scanned = Number(snap.total_comments_scanned || (snap.scan_diagnostics && snap.scan_diagnostics.total_comments_scanned) || 0);
    const jump = String(snap.comment_jump_status || "").toLowerCase();
    if (expected > 0 && scanned === 0 && !snap.comment_id && !snap.is_single && !snap.is_telegraph) return true;
    if (["error", "blocked", "timeout", "inaccessible", "truncated", "partial", "unverified"].includes(jump)) return true;
    return false;
  }

  function buildUnverifiedHeadline(snap) {
    if (!snap) return "";
    if (snap.unverified_headline) return String(snap.unverified_headline);
    const mainImgs = (snap.items || []).filter((it) => it.origin === "main_post" && it.kind === "image").length;
    const mainTotal = (snap.items || []).filter((it) => it.origin === "main_post").length;
    if (mainImgs > 0) return `已找到 ${mainImgs} 张主帖图，评论区未核实`;
    if (mainTotal > 0) return `已找到 ${mainTotal} 个主帖文件，评论区未核实`;
    return "评论区未核实，当前不能确认正文是否找全";
  }

  function isItemSafeCover(it, idx, snap) {
    if (!it) return false;
    const kind = String(it.kind || "image").toLowerCase();
    // T06 invariant: MP4/PDF/EPUB/TXT/archive MUST NEVER be mislabeled as cover!
    if (kind !== "image") return false;
    if (it.is_cover === true || it.group_key === "cover") return true;
    if (it.is_cover === false) return false;
    const hasComments = (snap && Array.isArray(snap.items)) ? snap.items.some((x) => x.origin === "comment") : false;
    return idx === 0 && it.origin === "main_post" && hasComments;
  }

  function buildConfirmationSummary(insp) {
    const snap = insp && insp.snapshot;
    if (!snap) {
      return {
        bodyCount: 0,
        reusedCount: 0,
        newCount: 0,
        coverCount: 0,
        selectedBytes: 0,
        unknownCount: 0,
        text: "尚未选择文件",
      };
    }
    const items = snap.items || [];
    const selected = items.filter((it) => insp.selectedIds && insp.selectedIds.has(it.item_id));
    let bodyCount = 0;
    let coverCount = 0;
    let reusedCount = 0;
    let selectedBytes = 0;
    let unknownCount = 0;
    let newBytes = 0;
    const hasComments = items.some((x) => x.origin === "comment");
    selected.forEach((it, idx) => {
      const cover = isItemSafeCover(it, idx, snap);
      if (cover && !insp.includeCoverWithComments && hasComments) {
        // Excluded cover is not counted toward body pages, unknown size, or transfer bytes
        return;
      }
      if (cover) coverCount++;
      else bodyCount++;
      if (it.size_known) selectedBytes += Number(it.size_bytes || 0);
      if (it.already_downloaded) {
        reusedCount++;
      } else {
        if (it.size_known) newBytes += Number(it.size_bytes || 0);
        else unknownCount++;
      }
    });

    // If backend gave an explicit confirmation_summary and user has not diverged from initial selection, respect it cleanly
    const srv = snap.confirmation_summary;
    const initIds = (snap.selection && snap.selection.selected_item_ids) || [];
    const sameAsInit = srv && initIds.length === selected.length && initIds.every((id) => insp.selectedIds.has(id));
    if (sameAsInit) {
      const bCnt = Number(srv.body_count != null ? srv.body_count : bodyCount);
      const rCnt = Number(srv.reused_count != null ? srv.reused_count : reusedCount);
      const nCnt = Number(srv.new_count != null ? srv.new_count : Math.max(0, bCnt - rCnt));
      const estBytes = Number(srv.estimated_bytes != null ? srv.estimated_bytes : newBytes);
      const unkCnt = Number(srv.unknown_size_count != null ? srv.unknown_size_count : unknownCount);
      const txt = srv.text || `正文 ${bCnt} 页 · 已有 ${rCnt} 页 · 本次取 ${nCnt} 页`;
      return {
        bodyCount: bCnt,
        reusedCount: rCnt,
        newCount: nCnt,
        coverCount: Number(srv.cover_count != null ? srv.cover_count : coverCount),
        selectedBytes: estBytes,
        unknownCount: unkCnt,
        text: txt,
      };
    }

    const effectiveBody = bodyCount > 0 ? bodyCount : (coverCount > 0 ? coverCount : 0);
    const newCount = Math.max(0, effectiveBody - reusedCount);
    const hasOnlyImages = selected.length > 0 && selected.every((it) => it.kind === "image");
    const unit = hasOnlyImages ? "页" : "项";
    const text = `正文 ${effectiveBody} ${unit} · 已有 ${reusedCount} ${unit} · 本次取 ${newCount} ${unit}`;
    return {
      bodyCount: effectiveBody,
      reusedCount,
      newCount,
      coverCount,
      selectedBytes: newBytes,
      unknownCount,
      text,
    };
  }

  function getUnifiedLoginInfo(statusObj) {
    const st = statusObj || (typeof window !== "undefined" ? window.appStatus : null) || {};
    if (typeof window !== "undefined" && typeof window.describeLoginState === "function") {
      return window.describeLoginState(st);
    }
    const code = String(st.tdl_login_state || (st.tdl_logged_in ? "logged_in" : "logged_out")).toLowerCase();
    return {
      tdl: {
        code,
        tone: code === "logged_in" ? "ok" : (code === "missing" ? "danger" : (code === "checking" ? "info" : "warn")),
        pillText: code === "logged_in" ? "Telegram 已验证" : code === "missing" ? "缺少 tdl" : code === "no_session" ? "无会话" : code === "checking" ? "验证中…" : (code === "proxy_timeout" || code === "unknown") ? "代理超时 / 无法验证" : "明确未登录",
        channelHint: code === "logged_in" ? "Telegram 已验证，可浏览频道并跳入评论区预览。" : "当前无法拉取实时频道，可先免登录体验离线演示或点击重新验证。",
        showLoginActions: code !== "logged_in" && code !== "missing" && code !== "checking",
        showRetry: code !== "logged_in" && code !== "checking",
      },
      telethon: {
        code: st.telethon_login_state || (st.telethon_logged_in ? "session_present" : "not_configured"),
        text: st.telethon_logged_in ? "Telethon：有会话" : "Telethon：未配置",
      },
    };
  }

  function renderChannelLoginBar(statusObj) {
    const bar = document.getElementById("v2ChannelLoginBanner");
    const status = document.getElementById("v2ChannelStatusBar");
    const info = getUnifiedLoginInfo(statusObj);
    const tdl = info.tdl;
    const tl = info.telethon;
    if (bar) {
      if (tdl.code === "logged_in") {
        bar.style.display = "none";
      } else {
        bar.style.display = "";
        bar.className = `v2-login-inline-bar ${tdl.tone === "danger" ? "danger" : (tdl.tone === "info" ? "info" : "warn")}`;
        bar.innerHTML = `
          <div>
            <strong>tdl：${esc(tdl.pillText)}</strong> · <span class="v2-chip">${esc(tl.text)}</span>
            <div style="margin-top:3px;opacity:0.92;">${esc(tdl.channelHint)}</div>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            ${tdl.showRetry ? `<button type="button" class="btn xs" id="v2ChanVerifyLoginBtn">🔄 重新验证</button>` : ""}
            ${tdl.showLoginActions ? `<button type="button" class="btn xs primary" id="v2ChanLoginQrBtn">📷 扫码登录</button>` : ""}
            <button type="button" class="btn xs success" id="v2ChanOfflineDemoBtn">⚡ 免登录离线演示</button>
          </div>
        `;
        document.getElementById("v2ChanVerifyLoginBtn")?.addEventListener("click", () => {
          if (typeof window.verifyLogin === "function") window.verifyLogin();
        });
        document.getElementById("v2ChanLoginQrBtn")?.addEventListener("click", () => {
          if (typeof window.launchLogin === "function") window.launchLogin("qr");
        });
        document.getElementById("v2ChanOfflineDemoBtn")?.addEventListener("click", () => {
          if (window.V2Studio) window.V2Studio.openDemo30Modal("album_120");
          else openVisualInspector("trial://qingkong", { demo: true });
        });
      }
    }
    if (status && !v2State.channelPosts.length && !v2State.channels.length) {
      status.textContent = tdl.channelHint;
    }
  }

  /* ------------------------------------------------------------------------
     DOM Mounting: Desktop 10-View Sidebar + Global Bar + Persistent Cart Bar
     ------------------------------------------------------------------------ */
  function buildShellDom() {
    if (typeof document === "undefined" || !document.body) return;
    if (document.getElementById("v2Shell")) return;

    const wrap = document.querySelector(".wrap");
    if (!wrap) return;

    document.body.classList.add("v2-desktop", "v2-view-home");

    const shell = document.createElement("div");
    shell.id = "v2Shell";
    shell.className = "v2-shell";

    // Sidebar
    const sidebar = document.createElement("aside");
    sidebar.className = "v2-sidebar";
    sidebar.setAttribute("aria-label", "纸飞机资源浏览器导航");

    let sideHtml = `
      <div class="v2-side-brand">
        <div class="v2-side-brand-logo">✈</div>
        <div>
          <div class="v2-side-brand-title">纸飞机资源浏览器</div>
          <div class="v2-side-brand-sub">看得见 · 选得准 · 锁定下载</div>
        </div>
      </div>
    `;
    let lastGroup = "";
    for (const item of V2_NAV_ITEMS) {
      if (item.group !== lastGroup) {
        lastGroup = item.group;
        sideHtml += `<div class="v2-side-group">${esc(lastGroup)}</div>`;
      }
      sideHtml += `
        <button type="button" class="v2-nav-btn${item.id === "home" ? " active" : ""}" data-v2-nav="${item.id}">
          <span class="v2-nav-left"><span>${item.icon}</span><span>${esc(item.label)}</span></span>
          ${item.badgeId ? `<span id="${item.badgeId}" class="v2-nav-badge" style="display:none">0</span>` : ""}
        </button>
      `;
    }
    sideHtml += `
      <div class="v2-side-footer">
        <div>🛡 七重防误下载 + 清单锁定已启用</div>
        <div>⚡ 支持点击评论跳转穿透私密讨论组</div>
      </div>
    `;
    sidebar.innerHTML = sideHtml;

    // Main Area
    const main = document.createElement("div");
    main.className = "v2-main";

    const topbar = document.createElement("div");
    topbar.className = "v2-topbar";
    topbar.innerHTML = `
      <button id="v2SideCollapseBtn" type="button" class="btn sm ghost v2-readonly-hide" title="折叠或展开侧边栏" aria-label="折叠侧边栏">☰</button>
      <div class="v2-global-search-wrap">
        <span aria-hidden="true">🔍</span>
        <input id="v2GlobalInput" type="text" placeholder="粘贴链接、搜关键词，或输入中文指令（如：只看有哪些更新，不要下载）..." />
        <button id="v2GlobalActionBtn" type="button" class="btn primary sm">解析 / 执行</button>
      </div>
      <span id="v2ReadOnlyBadge" class="v2-readonly-only v2-chip warn">🔒 局域网只读阅读模式（仅限浏览与阅读，未开放跨端管理）</span>
      <div class="v2-top-actions">
        <button id="v2Demo30TopBtn" type="button" class="btn sm success v2-readonly-hide" title="免登录离线示例：2封面 → 120页正文 → 仅补第73页 → 沙箱阅读">⚡ 试用示例</button>
        <button id="v2DemoInspectBtn" type="button" class="btn sm ghost v2-readonly-hide" title="免登录体验下载前可视化预览与评论区分组">✨ 预览弹窗演示</button>
        <button id="v2ClipModeToggleBtn" type="button" class="btn sm ghost v2-readonly-hide" title="切换剪贴板监听落点">📋 剪贴板：直下</button>
        <button id="v2ThemeToggleBtn" type="button" class="btn sm ghost" title="切换深色 / 浅色高对比主题">🌓 浅色主题</button>
        <button id="v2LanTopBtn" type="button" class="btn sm ghost v2-readonly-hide" onclick="openLanModal()">📱 手机看库</button>
      </div>
    `;

    const content = document.createElement("div");
    content.className = "v2-content";
    content.id = "v2Content";

    // Build dedicated v2 views
    content.innerHTML = `
      <!-- VIEW: HOME (T11 Single Primary Input, Primary CTA, Secondary Demo, Collapsible Login) -->
      <section id="v2ViewHome" class="v2-view active">
        <div class="v2-cmd-hero" id="v2HomeHeroDrop">
          <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;flex-wrap:wrap;">
            <div>
              <h2 style="margin:0 0 4px;font-size:20px;font-weight:700;">发来一个或多个链接，先看正文在哪里，选好再下载。</h2>
              <p style="margin:0;color:var(--text-soft);font-size:13px;">支持粘贴单条/多条/区间链接、拖入清单文件或输入中文指令；断了只补缺页，核验后直达阅读。</p>
            </div>
            <span class="v2-chip info">🛡 清单锁定 · 断页可补</span>
          </div>
          <div class="v2-cmd-box">
            <textarea id="v2HomeUnifiedInput" class="v2-home-primary-textarea" rows="1" placeholder="粘贴一条或多条 Telegram / 评论 / Telegraph 链接（或拖入 TXT/CSV/JSON），也可输入中文指令如：只看有哪些更新，不要下载"></textarea>
            <button type="button" class="btn primary" id="v2HomeUnifiedGoBtn">👁 解析并预览</button>
            <button type="button" class="btn success" id="v2HeroDemo30Btn">⚡ 试用示例</button>
          </div>
          <div class="v2-cmd-quick">
            <button type="button" class="btn sm ghost" id="v2HeroDemoBtn">👁 预览弹窗示例</button>
            <button type="button" class="btn sm" data-v2-jump="saved">⭐ 收藏夹</button>
            <button type="button" class="btn sm" data-v2-jump="channels">📺 浏览频道</button>
            <button type="button" class="btn sm" data-v2-jump="studio">🧠 智能工作台</button>
          </div>
          <details id="v2HomeLoginDrawer" class="v2-login-collapsible" style="display:none;">
            <summary id="v2HomeLoginSummary">🔐 Telegram 登录与代理状态（点击按需展开）</summary>
            <div id="v2HomeLoginDrawerBody" style="margin-top:8px;display:flex;flex-wrap:wrap;gap:8px;align-items:center;"></div>
          </details>
          <div id="v2HomeBatchPreviewBox" class="v2-batch-preview-box" style="display:none;"></div>
        </div>

        <div id="v2HomeHubCard" class="v2-section-card" style="display:none">
          <div class="v2-section-head">
            <h3>👋 继续上次的事</h3>
            <button type="button" class="btn xs ghost" id="v2HomeHubDismissBtn">暂不显示</button>
          </div>
          <div id="v2HomeHubBody"></div>
        </div>

        <div id="v2HomeClipboardInbox" class="v2-section-card" style="display:none">
          <div class="v2-section-head">
            <h3>📋 剪贴板待选收件箱</h3>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              <button type="button" class="btn xs" id="v2ClipPauseBtn">⏸ 暂停监听</button>
              <button type="button" class="btn xs ghost" id="v2ClearInboxBtn">清空收件箱</button>
            </div>
          </div>
          <div id="v2HomeInboxList"></div>
        </div>

        <div class="v2-section-card">
          <div class="v2-section-head">
            <h3>按来源获取资源（全入口统一：收件箱 → 核对 → 确认 → 交付）</h3>
            <span class="v2-chip info">新增来源默认只预览</span>
          </div>
          <div class="v2-grid-cards" id="v2TenEntriesGrid">
            ${TEN_ENTRIES.map((e) => `
              <div class="v2-entry-card" data-v2-entry="${e.id}">
                <div class="v2-entry-top">
                  <span class="v2-entry-icon">${e.icon}</span>
                  <span class="v2-chip">${esc(e.badge)}</span>
                </div>
                <div class="v2-entry-title">${esc(e.title)}</div>
                <div class="v2-entry-desc">${esc(e.desc)}</div>
              </div>
            `).join("")}
          </div>
        </div>
      </section>

      <!-- VIEW: INSPECT LINK + DRAG-DROP + COMMENT LINK -->
      <section id="v2ViewInspect" class="v2-view">
        <div class="v2-section-card">
          <div class="v2-section-head">
            <h3>🔗 在线链接解析 &amp; 评论区跨越式直跳预览</h3>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              <button type="button" class="btn xs success" id="v2InspectDemoComicBtn">演示：晴空物语漫画</button>
              <button type="button" class="btn xs" id="v2InspectDemoAnimeBtn">演示：动画 1080P</button>
              <button type="button" class="btn xs ghost" data-v2-jump="jobs">⚡ 切换旧版批量直下面板</button>
            </div>
          </div>
          <p class="hint" style="margin-top:0">
            支持频道帖 <code>t.me/频道/123</code>、私密频道 <code>t.me/c/ID/123</code>、<strong>精准单条评论</strong> <code>?comment=456</code>（默认不扩组、不同评论互不合并）、深链 <code>tg://</code>、收藏夹 <code>tg://saved/</code>、Telegraph / Teletype。自动跳入评论区拉取真实资源与缩略图。
          </p>
          <div class="v2-form-row">
            <input id="v2InspectUrlInput" class="v2-input grow" type="text" placeholder="粘贴单条链接立即在线展开文件级可视化预览，例如 https://t.me/channel/123 或 https://t.me/channel/123?comment=555" />
            <button id="v2InspectStartBtn" type="button" class="btn primary">👁 在线解析并预览</button>
          </div>
          <div id="v2InspectErrorBox" class="v2-alert-banner danger" style="display:none;margin-top:10px;"></div>
        </div>

        <div class="v2-section-card">
          <div class="v2-section-head">
            <h3>🧲 文件拖入解析（TXT / CSV / Telegram 导出 JSON / .tgcart.json 下载方案）</h3>
          </div>
          <div id="v2FileDropzone" class="v2-dropzone" tabindex="0">
            <div style="font-size:24px;margin-bottom:6px;">📂 拖入文件到这里，或点击选择本地文件</div>
            <div style="font-size:12.5px;color:var(--tg-muted);">支持 .txt 链接清单、.csv 表格、Telegram 导出 result.json、.tgcart.json 方案、浏览器书签 .html、.url 快捷方式及二维码截图</div>
            <input id="v2FileInput" type="file" accept=".txt,.csv,.json,.html,.htm,.url,.png,.jpg,.jpeg,.webp" style="display:none" />
          </div>
          <div id="v2DroppedResultBox" style="margin-top:12px;"></div>
        </div>
      </section>

      <!-- VIEW: CHANNELS + VISUAL RANGE DOWNLOADER -->
      <section id="v2ViewChannels" class="v2-view">
        <div class="v2-section-card">
          <div class="v2-section-head">
            <h3>📺 可视化频道浏览 &amp; 📦 范围下载</h3>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              <button id="v2LoadChannelsBtn" type="button" class="btn sm primary">🔄 刷新已加入频道</button>
              <button id="v2ChannelLayoutToggleBtn" type="button" class="btn sm ghost" title="切换封面墙与紧凑列表视图">☰ 紧凑列表</button>
              <button id="v2ToggleRangePanelBtn" type="button" class="btn sm">📦 展开范围下载器</button>
            </div>
          </div>
          <div class="v2-form-row">
            <select id="v2ChannelSelect" class="v2-select grow" style="min-width:220px;">
              <option value="">-- 请先刷新已加入频道，或在右侧直接输入 @频道名 / 私有链接 --</option>
            </select>
            <input id="v2ChannelManualInput" class="v2-input" style="flex:0 1 190px;min-width:150px;" placeholder="手动输入 @频道名 或 t.me/c/..." />
            <select id="v2ChannelMediaFilter" class="v2-select">
              <option value="all">全部类型</option>
              <option value="comic">仅漫画图集</option>
              <option value="video">仅视频动漫</option>
              <option value="novel">仅小说电子书</option>
              <option value="has_comments">仅含评论区</option>
            </select>
            <select id="v2ChannelSizeFilter" class="v2-select" title="按预估体积筛选">
              <option value="all">全部体积</option>
              <option value="small">小体积 (&lt;50MB)</option>
              <option value="medium">中体积 (50~500MB)</option>
              <option value="large">大体积 (&gt;500MB)</option>
              <option value="unknown">体积未知</option>
            </select>
            <select id="v2ChannelResFilter" class="v2-select" title="按清晰度筛选">
              <option value="">全部清晰度</option>
              <option value="1080P">1080P+</option>
              <option value="4K">仅 4K</option>
            </select>
            <input id="v2ChannelDateFrom" class="v2-input" type="date" title="起始日期" />
            <input id="v2ChannelKwInput" class="v2-input" style="width:140px;" placeholder="频道内关键词" />
            <button id="v2FetchChannelPostsBtn" type="button" class="btn primary sm">浏览帖子</button>
          </div>
          <div id="v2ChannelSelBar" class="v2-alert-banner info" style="display:none;margin:6px 0 10px;">
            <span id="v2ChannelSelSummary">翻页已保留选中 0 条帖子</span>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
              <button type="button" class="btn xs primary" id="v2ChannelPreviewSelectedBtn">👁 批量预览已选</button>
              <button type="button" class="btn xs ghost" id="v2ChannelClearSelectedBtn">清空已选</button>
            </div>
          </div>

          <!-- Visual Range Builder (Entry #5) -->
          <div id="v2RangeBuilderPanel" style="display:none;margin-top:12px;padding:14px;border-radius:12px;background:var(--surface-2);border:1px solid var(--border-strong);">
            <div style="font-weight:700;margin-bottom:10px;">📦 可视化范围下载器（指定编号 / 日期 / 起止位置，先预览再入清单）</div>
            <div class="v2-form-row">
              <select id="v2RangeMode" class="v2-select">
                <option value="id">按消息编号范围</option>
                <option value="date">按发布日期范围</option>
                <option value="anchor">按锚点前后条数</option>
              </select>
              <span id="v2RangeIdInputs" style="display:inline-flex;gap:8px;align-items:center;">
                <input id="v2RangeStartId" class="v2-input" type="number" min="1" placeholder="起始编号 如 100" style="width:140px;" />
                <span>~</span>
                <input id="v2RangeEndId" class="v2-input" type="number" min="1" placeholder="结束编号 如 150" style="width:140px;" />
              </span>
              <span id="v2RangeDateInputs" style="display:none;gap:8px;align-items:center;">
                <input id="v2RangeStartDate" class="v2-input" type="date" />
                <span>~</span>
                <input id="v2RangeEndDate" class="v2-input" type="date" />
              </span>
              <span id="v2RangeAnchorInputs" style="display:none;gap:8px;align-items:center;">
                <input id="v2RangeAnchorId" class="v2-input" type="number" min="1" placeholder="锚点编号" style="width:120px;" />
                <select id="v2RangeDirection" class="v2-select">
                  <option value="before">往前取</option>
                  <option value="after">往后取</option>
                  <option value="around">前后各半</option>
                </select>
                <input id="v2RangeCount" class="v2-input" type="number" min="1" max="200" value="30" style="width:90px;" />
              </span>
              <button id="v2RunRangeFetchBtn" type="button" class="btn success sm">🔍 拉取范围内容</button>
            </div>
          </div>

          <div id="v2ChannelLoginBanner" style="display:none;"></div>
          <div id="v2ChannelStatusBar" class="hint" style="margin:8px 0 12px;">选择频道后将像逛网盘一样展示封面、评论数与预估大小；点击任意卡片即可自动跳入评论区查看真实文件。</div>
          <div id="v2ChannelGrid" class="v2-media-grid"></div>
          <div id="v2ChannelPager" style="margin-top:14px;display:none;text-align:center;">
            <button id="v2ChannelLoadMoreBtn" type="button" class="btn sm">加载更早帖子 ▾</button>
          </div>
        </div>
      </section>

      <!-- VIEW: SAVED MESSAGES -->
      <section id="v2ViewSaved" class="v2-view">
        <div class="v2-section-card">
          <div class="v2-section-head">
            <h3>⭐ 收藏夹可视化浏览（手机转发/直存 → 电脑评论跳转预览挑选）</h3>
            <div style="display:flex;gap:8px;">
              <select id="v2SavedCatFilter" class="v2-select">
                <option value="all">全部收藏</option>
                <option value="forwarded_post">转发自频道（支持评论跳转）</option>
                <option value="link">收藏链接</option>
                <option value="direct_media">直存媒体</option>
              </select>
              <button id="v2ScanSavedBtn" type="button" class="btn primary sm">🔄 同步收藏夹</button>
            </div>
          </div>
          <div id="v2SavedStatus" class="hint" style="margin-bottom:12px;">点击「同步收藏夹」读取 Saved Messages 中的转发帖子、链接与直存文件。</div>
          <div id="v2SavedGrid" class="v2-media-grid"></div>
        </div>
      </section>

      <!-- VIEW: CROSS-CHANNEL SEARCH -->
      <section id="v2ViewSearch" class="v2-view">
        <div class="v2-section-card">
          <div class="v2-section-head">
            <h3>🔍 跨频道资源搜索</h3>
            <span id="v2SearchIndexBadge" class="v2-chip info">本地索引加载中</span>
          </div>
          <div class="v2-form-row">
            <input id="v2SearchKwInput" class="v2-input grow" type="text" placeholder="输入作品名、作者或标签关键词（如：晴空物语、1080P、全彩）" />
            <input id="v2SearchChatsInput" class="v2-input" style="min-width:200px;" placeholder="限定频道（逗号分隔，留空搜全部）" />
            <select id="v2SearchMediaFilter" class="v2-select">
              <option value="all">全部类型</option>
              <option value="comic">漫画图集</option>
              <option value="video">视频动漫</option>
              <option value="novel">小说电子书</option>
              <option value="has_comments">含评论区</option>
            </select>
            <button id="v2RunSearchBtn" type="button" class="btn primary">🔍 开始搜索</button>
          </div>
          <div id="v2SearchWarnings" style="margin-bottom:10px;"></div>
          <div id="v2SearchGrid" class="v2-media-grid"></div>
        </div>
      </section>

      <!-- VIEW: SUBSCRIPTIONS (RULE-BASED AUTO FOLLOW) -->
      <section id="v2ViewSubscriptions" class="v2-view">
        <div class="v2-section-card">
          <div class="v2-section-head">
            <h3>🔔 自动追更（频道订阅 + 作品关键词/清晰度规则）</h3>
            <button id="v2CheckAllSubsBtn" type="button" class="btn primary sm">🔄 一键检查全部更新</button>
          </div>
          <div class="v2-form-row">
            <input id="v2SubChatInput" class="v2-input" style="min-width:190px;" placeholder="@频道名 或 t.me/c/..." />
            <input id="v2SubKwInput" class="v2-input grow" placeholder="追更作品关键词（逗号分隔，留空追全频道，如：晴空物语, 芙莉莲）" />
            <input id="v2SubExInput" class="v2-input" style="width:150px;" placeholder="排除词（如：生肉）" />
            <select id="v2SubResSelect" class="v2-select">
              <option value="">不限清晰度</option>
              <option value="1080P">至少 1080P</option>
              <option value="4K">仅 4K</option>
            </select>
            <select id="v2SubActionSelect" class="v2-select">
              <option value="cart">发现更新进待选清单</option>
              <option value="notify">仅提醒查看</option>
              <option value="download">自动入下载队列</option>
            </select>
            <button id="v2AddSubRuleBtn" type="button" class="btn success sm">➕ 添加追更规则</button>
          </div>
          <div id="v2SubsList" style="margin-top:12px;"></div>
          <div id="v2SubsUpdatesBox" style="margin-top:14px;"></div>
        </div>
      </section>

      <!-- VIEW: UNIFIED CART (待下载清单) -->
      <section id="v2ViewCart" class="v2-view">
        <div class="v2-cart-layout">
          <div class="v2-section-card">
            <div class="v2-section-head">
              <h3>🛒 待下载清单（统一清单锁定 · 防误下载七重保障）</h3>
              <div style="display:flex;gap:8px;flex-wrap:wrap;">
                <button id="v2CartUndoBtn" type="button" class="btn xs ghost" style="display:none" title="撤销最近一次清单改动或选择">↩ 撤销改动</button>
                <button id="v2CartCheckAllBtn" type="button" class="btn xs">全选</button>
                <button id="v2CartUncheckAllBtn" type="button" class="btn xs ghost">全不选</button>
                <button id="v2CartClearBtn" type="button" class="btn xs danger">清空清单</button>
              </div>
            </div>
            <div id="v2CartItemsList"></div>
            <div id="v2CartPlansSection" style="margin-top:18px;padding-top:14px;border-top:1px solid var(--border);">
              <div class="v2-section-head" style="margin-bottom:8px;">
                <h3 style="font-size:14px;">💾 已保存的下载方案</h3>
                <div style="display:flex;gap:6px;">
                  <button id="v2CartSavePlanBtn" type="button" class="btn xs">保存当前为方案</button>
                  <button id="v2CartExportPlanBtn" type="button" class="btn xs ghost">导出 .tgcart.json</button>
                </div>
              </div>
              <div id="v2SavedPlansList"></div>
            </div>
          </div>

          <aside class="v2-cart-summary-box">
            <h3 style="margin:0 0 12px;font-size:15.5px;">📋 清单核对汇总</h3>
            <div class="v2-stat-row"><span>已选择</span><strong id="v2CartSumWorks">0 部作品 / 0 文件</strong></div>
            <div class="v2-stat-row"><span>书中逻辑页位 / 实际网络请求</span><strong id="v2CartSumLogical">0 页位 / 0 请求</strong></div>
            <div class="v2-stat-row"><span>复用/去重文件</span><strong id="v2CartSumDups" style="color:var(--green);">0 个</strong></div>
            <div class="v2-stat-row"><span>未知大小文件</span><strong id="v2CartSumUnknown" style="color:var(--amber);">0 个</strong></div>
            <div class="v2-stat-row"><span>预计占用空间</span><strong id="v2CartSumBytes">0 B</strong></div>
            <div class="v2-stat-row"><span>目标磁盘剩余</span><strong id="v2CartSumDisk">—</strong></div>
            <div id="v2CartDedupReasons" style="display:none;margin:8px 0;font-size:11.5px;color:var(--tg-muted);"></div>
            <div class="v2-disk-bar"><div id="v2CartDiskFill" class="v2-disk-fill" style="width:0%"></div></div>
            <div id="v2CartDiskWarn" class="v2-alert-banner danger" style="display:none;margin:10px 0;"></div>
            <div id="v2CartDriftWarn" class="v2-alert-banner warn" style="display:none;margin:10px 0;"></div>

            <div style="margin:12px 0;">
              <label style="font-size:12px;color:var(--tg-muted);display:block;margin-bottom:4px;">可选单批预设方案（不改动全局设置）</label>
              <select id="v2CartBatchProfile" class="v2-select" style="width:100%;">
                <option value="">按当前全局配置</option>
                <option value="steady">弱网稳定 · 单线程串行</option>
                <option value="album">频道图集 · 原图 + CBZ</option>
                <option value="video">视频原片 · 双线程原件</option>
                <option value="novel">电子书 · 仅原件</option>
              </select>
            </div>
            <button id="v2CartCommitBtn" type="button" class="btn primary" style="width:100%;padding:11px;font-size:14.5px;font-weight:700;">
              🔒 确认锁定并开始下载
            </button>
            <p class="hint" style="margin:8px 0 0;font-size:11.5px;">
              严格仅下载已确认锁定的文件列表；下载期间评论区新增内容绝不会被擅自拉取。
            </p>
          </aside>
        </div>
      </section>

      <!-- VIEW: MISSING EPISODES (缺集补全) -->
      <section id="v2ViewMissing" class="v2-view">
        <div class="v2-section-card">
          <div class="v2-section-head">
            <h3>🗂️ 本地缺集检测与频道一键补全</h3>
            <button id="v2ScanMissingBtn" type="button" class="btn primary sm">🔄 重新扫描本地系列</button>
          </div>
          <div id="v2MissingSummary" class="hint" style="margin-bottom:12px;">自动扫描本地资源库中的连载漫画、番剧与小说，识别缺失话数和重复章节，并在来源频道自动寻源。</div>
          <div id="v2MissingList"></div>
          <div id="v2MissingCandidatesBox" style="margin-top:16px;"></div>
        </div>
      </section>
    `;

    // Reparent legacy header + banners + tabDownload + tabLibrary cleanly into v2 layout
    const legacyHeader = wrap.querySelector("header");
    const loginBanner = document.getElementById("loginBanner");
    const tabDownload = document.getElementById("tabDownload");
    const tabLibrary = document.getElementById("tabLibrary");

    main.appendChild(topbar);
    if (legacyHeader) main.appendChild(legacyHeader);
    if (loginBanner) {
      loginBanner.style.margin = "12px 22px 0";
      main.appendChild(loginBanner);
    }
    main.appendChild(content);

    // Move legacy tabDownload & tabLibrary inside v2Content so all existing DOM IDs & tests stay 100% live!
    if (tabDownload) {
      tabDownload.classList.remove("active");
      content.appendChild(tabDownload);
    }
    if (tabLibrary) {
      tabLibrary.classList.remove("active");
      content.appendChild(tabLibrary);
    }

    shell.appendChild(sidebar);
    shell.appendChild(main);
    wrap.insertBefore(shell, wrap.firstChild);

    // Add quick "可视化预览" button right inside the legacy paste card so quick-download users see it too
    const linksInput = document.getElementById("linksInput");
    if (linksInput && linksInput.parentElement) {
      const cardHead = linksInput.parentElement.querySelector(".card-head");
      if (cardHead) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn sm primary";
        btn.id = "v2LegacyQuickInspectBtn";
        btn.textContent = "👁 在线可视化预览";
        btn.addEventListener("click", () => {
          const firstLine = (linksInput.value || "").split(/\r?\n/).map((s) => s.trim()).find(Boolean);
          if (!firstLine) {
            toast("请先在下方粘贴一条 Telegram / Telegraph 链接");
            return;
          }
          openVisualInspector(firstLine);
        });
        cardHead.appendChild(btn);
      }
    }

    // Persistent Bottom Cart Bar (Collapsed by default when empty — T11!)
    const cartBar = document.createElement("div");
    cartBar.id = "v2CartBar";
    cartBar.className = "v2-cart-bar v2-cart-empty";
    cartBar.innerHTML = `
      <div class="v2-cart-bar-left">
        <span>🛒 <strong>待下载清单</strong></span>
        <span id="v2BarSummary">已选 0 部 · 查看清单</span>
        <span id="v2BarUnknown" class="v2-chip warn" style="display:none">未知大小 0 个</span>
        <span id="v2BarDisk" class="v2-chip">磁盘剩余 —</span>
      </div>
      <div class="v2-cart-bar-right">
        <button id="v2BarOpenCartBtn" type="button" class="btn sm">查看清单</button>
        <button id="v2BarQuickCommitBtn" type="button" class="btn primary sm">🔒 确认下载</button>
      </div>
    `;
    document.body.appendChild(cartBar);

    // Visual Pre-Download Inspector Modal + Lightbox
    const modal = document.createElement("div");
    modal.id = "v2InspectorModal";
    modal.className = "v2-modal-backdrop";
    modal.setAttribute("role", "dialog");
    modal.setAttribute("aria-modal", "true");
    modal.innerHTML = `
      <div class="v2-inspector-dialog">
        <div class="v2-insp-header">
          <div style="flex:1;min-width:0;">
            <input id="v2InspTitleInput" class="v2-insp-title-input" type="text" placeholder="作品标题（可修改保存名称）" />
            <div id="v2InspMetaLine" class="hint" style="margin:6px 0 0;display:flex;flex-wrap:wrap;gap:8px;align-items:center;"></div>
          </div>
          <div style="display:flex;gap:8px;align-items:center;">
            <a id="v2InspOrigLink" class="btn xs ghost" target="_blank" rel="noopener">↗ 查看原帖</a>
            <button id="v2InspCloseBtn" type="button" class="btn xs ghost">✕ 关闭</button>
          </div>
        </div>

        <div id="v2InspBody" class="v2-insp-body"></div>

        <div class="v2-insp-footer">
          <div style="display:flex;flex-direction:column;gap:4px;min-width:220px;">
            <div id="v2InspFootStats" style="font-size:13.5px;font-weight:700;color:#fff;">已选择 0 个文件 · 0 B</div>
            <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;font-size:12px;color:var(--tg-muted);">
              <span id="v2InspTargetDir">保存至 —</span>
              <select id="v2InspCategorySelect" class="v2-select" style="padding:3px 8px;font-size:12px;">
                <option value="auto">✨ 智能自动分类</option>
              </select>
            </div>
          </div>
          <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
            <button id="v2InspAddCartBtn" type="button" class="btn success">🛒 加入待下载清单</button>
            <button id="v2InspDirectDlBtn" type="button" class="btn primary">⬇ 立即下载已选文件</button>
          </div>
        </div>
      </div>
    `;
    document.body.appendChild(modal);

    const lightbox = document.createElement("div");
    lightbox.id = "v2Lightbox";
    lightbox.className = "v2-lightbox";
    lightbox.innerHTML = `
      <img id="v2LightboxImg" alt="预览大图" />
      <div id="v2LightboxMeta" style="color:#e2e8f0;font-size:13px;text-align:center;"></div>
      <button id="v2LightboxClose" type="button" class="btn sm">关闭预览 (Esc)</button>
    `;
    document.body.appendChild(lightbox);

    bindShellEvents();
  }

  /* ------------------------------------------------------------------------
     Navigation Switcher (10 Desktop Views + Seamless Legacy Tab Sync)
     ------------------------------------------------------------------------ */
  function switchV2View(viewId) {
    // T24: Read-only LAN devices are strictly restricted to local library browsing/reading
    if (isReadOnlyMode() && viewId !== "library") {
      viewId = "library";
    }
    // T11: Preserve scroll position of previous view and restore target view scroll on return
    if (typeof window !== "undefined") {
      v2State.viewScrollY[v2State.view] = window.scrollY || 0;
    }
    v2State.view = viewId;
    if (typeof document !== "undefined" && document.body) {
      document.body.classList.toggle("v2-view-home", viewId === "home");
    }

    // Highlight sidebar button
    document.querySelectorAll(".v2-nav-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.v2Nav === viewId);
    });

    // Hide all v2 views + legacy panels
    document.querySelectorAll(".v2-view").forEach((el) => el.classList.remove("active"));
    const tabDl = document.getElementById("tabDownload");
    const tabLib = document.getElementById("tabLibrary");
    if (tabDl) tabDl.classList.remove("active");
    if (tabLib) tabLib.classList.remove("active");

    if (viewId === "jobs" || viewId === "settings") {
      if (tabDl) tabDl.classList.add("active");
      const settingsPanel = document.getElementById("settingsPanel");
      if (viewId === "settings" && settingsPanel) {
        settingsPanel.open = true;
        settingsPanel.scrollIntoView({ behavior: "smooth", block: "start" });
      }
      if (typeof window.pollJobs === "function") window.pollJobs(true);
    } else if (viewId === "library") {
      if (tabLib) tabLib.classList.add("active");
      if (typeof window.switchTab === "function") {
        // Keep legacy library loader triggered cleanly
        if (typeof window.refreshLibrary === "function") window.refreshLibrary();
      }
    } else {
      const map = {
        home: "v2ViewHome",
        inspect: "v2ViewInspect",
        studio: "v2ViewStudio",
        channels: "v2ViewChannels",
        saved: "v2ViewSaved",
        search: "v2ViewSearch",
        subscriptions: "v2ViewSubscriptions",
        cart: "v2ViewCart",
        missing: "v2ViewMissing",
      };
      const panel = document.getElementById(map[viewId] || "v2ViewHome");
      if (panel) panel.classList.add("active");
    }

    // Trigger on-demand refreshes for each view
    if (viewId === "home") { refreshClipboardInbox(); refreshHomeHub(); }
    if (viewId === "studio" && window.V2Studio) window.V2Studio.loadHabitsAndAutomation();
    if (viewId === "cart") loadCart();
    if (viewId === "missing") loadMissingEpisodes();
    if (viewId === "subscriptions") loadV2Subscriptions();
    if (viewId === "channels") {
      renderChannelLoginBar(window.appStatus);
      const info = getUnifiedLoginInfo(window.appStatus);
      if (!v2State.channels.length && info.tdl.code === "logged_in") {
        loadV2Channels(true);
      }
    }
    if (typeof window !== "undefined" && typeof window.scrollTo === "function") {
      const savedY = Number(v2State.viewScrollY[viewId] || 0);
      requestAnimationFrame(() => window.scrollTo(0, savedY));
    }
  }

  /* ------------------------------------------------------------------------
     Visual Pre-Download Inspector (Open / Render / 8 Scopes / Guards)
     ------------------------------------------------------------------------ */
  async function openVisualInspector(rawUrl, opts = {}) {
    if (isReadOnlyMode()) {
      toast("当前处于局域网只读阅读模式，未开放解析或管理操作");
      return { ok: false, read_only_blocked: true };
    }
    const modal = document.getElementById("v2InspectorModal");
    const body = document.getElementById("v2InspBody");
    const titleInput = document.getElementById("v2InspTitleInput");
    const metaLine = document.getElementById("v2InspMetaLine");
    if (!modal || !body) return;

    const mySeq = ++v2State.inspector.requestSeq;
    v2State.inspector.lastFocusedTrigger = (typeof document !== "undefined" && document.activeElement) ? document.activeElement : null;
    v2State.inspector.open = true;
    v2State.inspector.editingCartId = opts.cartId || null;
    v2State.inspector.showAllFiles = false;
    v2State.inspector.showCommentClusters = false;
    v2State.inspector.showDiagDetails = false;
    v2State.inspector.mainOnlyConfirmed = false;
    v2State.inspector.selectedSequelUrls = new Set();
    v2State.inspector.reconfirmedDiff = false;
    v2State.inspector.renderLimit = 80;
    v2State.inspector.selectionUndoStack = [];
    v2State.inspector.lastClickedItemId = "";
    v2State.inspector.filterKind = "all";
    v2State.inspector.filterRes = "all";
    v2State.inspector.filterKeyword = "";
    v2State.inspector.filterMinKb = 0;
    v2State.inspector.filterMaxMb = 0;
    v2State.inspector.includeUnknownSize = true;
    v2State.inspector.hideDownloaded = false;

    modal.classList.add("open");
    if (titleInput) titleInput.value = "⏳ 正在在线解析资源与评论区...";
    if (metaLine) metaLine.innerHTML = `<span class="v2-chip info">自动跳入评论区拉取真实文件清单与缩略图...</span>`;
    body.innerHTML = `<div class="empty" style="padding:40px 16px;">⏳ 正在连接 Telegram 解析主帖、相册与评论区资源，请稍候...</div>`;

    try {
      let snap = opts.snapshot || null;
      if (!snap) {
        const res = await req("/api/inspect", {
          method: "POST",
          body: JSON.stringify({
            url: rawUrl || "",
            demo: Boolean(opts.demo),
            scope: opts.scope || undefined,
            retry_comments: Boolean(opts.retryComments),
            resume_cursor: opts.resumeCursor || undefined,
            include_cover_with_comments: v2State.inspector.includeCoverWithComments,
          }),
        });
        if (mySeq !== v2State.inspector.requestSeq) return; // Stale response guard (T14)!
        if (!res || !res.ok) {
          body.innerHTML = `
            <div class="v2-alert-banner danger">
              <span>❌ ${esc((res && res.error) || "解析失败，请检查链接、登录状态或访问权限。")}</span>
              ${res && res.not_logged_in ? `<button type="button" class="btn xs primary" onclick="launchLogin('qr')">📷 扫码登录</button>` : ""}
            </div>
          `;
          if (titleInput) titleInput.value = "解析失败";
          return;
        }
        snap = res.snapshot;
      }

      v2State.inspector.snapshot = snap;
      const initialScope = opts.scope || (snap.selection && snap.selection.scope) || snap.default_scope || "post_and_comments";
      v2State.inspector.scope = initialScope;
      const initIds = Array.isArray(opts.selectedIds) && opts.selectedIds.length
        ? opts.selectedIds
        : ((snap.selection && snap.selection.selected_item_ids) || []);
      v2State.inspector.selectedIds = new Set(initIds);
      v2State.inspector.sourceDiff = opts.sourceDiff || snap.source_diff || snap.drift || null;

      const primaryUp = snap.uploader_info && snap.uploader_info.primary_uploader;
      v2State.inspector.selectedSenders = new Set(primaryUp ? [primaryUp] : []);

      // Populate category dropdown from legacy dlCategoryOverride if available
      const catSel = document.getElementById("v2InspCategorySelect");
      const legacyCat = document.getElementById("dlCategoryOverride");
      if (catSel && legacyCat && legacyCat.options.length > 1) {
        catSel.innerHTML = legacyCat.innerHTML;
      }
      if (catSel && opts.categoryOverride) catSel.value = opts.categoryOverride;

      if (titleInput) titleInput.value = opts.customTitle || snap.title || "";
      renderInspector();
    } catch (err) {
      body.innerHTML = `<div class="v2-alert-banner danger">❌ 网络或服务异常：${esc(err && err.message ? err.message : String(err))}</div>`;
    }
  }

  function closeVisualInspector() {
    const modal = document.getElementById("v2InspectorModal");
    if (modal) modal.classList.remove("open");
    v2State.inspector.open = false;
    const prev = v2State.inspector.lastFocusedTrigger;
    v2State.inspector.lastFocusedTrigger = null;
    if (prev && typeof prev.focus === "function" && (!prev.isConnected || prev.isConnected)) {
      try { prev.focus(); } catch {}
    }
  }

  function pushSelectionUndo(insp) {
    if (!insp.selectionUndoStack) insp.selectionUndoStack = [];
    insp.selectionUndoStack.push(new Set(insp.selectedIds));
    if (insp.selectionUndoStack.length > 15) insp.selectionUndoStack.shift();
  }

  async function applyInspectorScope(newScope) {
    const insp = v2State.inspector;
    const snap = insp.snapshot;
    if (!snap) return;
    pushSelectionUndo(insp);
    const scopeSeq = ++insp.requestSeq;
    insp.scope = newScope;
    try {
      const res = await req("/api/inspect/scope", {
        method: "POST",
        body: JSON.stringify({
          snapshot_id: snap.snapshot_id,
          scope: newScope,
          selected_senders: [...insp.selectedSenders],
          include_cover_with_comments: insp.includeCoverWithComments,
          include_suspected_ads: insp.includeSuspectedAds,
        }),
      });
      if (scopeSeq !== insp.requestSeq) return; // Stale scope response guard (T14)!
      if (res && res.ok && res.selection) {
        insp.selectedIds = new Set(res.selection.selected_item_ids || []);
        snap.selection = res.selection;
      }
    } catch {
      // ignore network transient
    }
    renderInspector();
  }

  function renderInspector() {
    const insp = v2State.inspector;
    const snap = insp.snapshot;
    const body = document.getElementById("v2InspBody");
    const metaLine = document.getElementById("v2InspMetaLine");
    const origLink = document.getElementById("v2InspOrigLink");
    const footStats = document.getElementById("v2InspFootStats");
    const targetDirEl = document.getElementById("v2InspTargetDir");
    const directBtn = document.getElementById("v2InspDirectDlBtn");
    const cartBtn = document.getElementById("v2InspAddCartBtn");
    if (!snap || !body) return;

    const stats = computeInspectorStats(insp);
    const confirmSummary = buildConfirmationSummary(insp);
    const commentsUnverified = isSnapshotCommentsUnverified(snap);
    const diag = snap.scan_diagnostics || {};
    const authorName = String(snap.author_name || snap.author || "").trim();
    const sequels = Array.isArray(snap.sequels) ? snap.sequels : [];
    const sourceDiff = insp.sourceDiff || snap.source_diff || snap.drift || null;
    const diffRequiresConfirm = Boolean(sourceDiff && (sourceDiff.has_drift || sourceDiff.requires_reconfirm) && !insp.reconfirmedDiff);
    const needsMainOnlyConfirm = commentsUnverified && !insp.mainOnlyConfirmed;

    if (origLink) {
      origLink.href = snap.canonical_url && snap.canonical_url.startsWith("http") ? snap.canonical_url : "#";
      origLink.style.display = snap.canonical_url && snap.canonical_url.startsWith("http") ? "" : "none";
    }
    if (metaLine) {
      const stageScopeTone = commentsUnverified ? "warn" : "ok";
      const stageScopeText = commentsUnverified ? "范围未核实" : (snap.comment_id ? "单评论精准范围" : (snap.is_single ? "单条消息范围" : "范围已核实"));
      const stageMediaText = stats.selectedDownloadedCount > 0
        ? `已保存 ${stats.selectedDownloadedCount} · 待核验 ${Math.max(0, stats.selectedCount - stats.selectedDownloadedCount)}`
        : `已核验 0/${stats.selectedCount}`;
      metaLine.innerHTML = `
        <span class="v2-chip">来源：${esc(snap.channel_title || snap.chat)}</span>
        ${snap.is_telegraph ? `<span class="v2-chip info">作者：${esc(authorName || "未署名（空作者）")}</span>` : (authorName ? `<span class="v2-chip">作者：${esc(authorName)}</span>` : "")}
        <span class="v2-chip">发布时间：${fmtDate(snap.date)}</span>
        <span class="v2-chip">原帖 #${esc(snap.post_id)}${snap.comment_id ? ` · 评论 #${esc(snap.comment_id)}` : ""}${snap.is_single ? " · 单条(?single)" : ""}</span>
        ${snap.comment_jump_status === "ok" ? `<span class="v2-chip comment-jump">💬 ${esc(snap.comment_jump_note || "已跳入评论区")}</span>` : ""}
        ${snap.private_discussion_detected ? `<span class="v2-chip warn">🔐 私密讨论组：支持评论直链 + Telethon 双穿透</span>` : ""}
        <span class="v2-stage-pill ${stageScopeTone}">① ${esc(stageScopeText)}</span>
        <span class="v2-stage-pill info">② ${esc(stageMediaText)}</span>
        <span class="v2-stage-pill">③ 未归档</span>
        <span class="v2-chip info">🔒 快照 #${esc((snap.manifest_hash || "").slice(0, 8))}</span>
      `;
    }

    // T01–T02: First-screen unverified comments warning banner with real actions
    const unverifiedBannerHtml = commentsUnverified
      ? `
        <div class="v2-unverified-banner" id="v2UnverifiedCommentsBanner">
          <div class="v2-unverified-top">
            <div>
              <div class="v2-unverified-title">⚠ ${esc(buildUnverifiedHeadline(snap))}</div>
              <div style="font-size:12px;margin-top:3px;opacity:0.92;">
                ${insp.mainOnlyConfirmed
                  ? "✅ 您已明确确认「仅存主帖」范围；不会标记整本完成或推进完整章节游标。"
                  : "评论区尚未核实完整，系统绝不默认标为整本完成；请重试评论或明确确认仅存主帖。"}
              </div>
            </div>
            <div class="v2-unverified-actions">
              <button type="button" class="btn xs primary" id="v2RetryCommentsBtn">🔄 重试评论</button>
              <button type="button" class="btn xs" id="v2ToggleDiagBtn">${insp.showDiagDetails ? "收起原因 ▴" : "🔍 查看原因"}</button>
              <button type="button" class="btn xs ${insp.mainOnlyConfirmed ? "success" : "warn"}" id="v2ConfirmMainOnlyBtn">
                ${insp.mainOnlyConfirmed ? "✓ 已确认仅存主帖" : "📌 仅存主帖（需确认）"}
              </button>
            </div>
          </div>
          ${insp.showDiagDetails ? `
            <div class="v2-diag-box" id="v2DiagDetailsBox">
              <div style="font-weight:700;margin-bottom:4px;">📋 评论区扫描诊断证据</div>
              <div class="v2-diag-grid">
                <div class="v2-diag-kv"><span>扫描结论</span><strong>${esc(snap.comment_scan_status || diag.status || snap.comment_jump_status || "unverified")}</strong></div>
                <div class="v2-diag-kv"><span>停止原因</span><strong>${esc(diag.stop_reason || diag.reason_detail || snap.comment_jump_note || "讨论组跳转失败或未完成")}</strong></div>
                <div class="v2-diag-kv"><span>预期回复 / 实扫消息</span><strong>${Number(snap.expected_replies || diag.expected_replies || 0)} 条预期 / 已扫 ${Number(snap.total_comments_scanned || diag.dedup_msg_count || 0)} 条</strong></div>
                <div class="v2-diag-kv"><span>媒体候选数</span><strong>${Number(diag.media_candidates != null ? diag.media_candidates : (snap.items || []).filter((x) => x.origin === "comment").length)} 项</strong></div>
                <div class="v2-diag-kv"><span>是否有下一页 / 恢复游标</span><strong>${diag.has_next ? "有下一页" : "无/未知"} · ${esc(diag.last_cursor || "无")}</strong></div>
                <div class="v2-diag-kv"><span>来源群 / 讨论组 ID</span><strong>${esc(snap.source_chat_id_str || snap.source_chat_id || "—")} / ${esc(snap.discussion_chat_id_str || snap.discussion_chat_id || "—")}</strong></div>
              </div>
              ${diag.reason_detail ? `<div style="margin-top:6px;color:var(--text-soft);">详情：${esc(diag.reason_detail)}</div>` : ""}
            </div>
          ` : ""}
        </div>
      `
      : "";

    // T01 / Story: Exact Confirmation Summary Card ("正文 120 页 · 已有 1 页 · 本次取 119 页")
    const confirmCardHtml = `
      <div class="v2-confirm-card" id="v2ConfirmSummaryCard">
        <div>
          <div class="v2-confirm-main" id="v2ConfirmSummaryText">${esc(confirmSummary.text)}</div>
          <div class="v2-confirm-sub">
            <span>本次预计下载：<strong>${fmtBytes(confirmSummary.selectedBytes)}</strong></span>
            <span>未知大小：<strong>${confirmSummary.unknownCount} 项</strong></span>
            ${confirmSummary.coverCount > 0 ? `<span>含封面 ${confirmSummary.coverCount} 张</span>` : `<span>封面另存：关闭</span>`}
            ${stats.selectedDownloadedCount > 0 ? `<span class="v2-chip done">本地可复用 ${stats.selectedDownloadedCount} 项</span>` : ""}
          </div>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
          ${(insp.selectionUndoStack || []).length ? `<button type="button" class="btn xs ghost" id="v2ConfirmUndoSelBtn">↩ 撤销选择</button>` : ""}
          <label style="font-size:12px;display:inline-flex;align-items:center;gap:5px;cursor:pointer;">
            <input type="checkbox" id="v2ToggleIncludeCover" ${insp.includeCoverWithComments ? "checked" : ""} /> 封面单独另存
          </label>
        </div>
      </div>
    `;

    // T04: Source Diff Alert (added/removed/replaced) requiring re-confirmation
    const sourceDiffHtml = sourceDiff && (sourceDiff.has_drift || sourceDiff.added_count || sourceDiff.removed_locked_count || sourceDiff.changed_locked_count)
      ? `
        <div class="v2-diff-box" id="v2SourceDiffBox">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <strong>⚠ 源内容差异提醒：${esc(sourceDiff.summary || "检测到新增/删除/替换，请复核后再确认")}</strong>
            ${diffRequiresConfirm ? `<button type="button" class="btn xs primary" id="v2ReconfirmDiffBtn">✓ 已核对差异，确认当前勾选</button>` : `<span class="v2-chip done">已复核差异</span>`}
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;font-size:12px;">
            <span class="v2-chip info">新增 ${Number(sourceDiff.added_count || 0)} 项（未自动勾选）</span>
            <span class="v2-chip danger">删除 ${Number(sourceDiff.removed_locked_count || 0)} 项</span>
            <span class="v2-chip warn">替换/变化 ${Number(sourceDiff.changed_locked_count || 0)} 项</span>
          </div>
          ${(sourceDiff.changed_locked || []).length ? `
            <div class="v2-diff-list">
              ${(sourceDiff.changed_locked || []).slice(0, 10).map((c) => `
                <div class="v2-diff-row">
                  <span class="v2-chip warn">替换</span>
                  <span>${esc(c.old_filename || c.item_id)} → ${esc(c.new_filename || c.item_id)}</span>
                  <span style="color:var(--tg-muted);">(${fmtBytes(c.old_size || 0)} → ${fmtBytes(c.new_size || 0)})</span>
                </div>
              `).join("")}
            </div>
          ` : ""}
        </div>
      `
      : "";

    // T04: Separate Telegraph Sequels Section (unchecked by default, showing recursion depth/scope)
    const sequelsHtml = sequels.length
      ? `
        <div class="v2-sequels-box" id="v2SequelsSection">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <strong style="font-size:13px;">📚 发现外链续篇（${sequels.length} 篇 · 默认全部不勾选，绝不悄悄追抓）</strong>
            <span class="v2-chip info">递归上限：深度 ${Number(snap.sequel_max_depth || 1)} · 仅元数据核查</span>
          </div>
          ${sequels.map((sq, idx) => {
            const sqUrl = String(sq.url || "");
            const checked = insp.selectedSequelUrls && insp.selectedSequelUrls.has(sqUrl);
            return `
              <div class="v2-sequel-row">
                <label style="display:flex;align-items:center;gap:8px;cursor:pointer;flex:1;min-width:0;">
                  <input type="checkbox" data-v2-sequel-check="${esc(sqUrl)}" ${checked ? "checked" : ""} />
                  <div style="min-width:0;">
                    <div style="font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(sq.title || `续篇 #${idx + 1}`)}</div>
                    <div style="font-size:11px;color:var(--tg-muted);word-break:break-all;">${esc(sqUrl)} · 深度 ${Number(sq.depth || 1)}/${Number(sq.max_depth || snap.sequel_max_depth || 1)}${sq.cycle_skipped ? " · 防环已截断" : ""}</div>
                  </div>
                </label>
                <button type="button" class="btn xs ghost" data-v2-sequel-preview="${esc(sqUrl)}">单独预览</button>
              </div>
            `;
          }).join("")}
        </div>
      `
      : "";

    const previewItems = (snap.items || []).slice(0, 12);
    const thumbStripHtml = previewItems.length
      ? `
        <div>
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
            <strong style="font-size:13px;">🖼 内容快速可视化预览（点击缩略图放大核对）</strong>
            <span class="hint" style="margin:0;">共发现 ${snap.total_items} 个文件 · 缩略图零流量即时呈现</span>
          </div>
          <div class="v2-thumb-strip">
            ${previewItems.map((it, idx) => {
              const imgSrc = it.thumb_url || it.hd_thumb_url || "";
              const checked = insp.selectedIds.has(it.item_id);
              const isCover = isItemSafeCover(it, idx, snap);
              const kindBadge = it.kind === "video" ? "视频" : it.kind === "novel" ? "小说" : it.kind === "archive" ? "压缩包" : it.kind === "telegraph" ? "外链" : "";
              const captionText = isCover ? "封面" : (kindBadge ? `[${kindBadge}] ${it.filename}` : it.filename);
              return `
                <div class="v2-thumb-tile${checked ? " selected" : ""}" data-v2-lb-item="${esc(it.item_id)}">
                  ${imgSrc
                    ? `<img src="${esc(imgSrc)}" loading="lazy" alt="${esc(it.filename)}" onerror="this.style.display='none'" />`
                    : `<div style="height:132px;display:flex;align-items:center;justify-content:center;font-size:26px;">${it.kind === "video" ? "🎬" : it.kind === "novel" ? "📖" : it.kind === "archive" ? "📦" : "🖼"}</div>`}
                  <div class="v2-thumb-caption">${esc(captionText)}</div>
                </div>
              `;
            }).join("")}
            ${(snap.items || []).length > 12 ? `
              <div class="v2-thumb-tile" id="v2ThumbShowAllTile" style="display:flex;align-items:center;justify-content:center;text-align:center;padding:12px;font-size:12.5px;color:var(--sky);">
                查看更多<br/>+${snap.items.length - 12} 个文件
              </div>
            ` : ""}
          </div>
        </div>
      `
      : "";

    // T03 / Safety Guard #3: Single-comment exact target banner + explicit expand buttons (album OR full post)
    const singleCommentBannerHtml = snap.comment_id
      ? `
        <div class="v2-alert-banner info" id="v2SingleCommentBanner">
          <span>💬 ${esc((snap.comment_album_hint && snap.comment_album_hint.message) || `已按单评论精准模式仅选中评论 #${snap.comment_id}（不自动扩组或并入整帖）。`)}</span>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            ${snap.comment_album_hint ? `
              <button type="button" class="btn xs primary" id="v2ExpandCommentAlbumBtn">
                扩展为同组相册（${snap.comment_album_hint.album_count} 个 · ${fmtBytes(snap.comment_album_hint.album_bytes)}）
              </button>
            ` : ""}
            <button type="button" class="btn xs" id="v2ExpandFullPostBtn">扩展为整帖（主帖 + 全部评论）</button>
          </div>
        </div>
      `
      : (snap.comment_album_hint
        ? `
          <div class="v2-alert-banner info">
            <span>💬 ${esc(snap.comment_album_hint.message)}</span>
            <button type="button" class="btn xs primary" id="v2ExpandCommentAlbumBtn">
              扩展为整组相册（${snap.comment_album_hint.album_count} 个 · ${fmtBytes(snap.comment_album_hint.album_bytes)}）
            </button>
          </div>
        `
        : "");

    const warningsHtml = (snap.warnings || []).map((w) => `<div class="v2-alert-banner warn">⚠ ${esc(w)}</div>`).join("");

    // 8 Independent Download Scopes (Section 3)
    const scopesHtml = `
      <div>
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
          <strong style="font-size:13px;">🎯 下载范围（8 种独立模式 · 不擅自扩大范围）</strong>
          <span class="hint" style="margin:0;">${esc((snap.selection && snap.selection.scope_note) || "")}</span>
        </div>
        <div class="v2-scope-grid">
          ${(snap.available_scopes || []).map((sc) => `
            <label class="v2-scope-pill${insp.scope === sc.id ? " active" : ""}">
              <input type="radio" name="v2ScopeRadio" value="${esc(sc.id)}" ${insp.scope === sc.id ? "checked" : ""} />
              <span>${esc(sc.label)}</span>
            </label>
          `).join("")}
        </div>
        ${insp.scope === "by_sender" && snap.uploader_info && (snap.uploader_info.sender_stats || []).length ? `
          <div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:8px;">
            ${snap.uploader_info.sender_stats.map((st) => `
              <button type="button" class="btn xs ${insp.selectedSenders.has(st.sender_key) ? "primary" : "ghost"}" data-v2-sender-toggle="${esc(st.sender_key)}">
                ${st.is_primary ? "⭐ " : ""}${esc(st.sender_label)} (${st.count}项 · ${fmtBytes(st.size_bytes)})
              </button>
            `).join("")}
          </div>
        ` : ""}
      </div>
    `;

    // Semantic Smart Groups (Section 2 mockup!)
    const groupsHtml = `
      <div>
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;flex-wrap:wrap;gap:8px;">
          <strong style="font-size:13px;">📦 已发现 ${snap.total_items} 个文件（按智能分组一键勾选）</strong>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <button type="button" class="btn xs" id="v2InspToggleClustersBtn">
              💬 评论区分组视图 (${(snap.comment_clusters || []).length} 组)
            </button>
            <button type="button" class="btn xs" id="v2InspToggleFilesBtn">
              ${insp.showAllFiles ? "收起全部文件 ▴" : `展开全部文件 (${snap.total_items}) ▾`}
            </button>
          </div>
        </div>
        ${(snap.groups || []).map((g) => {
          const gSelected = g.item_ids.filter((id) => insp.selectedIds.has(id)).length;
          const allChecked = gSelected === g.item_ids.length && g.item_ids.length > 0;
          const partial = gSelected > 0 && gSelected < g.item_ids.length;
          return `
            <div class="v2-group-row" data-v2-group-toggle="${esc(g.key)}">
              <input type="checkbox" ${allChecked ? "checked" : ""} data-partial="${partial ? "1" : "0"}" />
              <div>
                <strong>${esc(g.label)}</strong>
                ${partial ? `<span class="v2-chip info" style="margin-left:6px;">已选 ${gSelected}/${g.count}</span>` : ""}
                ${g.already_downloaded_count ? `<span class="v2-chip done" style="margin-left:6px;">已下 ${g.already_downloaded_count}</span>` : ""}
                ${g.suspected_ad_count ? `<span class="v2-chip warn" style="margin-left:6px;">疑似推广 ${g.suspected_ad_count}</span>` : ""}
              </div>
              <span style="color:var(--text-soft);font-size:12.5px;">${g.count} 项</span>
              <span style="color:var(--tg-muted);font-size:12.5px;min-width:86px;text-align:right;">
                ${g.size_bytes > 0 ? fmtBytes(g.size_bytes) : ""}${g.unknown_size_count ? (g.size_bytes > 0 ? " + " : "") + `未知${g.unknown_size_count}项` : ""}
              </span>
            </div>
          `;
        }).join("")}
      </div>
    `;

    // Comment Cluster View (by Uploader / Album / Burst)
    const clustersHtml = insp.showCommentClusters && (snap.comment_clusters || []).length
      ? `
        <div style="padding:12px;border-radius:12px;background:rgba(15,23,42,0.45);border:1px solid var(--border);">
          <strong style="font-size:13px;display:block;margin-bottom:8px;">💬 评论区相册与发布者分组（勾选任意一组即同步精确文件）</strong>
          ${snap.comment_clusters.map((cl) => {
            const cSel = cl.item_ids.filter((id) => insp.selectedIds.has(id)).length;
            const cAll = cSel === cl.item_ids.length && cl.item_ids.length > 0;
            return `
              <div class="v2-cluster-card">
                <label style="display:flex;align-items:center;gap:10px;cursor:pointer;flex:1;">
                  <input type="checkbox" data-v2-cluster-toggle="${esc(cl.cluster_id)}" ${cAll ? "checked" : ""} />
                  <div>
                    <div style="font-weight:600;font-size:13px;">
                      ${cl.is_main_uploader ? "⭐ " : ""}${esc(cl.sender_label)}
                      ${cl.is_album ? `<span class="v2-chip info">相册 ${cl.count} 项</span>` : `<span class="v2-chip">${cl.count} 项</span>`}
                      ${cl.suspected_ad_count ? `<span class="v2-chip warn">含疑似推广</span>` : ""}
                    </div>
                    <div class="hint" style="margin:2px 0 0;">评论消息 #${cl.start_msg_id}${cl.end_msg_id !== cl.start_msg_id ? ` ~ #${cl.end_msg_id}` : ""} · ${fmtDate(cl.date)} · ${fmtBytes(cl.size_bytes)}</div>
                  </div>
                </label>
                <span class="v2-chip">已选 ${cSel}/${cl.count}</span>
              </div>
            `;
          }).join("")}
        </div>
      `
      : "";

    // Safety Guard #5: Hidden Selected Items Banner!
    const hiddenBannerHtml = stats.hiddenSelectedCount > 0
      ? `
        <div class="v2-alert-banner warn" id="v2HiddenSelectedBanner">
          <span>⚠ <strong>隐藏项提醒（防护 #5）</strong>：当前筛选条件隐藏了 <strong>${stats.hiddenSelectedCount}</strong> 个已勾选文件（它们仍包含在本次下载中）。</span>
          <div style="display:flex;gap:6px;">
            <button type="button" class="btn xs" id="v2ResetFiltersBtn">显示全部已选</button>
            <button type="button" class="btn xs danger" id="v2KeepVisibleOnlyBtn">仅保留当前可见已选</button>
          </div>
        </div>
      `
      : "";

    // T13: File table uses persistent filter shell + incremental rows/summary update so filter input NEVER loses focus, cursor, or IME!
    const buildFileTableRowsHtml = (visItems, renItems) => {
      const hasMore = visItems.length > renItems.length;
      const tbodyHtml = renItems.map((it) => `
        <tr>
          <td><input type="checkbox" data-v2-file-check="${esc(it.item_id)}" ${insp.selectedIds.has(it.item_id) ? "checked" : ""} /></td>
          <td>
            ${it.thumb_url || it.hd_thumb_url
              ? `<img class="v2-file-mini-thumb" src="${esc(it.thumb_url || it.hd_thumb_url)}" data-v2-lb-item="${esc(it.item_id)}" loading="lazy" alt="" onerror="this.style.display='none'" />`
              : `<span>${it.kind === "video" ? "🎬" : it.kind === "archive" ? "📦" : "📄"}</span>`}
          </td>
          <td>
            <div style="font-weight:600;color:var(--text);">${esc(it.filename)}</div>
            <div style="font-size:11px;color:var(--tg-muted);">${it.origin === "main_post" ? "主帖" : it.origin === "telegraph" ? "外链" : "评论区"} #${it.msg_id || "—"} · ${esc(it.group_label)}</div>
          </td>
          <td>
            ${it.width && it.height ? `${it.width}×${it.height}` : ""}
            ${it.resolution_label ? `<span class="v2-chip info">${esc(it.resolution_label)}</span>` : ""}
            ${it.duration_sec ? `<div style="font-size:11px;color:var(--tg-muted);">⏱ ${fmtDuration(it.duration_sec)}</div>` : ""}
          </td>
          <td>${it.size_known ? fmtBytes(it.size_bytes) : `<span class="v2-chip warn">未知大小</span>`}</td>
          <td style="font-size:12px;">${it.is_main_uploader ? "⭐ " : ""}${esc(it.sender_label)}</td>
          <td>
            ${it.already_downloaded ? `<span class="v2-chip done" title="${esc(it.dedup_reason || (it.existing_comic_title ? `已在《${it.existing_comic_title}》下载` : "本地已核验可复用"))}">已下载${it.dedup_reason ? " · 复用" : ""}</span>` : ""}
            ${it.duplicate_in_post ? `<span class="v2-chip warn" title="${esc(it.dedup_reason || "本帖内容重复")}">本帖重复</span>` : ""}
            ${it.suspected_ad ? `<span class="v2-chip danger" title="${esc((it.ad_reasons || []).join("；"))}">疑似推广</span>` : ""}
            ${!it.already_downloaded && !it.duplicate_in_post && !it.suspected_ad ? `<span class="v2-chip">新文件</span>` : ""}
            ${it.dedup_reason ? `<div style="font-size:10.5px;color:var(--tg-muted);margin-top:2px;">${esc(it.dedup_reason)}</div>` : ""}
          </td>
        </tr>
      `).join("") || `<tr><td colspan="7" style="text-align:center;color:var(--tg-muted);padding:20px;">当前筛选条件下无匹配文件</td></tr>`;
      const pagerHtml = hasMore ? `
        <div style="display:flex;gap:8px;justify-content:center;padding:10px;">
          <button type="button" class="btn xs primary" id="v2FltLoadMoreRowsBtn">分批加载更多 (+120，剩余 ${visItems.length - renItems.length} 项)</button>
          <button type="button" class="btn xs ghost" id="v2FltShowAllRowsBtn">展开全部 ${visItems.length} 项</button>
        </div>
      ` : "";
      return { tbodyHtml, pagerHtml };
    };

    const visibleItems = getFilteredInspectorItems(insp);
    const batchLimit = Math.max(40, Number(insp.renderLimit || 80));
    const renderedItems = visibleItems.slice(0, batchLimit);
    const { tbodyHtml: initTbodyHtml, pagerHtml: initPagerHtml } = buildFileTableRowsHtml(visibleItems, renderedItems);
    const filesTableHtml = insp.showAllFiles
      ? `
        <div id="v2FilesTableSection" style="border:1px solid var(--border);border-radius:12px;padding:12px;background:rgba(15,23,42,0.35);">
          <div class="v2-insp-filters">
            <select id="v2FltKind" class="v2-select">
              <option value="all" ${insp.filterKind === "all" ? "selected" : ""}>全部类型</option>
              <option value="image" ${insp.filterKind === "image" ? "selected" : ""}>仅图片</option>
              <option value="video" ${insp.filterKind === "video" ? "selected" : ""}>仅视频</option>
              <option value="novel" ${insp.filterKind === "novel" ? "selected" : ""}>仅小说</option>
              <option value="archive" ${insp.filterKind === "archive" ? "selected" : ""}>仅压缩包</option>
              <option value="telegraph" ${insp.filterKind === "telegraph" ? "selected" : ""}>仅外链</option>
            </select>
            <select id="v2FltRes" class="v2-select">
              <option value="all" ${insp.filterRes === "all" ? "selected" : ""}>全部清晰度</option>
              <option value="原图" ${insp.filterRes === "原图" ? "selected" : ""}>仅原图</option>
              <option value="1080P+" ${insp.filterRes === "1080P+" ? "selected" : ""}>1080P 及以上</option>
              <option value="4K" ${insp.filterRes === "4K" ? "selected" : ""}>仅 4K</option>
            </select>
            <input id="v2FltMinKb" class="v2-input" type="number" min="0" value="${insp.filterMinKb || ""}" placeholder="最小 KB" style="width:86px;" />
            <input id="v2FltMaxMb" class="v2-input" type="number" min="0" value="${insp.filterMaxMb || ""}" placeholder="最大 MB" style="width:86px;" />
            <input id="v2FltKw" class="v2-input grow" value="${esc(insp.filterKeyword)}" placeholder="筛选文件名/文案/发布者（不丢焦点）" style="min-width:140px;" />
            <label style="font-size:12px;display:inline-flex;align-items:center;gap:4px;white-space:nowrap;">
              <input id="v2FltHideDl" type="checkbox" ${insp.hideDownloaded ? "checked" : ""} /> 隐藏已下
            </label>
            <label style="font-size:12px;display:inline-flex;align-items:center;gap:4px;white-space:nowrap;">
              <input id="v2FltIncUnk" type="checkbox" ${insp.includeUnknownSize ? "checked" : ""} /> 含未知大小
            </label>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:8px;font-size:12px;">
            <button type="button" class="btn xs" id="v2FltSelectAllVisBtn">全选筛选结果 (${visibleItems.length})</button>
            <button type="button" class="btn xs ghost" id="v2FltClearSelBtn">清空已选</button>
            <button type="button" class="btn xs ghost" id="v2FltUndoSelBtn" ${(insp.selectionUndoStack || []).length ? "" : "disabled"}>↩ 撤销本轮勾选</button>
            <span id="v2FltScopeSummary" style="color:var(--tg-muted);margin-left:auto;">已渲染 ${renderedItems.length} / 筛选集 ${visibleItems.length} / 隐藏已选 ${stats.hiddenSelectedCount} 项</span>
          </div>
          <div id="v2HiddenBannerSlot">${hiddenBannerHtml}</div>
          <div class="v2-file-table-wrap" id="v2FileTableWrap">
            <table class="v2-file-table">
              <thead>
                <tr>
                  <th style="width:28px;" title="全选当前筛选结果"><input type="checkbox" id="v2FltToggleVisibleAll" /></th>
                  <th style="width:48px;">预览</th>
                  <th>文件名 / 来源位置</th>
                  <th>规格 / 时长</th>
                  <th>大小</th>
                  <th>发布者</th>
                  <th>智能状态</th>
                </tr>
              </thead>
              <tbody id="v2FileTableBody">${initTbodyHtml}</tbody>
            </table>
            <div id="v2FileTablePager">${initPagerHtml}</div>
          </div>
        </div>
      `
      : hiddenBannerHtml;

    body.innerHTML = unverifiedBannerHtml + confirmCardHtml + sourceDiffHtml + singleCommentBannerHtml + thumbStripHtml + warningsHtml + scopesHtml + groupsHtml + sequelsHtml + clustersHtml + filesTableHtml;

    // Helper: update ONLY result rows, hidden banner, counters & footer WITHOUT recreating filter inputs!
    function updateInspectorFooterAndSummary() {
      const stNow = computeInspectorStats(insp);
      const cfNow = buildConfirmationSummary(insp);
      const confirmTxtEl = document.getElementById("v2ConfirmSummaryText");
      if (confirmTxtEl) confirmTxtEl.textContent = cfNow.text;
      if (footStats) {
        footStats.innerHTML =
          `${esc(cfNow.text)} · ${fmtBytes(cfNow.selectedBytes)}` +
          (cfNow.unknownCount ? ` <span class="v2-chip warn">未知大小 ${cfNow.unknownCount} 个</span>` : "") +
          (stNow.hiddenSelectedCount ? ` <span class="v2-chip warn">含隐藏 ${stNow.hiddenSelectedCount} 个</span>` : "") +
          (needsMainOnlyConfirm ? ` <span class="v2-chip warn">评论区未核实 · 请先重试或确认仅存主帖</span>` : "") +
          (diffRequiresConfirm ? ` <span class="v2-chip danger">原帖已变化 · 请先确认差异</span>` : "");
      }
      const blocked = stNow.selectedCount <= 0 || needsMainOnlyConfirm || diffRequiresConfirm;
      if (directBtn) {
        directBtn.disabled = blocked;
        directBtn.textContent = needsMainOnlyConfirm
          ? "⚠ 请先重试评论或确认仅存主帖"
          : (diffRequiresConfirm
            ? "⚠ 请先复核源内容差异"
            : (insp.mainOnlyConfirmed ? `📌 仅存主帖（${stNow.selectedCount} 项）` : `⬇ 下载这 ${stNow.selectedCount} 个文件`));
      }
      if (cartBtn) {
        cartBtn.disabled = blocked;
        cartBtn.textContent = insp.editingCartId ? "💾 更新待下载条目" : (insp.mainOnlyConfirmed ? "🛒 仅存主帖加入清单" : "🛒 加入待下载清单");
      }
      const undoBtnNow = document.getElementById("v2FltUndoSelBtn");
      if (undoBtnNow) undoBtnNow.disabled = !(insp.selectionUndoStack && insp.selectionUndoStack.length);
      return stNow;
    }

    function bindFileRowHandlers(visItems) {
      const tbody = document.getElementById("v2FileTableBody");
      if (!tbody) return;
      tbody.querySelectorAll("[data-v2-file-check]").forEach((cb) => {
        cb.addEventListener("click", (ev) => {
          const iid = cb.dataset.v2FileCheck;
          pushSelectionUndo(insp);
          if (ev.shiftKey && insp.lastClickedItemId) {
            const ids = visItems.map((x) => x.item_id);
            const a = ids.indexOf(insp.lastClickedItemId);
            const b = ids.indexOf(iid);
            if (a >= 0 && b >= 0) {
              const [lo, hi] = a <= b ? [a, b] : [b, a];
              for (let idx = lo; idx <= hi; idx++) {
                if (cb.checked) insp.selectedIds.add(ids[idx]);
                else insp.selectedIds.delete(ids[idx]);
              }
            }
          } else {
            if (cb.checked) insp.selectedIds.add(iid);
            else insp.selectedIds.delete(iid);
          }
          insp.lastClickedItemId = iid;
          insp.scope = "custom_files";
          refreshFileTableResultsOnly();
        });
      });
      tbody.querySelectorAll("[data-v2-lb-item]").forEach((el) => {
        el.addEventListener("click", () => {
          const it = (snap.items || []).find((x) => x.item_id === el.dataset.v2LbItem);
          if (!it) return;
          const src = it.hd_thumb_url || it.thumb_url;
          if (!src) return toast("该文件暂无可预览缩略图");
          openLightbox(src, `${it.filename} · ${it.width && it.height ? `${it.width}×${it.height} · ` : ""}${it.size_known ? fmtBytes(it.size_bytes) : "未知大小"} · ${it.sender_label}`);
        });
      });
      document.getElementById("v2FltLoadMoreRowsBtn")?.addEventListener("click", () => {
        insp.renderLimit = (insp.renderLimit || 80) + 120;
        refreshFileTableResultsOnly();
      });
      document.getElementById("v2FltShowAllRowsBtn")?.addEventListener("click", () => {
        insp.renderLimit = Math.max(visItems.length, 2000);
        refreshFileTableResultsOnly();
      });
    }

    function bindHiddenBannerHandlers() {
      const resetFltBtn = document.getElementById("v2ResetFiltersBtn");
      if (resetFltBtn) {
        resetFltBtn.addEventListener("click", () => {
          insp.filterKind = "all";
          insp.filterRes = "all";
          insp.filterKeyword = "";
          insp.filterMinKb = 0;
          insp.filterMaxMb = 0;
          insp.includeUnknownSize = true;
          insp.hideDownloaded = false;
          const syncVal = (id, v) => { const e = document.getElementById(id); if (e) e.value = v; };
          const syncChk = (id, v) => { const e = document.getElementById(id); if (e) e.checked = v; };
          syncVal("v2FltKind", "all");
          syncVal("v2FltRes", "all");
          syncVal("v2FltKw", "");
          syncVal("v2FltMinKb", "");
          syncVal("v2FltMaxMb", "");
          syncChk("v2FltIncUnk", true);
          syncChk("v2FltHideDl", false);
          refreshFileTableResultsOnly();
        });
      }
      const keepVisBtn = document.getElementById("v2KeepVisibleOnlyBtn");
      if (keepVisBtn) {
        keepVisBtn.addEventListener("click", () => {
          pushSelectionUndo(insp);
          const visSet = new Set(getFilteredInspectorItems(insp).map((x) => x.item_id));
          for (const id of [...insp.selectedIds]) {
            if (!visSet.has(id)) insp.selectedIds.delete(id);
          }
          insp.scope = "custom_files";
          refreshFileTableResultsOnly();
        });
      }
    }

    function refreshFileTableResultsOnly() {
      const wrapEl = document.getElementById("v2FileTableWrap");
      const savedScrollTop = wrapEl ? wrapEl.scrollTop : 0;
      const visNow = getFilteredInspectorItems(insp);
      const limNow = Math.max(40, Number(insp.renderLimit || 80));
      const renNow = visNow.slice(0, limNow);
      const { tbodyHtml, pagerHtml } = buildFileTableRowsHtml(visNow, renNow);
      const tbody = document.getElementById("v2FileTableBody");
      const pagerEl = document.getElementById("v2FileTablePager");
      if (tbody) tbody.innerHTML = tbodyHtml;
      if (pagerEl) pagerEl.innerHTML = pagerHtml;
      const stNow = updateInspectorFooterAndSummary();
      const selAllBtn = document.getElementById("v2FltSelectAllVisBtn");
      if (selAllBtn) selAllBtn.textContent = `全选筛选结果 (${visNow.length})`;
      const scopeSum = document.getElementById("v2FltScopeSummary");
      if (scopeSum) scopeSum.textContent = `已渲染 ${renNow.length} / 筛选集 ${visNow.length} / 隐藏已选 ${stNow.hiddenSelectedCount} 项`;
      const fltVisAllEl = document.getElementById("v2FltToggleVisibleAll");
      if (fltVisAllEl) {
        fltVisAllEl.checked = visNow.length > 0 && visNow.every((it) => insp.selectedIds.has(it.item_id));
      }
      const hiddenSlot = document.getElementById("v2HiddenBannerSlot");
      if (hiddenSlot) {
        hiddenSlot.innerHTML = stNow.hiddenSelectedCount > 0
          ? `
            <div class="v2-alert-banner warn" id="v2HiddenSelectedBanner">
              <span>⚠ <strong>隐藏项提醒（防护 #5）</strong>：当前筛选条件隐藏了 <strong>${stNow.hiddenSelectedCount}</strong> 个已勾选文件（它们仍包含在本次下载中）。</span>
              <div style="display:flex;gap:6px;">
                <button type="button" class="btn xs" id="v2ResetFiltersBtn">显示全部已选</button>
                <button type="button" class="btn xs danger" id="v2KeepVisibleOnlyBtn">仅保留当前可见已选</button>
              </div>
            </div>
          `
          : "";
        bindHiddenBannerHandlers();
      }
      bindFileRowHandlers(visNow);
      if (wrapEl) wrapEl.scrollTop = savedScrollTop;
    }

    // Bind T01–T04 P0 interactive controls inside body
    document.getElementById("v2RetryCommentsBtn")?.addEventListener("click", () => {
      openVisualInspector(snap.raw_url || snap.canonical_url, {
        retryComments: true,
        resumeCursor: diag.last_cursor || undefined,
        scope: insp.scope,
        cartId: insp.editingCartId,
      });
    });
    document.getElementById("v2ToggleDiagBtn")?.addEventListener("click", () => {
      insp.showDiagDetails = !insp.showDiagDetails;
      renderInspector();
    });
    document.getElementById("v2ConfirmMainOnlyBtn")?.addEventListener("click", () => {
      const ok = insp.mainOnlyConfirmed
        ? true
        : (typeof window !== "undefined" && typeof window.confirm === "function"
          ? window.confirm("确认仅存主帖范围？\n\n本次仅下载主帖已找到的文件，不会将本作品标记为整本完成，也不会推进追更游标。")
          : true);
      if (!ok) return;
      insp.mainOnlyConfirmed = !insp.mainOnlyConfirmed;
      if (insp.mainOnlyConfirmed) {
        insp.scope = "main_only";
      }
      renderInspector();
    });
    document.getElementById("v2ConfirmUndoSelBtn")?.addEventListener("click", () => {
      if (insp.selectionUndoStack && insp.selectionUndoStack.length) {
        insp.selectedIds = insp.selectionUndoStack.pop();
        renderInspector();
      }
    });
    document.getElementById("v2ToggleIncludeCover")?.addEventListener("change", (ev) => {
      insp.includeCoverWithComments = Boolean(ev.currentTarget.checked);
      applyInspectorScope(insp.scope);
    });
    document.getElementById("v2ReconfirmDiffBtn")?.addEventListener("click", () => {
      insp.reconfirmedDiff = true;
      renderInspector();
    });
    body.querySelectorAll("[data-v2-sequel-check]").forEach((cb) => {
      cb.addEventListener("change", () => {
        const u = cb.dataset.v2SequelCheck;
        if (!insp.selectedSequelUrls) insp.selectedSequelUrls = new Set();
        if (cb.checked) insp.selectedSequelUrls.add(u);
        else insp.selectedSequelUrls.delete(u);
      });
    });
    body.querySelectorAll("[data-v2-sequel-preview]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const u = btn.dataset.v2SequelPreview;
        if (u) openVisualInspector(u);
      });
    });
    document.getElementById("v2ExpandFullPostBtn")?.addEventListener("click", () => applyInspectorScope("post_and_comments"));

    // Bind interactive controls inside body
    body.querySelectorAll("input[name='v2ScopeRadio']").forEach((radio) => {
      radio.addEventListener("change", () => applyInspectorScope(radio.value));
    });
    body.querySelectorAll("[data-v2-sender-toggle]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sk = btn.dataset.v2SenderToggle;
        if (insp.selectedSenders.has(sk)) insp.selectedSenders.delete(sk);
        else insp.selectedSenders.add(sk);
        applyInspectorScope("by_sender");
      });
    });
    body.querySelectorAll("[data-v2-group-toggle]").forEach((row) => {
      row.addEventListener("click", (ev) => {
        const gkey = row.dataset.v2GroupToggle;
        const grp = (snap.groups || []).find((g) => g.key === gkey);
        if (!grp) return;
        pushSelectionUndo(insp);
        const allChecked = grp.item_ids.every((id) => insp.selectedIds.has(id));
        if (allChecked) grp.item_ids.forEach((id) => insp.selectedIds.delete(id));
        else grp.item_ids.forEach((id) => insp.selectedIds.add(id));
        insp.scope = "custom_files";
        renderInspector();
      });
    });
    body.querySelectorAll("[data-v2-cluster-toggle]").forEach((cb) => {
      cb.addEventListener("change", () => {
        const cid = cb.dataset.v2ClusterToggle;
        const cl = (snap.comment_clusters || []).find((c) => c.cluster_id === cid);
        if (!cl) return;
        pushSelectionUndo(insp);
        if (cb.checked) cl.item_ids.forEach((id) => insp.selectedIds.add(id));
        else cl.item_ids.forEach((id) => insp.selectedIds.delete(id));
        insp.scope = "custom_files";
        renderInspector();
      });
    });
    bindFileRowHandlers(visibleItems);
    document.getElementById("v2FltSelectAllVisBtn")?.addEventListener("click", () => {
      pushSelectionUndo(insp);
      getFilteredInspectorItems(insp).forEach((it) => insp.selectedIds.add(it.item_id));
      insp.scope = "custom_files";
      refreshFileTableResultsOnly();
    });
    document.getElementById("v2FltClearSelBtn")?.addEventListener("click", () => {
      pushSelectionUndo(insp);
      insp.selectedIds.clear();
      insp.scope = "custom_files";
      refreshFileTableResultsOnly();
    });
    document.getElementById("v2FltUndoSelBtn")?.addEventListener("click", () => {
      if (insp.selectionUndoStack && insp.selectionUndoStack.length) {
        insp.selectedIds = insp.selectionUndoStack.pop();
        refreshFileTableResultsOnly();
      }
    });
    body.querySelectorAll(".v2-thumb-tile[data-v2-lb-item]").forEach((el) => {
      el.addEventListener("click", () => {
        const it = (snap.items || []).find((x) => x.item_id === el.dataset.v2LbItem);
        if (!it) return;
        const src = it.hd_thumb_url || it.thumb_url;
        if (!src) return toast("该文件暂无可预览缩略图");
        openLightbox(src, `${it.filename} · ${it.width && it.height ? `${it.width}×${it.height} · ` : ""}${it.size_known ? fmtBytes(it.size_bytes) : "未知大小"} · ${it.sender_label}`);
      });
    });

    const expandAlbumBtn = document.getElementById("v2ExpandCommentAlbumBtn");
    if (expandAlbumBtn) expandAlbumBtn.addEventListener("click", () => applyInspectorScope("message_album"));

    const toggleFilesBtn = document.getElementById("v2InspToggleFilesBtn");
    if (toggleFilesBtn) toggleFilesBtn.addEventListener("click", () => { insp.showAllFiles = !insp.showAllFiles; renderInspector(); });

    const showAllTile = document.getElementById("v2ThumbShowAllTile");
    if (showAllTile) showAllTile.addEventListener("click", () => { insp.showAllFiles = true; renderInspector(); });

    const toggleClustersBtn = document.getElementById("v2InspToggleClustersBtn");
    if (toggleClustersBtn) toggleClustersBtn.addEventListener("click", () => { insp.showCommentClusters = !insp.showCommentClusters; renderInspector(); });

    bindHiddenBannerHandlers();

    // T13: Bind filter controls to incremental DOM update (ZERO re-render of inputs -> focus/cursor/IME 100% preserved!)
    const fltKind = document.getElementById("v2FltKind");
    if (fltKind) fltKind.addEventListener("change", () => { insp.filterKind = fltKind.value; refreshFileTableResultsOnly(); });
    const fltRes = document.getElementById("v2FltRes");
    if (fltRes) fltRes.addEventListener("change", () => { insp.filterRes = fltRes.value; refreshFileTableResultsOnly(); });
    const fltMin = document.getElementById("v2FltMinKb");
    if (fltMin) fltMin.addEventListener("input", () => { insp.filterMinKb = Number(fltMin.value || 0); refreshFileTableResultsOnly(); });
    const fltMax = document.getElementById("v2FltMaxMb");
    if (fltMax) fltMax.addEventListener("input", () => { insp.filterMaxMb = Number(fltMax.value || 0); refreshFileTableResultsOnly(); });
    const fltKw = document.getElementById("v2FltKw");
    if (fltKw) {
      fltKw.addEventListener("compositionstart", () => { insp.isComposingFilter = true; });
      fltKw.addEventListener("compositionend", () => {
        insp.isComposingFilter = false;
        insp.filterKeyword = fltKw.value;
        refreshFileTableResultsOnly();
      });
      fltKw.addEventListener("input", (ev) => {
        if (insp.isComposingFilter || (ev && ev.isComposing)) return;
        insp.filterKeyword = fltKw.value;
        refreshFileTableResultsOnly();
      });
    }
    const fltHideDl = document.getElementById("v2FltHideDl");
    if (fltHideDl) fltHideDl.addEventListener("change", () => { insp.hideDownloaded = fltHideDl.checked; refreshFileTableResultsOnly(); });
    const fltIncUnk = document.getElementById("v2FltIncUnk");
    if (fltIncUnk) fltIncUnk.addEventListener("change", () => { insp.includeUnknownSize = fltIncUnk.checked; refreshFileTableResultsOnly(); });
    const fltVisAll = document.getElementById("v2FltToggleVisibleAll");
    if (fltVisAll) {
      const allVisChecked = visibleItems.length > 0 && visibleItems.every((it) => insp.selectedIds.has(it.item_id));
      fltVisAll.checked = allVisChecked;
      fltVisAll.addEventListener("change", () => {
        pushSelectionUndo(insp);
        getFilteredInspectorItems(insp).forEach((it) => {
          if (fltVisAll.checked) insp.selectedIds.add(it.item_id);
          else insp.selectedIds.delete(it.item_id);
        });
        insp.scope = "custom_files";
        refreshFileTableResultsOnly();
      });
    }

    // Update Footer Summary
    updateInspectorFooterAndSummary();
    if (targetDirEl) {
      targetDirEl.textContent = `保存至 ${snap.suggested_target_dir || "本地资源库"}`;
    }
  }

  function openLightbox(src, caption) {
    const lb = document.getElementById("v2Lightbox");
    const img = document.getElementById("v2LightboxImg");
    const meta = document.getElementById("v2LightboxMeta");
    if (!lb || !img) return;
    img.src = src;
    if (meta) meta.textContent = caption || "";
    lb.classList.add("open");
  }

  function closeLightbox() {
    const lb = document.getElementById("v2Lightbox");
    if (lb) lb.classList.remove("open");
  }

  /* ------------------------------------------------------------------------
     Unified Cart (待下载清单)
     ------------------------------------------------------------------------ */
  async function loadCart() {
    try {
      const [cRes, pRes] = await Promise.all([req("/api/cart"), req("/api/cart/plans")]);
      if (cRes && cRes.ok) {
        v2State.cart = cRes;
        renderCartBar(cRes);
        renderCartView(cRes);
      }
      if (pRes && pRes.ok) {
        v2State.plans = pRes.plans || [];
        renderSavedPlans();
      }
    } catch {
      // ignore offline transient
    }
  }

  function renderCartBar(cart) {
    if (!cart) return;
    const bar = document.getElementById("v2CartBar");
    const sumEl = document.getElementById("v2BarSummary");
    const unkEl = document.getElementById("v2BarUnknown");
    const diskEl = document.getElementById("v2BarDisk");
    const navBadge = document.getElementById("v2NavCartBadge");
    const totalWorks = Number(cart.total_works || 0);
    const checkedWorks = Number(cart.checked_works || 0);
    const isEmpty = totalWorks <= 0;

    // T11: Collapse bottom cart bar completely when cart is empty so 360x800 & 390x860 never occlude primary input/CTA!
    if (bar) {
      bar.classList.toggle("v2-cart-empty", isEmpty);
    }
    if (typeof document !== "undefined" && document.body) {
      document.body.classList.toggle("v2-has-cart", !isEmpty);
    }
    if (sumEl) {
      sumEl.innerHTML = `已选 <strong>${checkedWorks}</strong> 部 · <strong>${cart.unique_selected_files || 0}</strong> 文件 · <strong>${fmtBytes(cart.estimated_bytes || 0)}</strong>`;
    }
    if (unkEl) {
      const u = Number(cart.unknown_size_count || 0);
      unkEl.style.display = u > 0 ? "" : "none";
      unkEl.textContent = `未知大小 ${u} 个`;
    }
    if (diskEl) {
      diskEl.textContent = `磁盘剩余 ${fmtBytes(cart.disk_free_bytes || 0)}`;
      diskEl.className = "v2-chip" + (cart.disk_warning === "insufficient" ? " danger" : cart.disk_warning === "low" ? " warn" : "");
    }
    if (navBadge) {
      navBadge.style.display = totalWorks > 0 ? "" : "none";
      navBadge.textContent = String(totalWorks);
      navBadge.className = "v2-nav-badge" + (checkedWorks > 0 ? " accent" : "");
    }
  }

  function renderCartView(cart) {
    const listEl = document.getElementById("v2CartItemsList");
    if (!listEl || !cart) return;

    const entries = cart.entries || [];
    const undoBtn = document.getElementById("v2CartUndoBtn");
    if (undoBtn) {
      const canUndo = Boolean(cart.can_undo || v2State.inspector.cartUndoAvailable);
      undoBtn.style.display = canUndo ? "" : "none";
    }
    if (!entries.length) {
      listEl.innerHTML = `
        <div class="empty" style="padding:36px 14px;">
          🛒 待下载清单为空。<br/>
          <span class="hint">从「解析链接」「我的频道」「收藏夹」「搜索资源」「缺集补全」中点击预览并加入清单，即可统一核对容量与去重后批量锁定下载。</span>
        </div>
      `;
    } else {
      listEl.innerHTML = entries.map((e) => {
        const diff = e.source_diff || e.drift || null;
        const needsReconfirm = Boolean(e.requires_reconfirm || e.drift_status === "drifted" || (diff && diff.has_drift));
        const logicalPages = Number(e.logical_page_count != null ? e.logical_page_count : e.effective_file_count || 0);
        const netReqs = Number(e.network_request_count != null ? e.network_request_count : Math.max(0, logicalPages - Number(e.duplicate_in_cart_count || 0)));
        const dedupReasons = Array.isArray(e.dedup_reasons) ? e.dedup_reasons : [];
        return `
        <div class="v2-cart-item">
          <input type="checkbox" data-v2-cart-toggle="${esc(e.cart_id)}" ${e.checked ? "checked" : ""} />
          <div style="min-width:0;">
            <div style="font-weight:700;font-size:14px;display:flex;flex-wrap:wrap;gap:6px;align-items:center;">
              <span>${esc(e.title)}</span>
              <span class="v2-chip info">${esc(e.scope_label || e.scope)}</span>
              ${e.scope_verified === false ? `<span class="v2-chip warn">⚠ 评论区未核实</span>` : ""}
              ${e.is_demo ? `<span class="v2-chip warn">演示数据</span>` : ""}
              ${needsReconfirm ? `<span class="v2-chip danger">⚠ 源内容已变化 · 需重新确认</span>` : ""}
              ${!needsReconfirm && e.drift_status === "new_available" ? `<span class="v2-chip info">发现新评论（未自动勾选）</span>` : ""}
            </div>
            <div class="hint" style="margin:4px 0 0;">
              来源：${esc(e.channel_title || "Telegram")} · ${logicalPages} 逻辑页位（实际请求 ${netReqs} 项）· ${fmtBytes(e.estimated_bytes)}
              ${e.unknown_size_count ? ` + 未知大小 ${e.unknown_size_count} 项` : ""}
              ${e.duplicate_in_cart_count ? ` · <span style="color:var(--green);">跨书复用/去重 ${e.duplicate_in_cart_count} 项</span>` : ""}
              · 锁定 #${esc((e.manifest_hash || "").slice(0, 8))}
            </div>
            ${dedupReasons.length ? `<div style="font-size:11.5px;color:var(--sky);margin-top:3px;">查重依据：${esc(dedupReasons.slice(0, 3).join("；"))}</div>` : ""}
            ${e.drift_summary ? `<div style="font-size:12px;color:#fde68a;margin-top:4px;">${esc(e.drift_summary)}</div>` : ""}
            ${diff && (diff.added_count || diff.removed_locked_count || diff.changed_locked_count) ? `
              <div style="display:flex;gap:5px;flex-wrap:wrap;margin-top:4px;">
                ${diff.added_count ? `<span class="v2-chip info">新增 ${diff.added_count}</span>` : ""}
                ${diff.removed_locked_count ? `<span class="v2-chip danger">删除 ${diff.removed_locked_count}</span>` : ""}
                ${diff.changed_locked_count ? `<span class="v2-chip warn">替换 ${diff.changed_locked_count}</span>` : ""}
              </div>
            ` : ""}
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <button type="button" class="btn xs ${needsReconfirm ? "primary" : ""}" data-v2-cart-edit="${esc(e.cart_id)}">${needsReconfirm ? "复核差异" : "明细"}</button>
            <button type="button" class="btn xs ghost" data-v2-cart-refresh="${esc(e.cart_id)}" title="检查原帖是否有删除/修改/新增">核对</button>
            <button type="button" class="btn xs danger" data-v2-cart-del="${esc(e.cart_id)}">移除</button>
          </div>
        </div>
      `;
      }).join("");

      listEl.querySelectorAll("[data-v2-cart-toggle]").forEach((cb) => {
        cb.addEventListener("change", async () => {
          v2State.inspector.cartUndoAvailable = true;
          const res = await req("/api/cart/toggle", { method: "POST", body: JSON.stringify({ cart_id: cb.dataset.v2CartToggle, checked: cb.checked }) });
          if (res && res.ok) { v2State.cart = res.cart; renderCartBar(res.cart); renderCartView(res.cart); }
        });
      });
      listEl.querySelectorAll("[data-v2-cart-del]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          v2State.inspector.cartUndoAvailable = true;
          const res = await req("/api/cart/remove", { method: "POST", body: JSON.stringify({ cart_id: btn.dataset.v2CartDel }) });
          if (res && res.ok) { v2State.cart = res.cart; renderCartBar(res.cart); renderCartView(res.cart); }
        });
      });
      listEl.querySelectorAll("[data-v2-cart-edit]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const entry = entries.find((x) => x.cart_id === btn.dataset.v2CartEdit);
          if (!entry) return;
          if (entry.snapshot_id) {
            const sRes = await req(`/api/inspect/${encodeURIComponent(entry.snapshot_id)}`);
            if (sRes && sRes.ok && sRes.snapshot) {
              openVisualInspector(entry.canonical_url, {
                snapshot: sRes.snapshot,
                scope: entry.scope,
                selectedIds: entry.selected_item_ids,
                customTitle: entry.custom_title || entry.title,
                categoryOverride: entry.category_override,
                cartId: entry.cart_id,
                sourceDiff: entry.source_diff || entry.drift || null,
              });
              return;
            }
          }
          openVisualInspector(entry.canonical_url, { cartId: entry.cart_id, demo: entry.is_demo, sourceDiff: entry.source_diff || entry.drift || null });
        });
      });
      listEl.querySelectorAll("[data-v2-cart-refresh]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          btn.textContent = "核对中...";
          try {
            const res = await req("/api/cart/refresh", { method: "POST", body: JSON.stringify({ cart_id: btn.dataset.v2CartRefresh }) });
            if (res && res.ok) {
              const diffObj = res.source_diff || res.drift;
              toast((diffObj && diffObj.summary) || "核对完成");
              v2State.cart = res.cart;
              renderCartBar(res.cart);
              renderCartView(res.cart);
            } else {
              toast((res && res.error) || "核对失败");
            }
          } finally {
            btn.disabled = false;
            btn.textContent = "核对";
          }
        });
      });
    }

    // Update Summary Box
    const setTxt = (id, txt) => { const el = document.getElementById(id); if (el) el.textContent = txt; };
    const logicalTotal = Number(cart.logical_page_count != null ? cart.logical_page_count : (cart.total_selected_files != null ? cart.total_selected_files : cart.unique_selected_files || 0));
    const netTotal = Number(cart.network_request_count != null ? cart.network_request_count : (cart.unique_selected_files || 0));
    setTxt("v2CartSumWorks", `${cart.checked_works || 0} 部作品 / ${cart.unique_selected_files || 0} 文件`);
    setTxt("v2CartSumLogical", `${logicalTotal} 页位 / ${netTotal} 请求`);
    setTxt("v2CartSumDups", `复用/去重 ${cart.excluded_duplicates || 0} 个`);
    setTxt("v2CartSumUnknown", `${cart.unknown_size_count || 0} 个`);
    setTxt("v2CartSumBytes", `约 ${fmtBytes(cart.estimated_bytes || 0)}`);
    setTxt("v2CartSumDisk", fmtBytes(cart.disk_free_bytes || 0));

    const dedupBox = document.getElementById("v2CartDedupReasons");
    if (dedupBox) {
      const reasons = Array.isArray(cart.dedup_reasons) ? cart.dedup_reasons : [];
      if (reasons.length) {
        dedupBox.style.display = "";
        dedupBox.innerHTML = `<strong>查重与跨书复用说明：</strong>${reasons.slice(0, 4).map((r) => `<div>• ${esc(typeof r === "string" ? r : (r.reason || r.summary || JSON.stringify(r)))}</div>`).join("")}`;
      } else {
        dedupBox.style.display = "none";
      }
    }

    const fill = document.getElementById("v2CartDiskFill");
    if (fill) {
      const free = Number(cart.disk_free_bytes || 0);
      const est = Number(cart.estimated_bytes || 0);
      const pct = free > 0 ? Math.min(100, Math.round((est / free) * 100)) : 0;
      fill.style.width = `${pct}%`;
      fill.className = "v2-disk-fill" + (cart.disk_warning === "insufficient" ? " danger" : cart.disk_warning === "low" ? " warn" : "");
    }
    const diskWarn = document.getElementById("v2CartDiskWarn");
    if (diskWarn) {
      diskWarn.style.display = cart.disk_warning_msg ? "" : "none";
      diskWarn.textContent = cart.disk_warning_msg || "";
    }
    const driftWarn = document.getElementById("v2CartDriftWarn");
    if (driftWarn) {
      const hasDrift = Number(cart.drifted_works || 0) > 0 || Boolean(cart.requires_reconfirm);
      driftWarn.style.display = hasDrift ? "" : "none";
      driftWarn.textContent = hasDrift ? `⚠ 有 ${cart.drifted_works || 1} 部作品源内容已变化，请先点「复核差异」重新确认后再锁定下载。` : "";
    }
    const commitBtn = document.getElementById("v2CartCommitBtn");
    if (commitBtn) commitBtn.disabled = Number(cart.checked_works || 0) <= 0 || Boolean(cart.requires_reconfirm);
  }

  function renderSavedPlans() {
    const box = document.getElementById("v2SavedPlansList");
    if (!box) return;
    if (!v2State.plans.length) {
      box.innerHTML = `<div class="hint">暂无已保存方案，可随时保存当前清单或导出 .tgcart.json 备份。</div>`;
      return;
    }
    box.innerHTML = v2State.plans.map((p) => `
      <div class="v2-cluster-card">
        <div>
          <div style="font-weight:600;font-size:13px;">${esc(p.name)}</div>
          <div class="hint" style="margin:2px 0 0;">${p.work_count} 部作品 · ${p.file_count} 文件 · ${fmtDate(p.created_at)}</div>
        </div>
        <div style="display:flex;gap:6px;">
          <button type="button" class="btn xs primary" data-v2-plan-load="${esc(p.plan_id)}">载入清单</button>
          <button type="button" class="btn xs danger" data-v2-plan-del="${esc(p.plan_id)}">删除</button>
        </div>
      </div>
    `).join("");
    box.querySelectorAll("[data-v2-plan-load]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const res = await req("/api/cart/plans/load", { method: "POST", body: JSON.stringify({ plan_id: btn.dataset.v2PlanLoad }) });
        if (res && res.ok) {
          toast(`已载入 ${res.imported} 部作品到待下载清单`);
          v2State.cart = res.cart;
          renderCartBar(res.cart);
          renderCartView(res.cart);
        }
      });
    });
    box.querySelectorAll("[data-v2-plan-del]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const res = await req("/api/cart/plans/delete", { method: "POST", body: JSON.stringify({ plan_id: btn.dataset.v2PlanDel }) });
        if (res && res.ok) {
          v2State.plans = res.plans || [];
          renderSavedPlans();
        }
      });
    });
  }

  async function commitCartDownload() {
    const profileEl = document.getElementById("v2CartBatchProfile");
    const profile = profileEl ? profileEl.value : "";
    const res = await req("/api/cart/commit", {
      method: "POST",
      body: JSON.stringify({ batch_profile: profile, remove_committed: true }),
    });
    if (!res || !res.ok) {
      toast((res && res.error) || "提交下载失败");
      return;
    }
    toast(`🔒 已锁定并提交 ${res.count} 个任务（跨作品自动排除重复 ${res.excluded_duplicates || 0} 个文件）`);
    v2State.cart = res.cart;
    renderCartBar(res.cart);
    renderCartView(res.cart);
    switchV2View("jobs");
  }

  /* ------------------------------------------------------------------------
     Visual Card Renderer (Shared by Channels, Range, Saved, Search, Missing)
     ------------------------------------------------------------------------ */
  function updateChannelSelectionBar() {
    const bar = document.getElementById("v2ChannelSelBar");
    const sum = document.getElementById("v2ChannelSelSummary");
    const cnt = v2State.channelSelectedUrls ? v2State.channelSelectedUrls.size : 0;
    if (bar) bar.style.display = cnt > 0 ? "" : "none";
    if (sum) sum.textContent = `翻页已保留选中 ${cnt} 条帖子（跨页筛选不丢已选）`;
  }

  function renderResourceCards(container, posts, opts = {}) {
    if (!container) return;
    if (!posts || !posts.length) {
      container.innerHTML = `<div class="empty" style="grid-column:1/-1;padding:28px;">${esc(opts.emptyText || "暂无数据")}</div>`;
      return;
    }
    const selectable = Boolean(opts.selectable);
    container.innerHTML = posts.map((p) => {
      const thumb = p.cover_thumb_url || p.hd_thumb_url || "";
      const hasComments = Boolean(p.has_comments || Number(p.reply_count || 0) > 0);
      const url = p.url || "";
      const isChecked = selectable && url && v2State.channelSelectedUrls.has(url);
      const fwdSource = p.forward_source ? (typeof p.forward_source === "string" ? p.forward_source : (p.forward_source.channel_title || p.forward_source.chat || p.forward_source.url || "")) : "";
      return `
        <div class="v2-post-card">
          <div class="v2-post-cover" data-v2-open-inspect="${esc(url)}">
            ${thumb
              ? `<img src="${esc(thumb)}" loading="lazy" alt="${esc(p.title || "")}" onerror="this.style.display='none'" />`
              : `<div class="v2-post-cover-placeholder">${(p.media_kinds || []).includes("video") ? "🎬" : (p.media_kinds || []).includes("novel") ? "📖" : "📚"}</div>`}
            <div class="v2-post-badges">
              ${hasComments ? `<span class="v2-chip comment-jump">💬 ${p.reply_count || "评论区"} ></span>` : `<span class="v2-chip">${esc(p.media_summary || "帖子")}</span>`}
              ${p.already_downloaded ? `<span class="v2-chip done">已下载</span>` : ""}
              ${p.is_exact_missing_match ? `<span class="v2-chip warn">命中缺集 ${(p.matched_labels || []).join(",")}</span>` : ""}
              ${p.cannot_trace_source ? `<span class="v2-chip warn" title="${esc(p.untraceable_reason || "原转发来源无法回溯")}">⚠ 来源不可回溯</span>` : ""}
            </div>
          </div>
          <div class="v2-post-body">
            <div style="display:flex;align-items:flex-start;gap:6px;">
              ${selectable && url ? `<input type="checkbox" data-v2-card-select="${esc(url)}" ${isChecked ? "checked" : ""} aria-label="选择此帖" style="margin-top:3px;" />` : ""}
              <div class="v2-post-title" title="${esc(p.title || url)}" style="flex:1;">${esc(p.title || url)}</div>
            </div>
            <div class="v2-post-meta">
              ${p.channel_title || p.chat ? `<span>📡 ${esc(p.channel_title || p.chat)}</span>` : ""}
              ${p.post_id ? `<span>#${p.post_id}</span>` : ""}
              ${p.date ? `<span>${fmtDate(p.date)}</span>` : ""}
              <span>${Number(p.estimated_size_bytes || 0) > 0 ? fmtBytes(p.estimated_size_bytes) : "大小待展开"}</span>
            </div>
            ${fwdSource ? `<div style="font-size:11.5px;color:var(--green);">↪ 原转发来源：${esc(fwdSource)}</div>` : ""}
            ${p.cannot_trace_source ? `<div style="font-size:11.5px;color:var(--amber);">⚠ ${esc(p.untraceable_reason || "无法回溯原转发频道/原帖，仅保留收藏副本信息")}</div>` : ""}
            ${p.source_note ? `<div style="font-size:11.5px;color:var(--sky);">${esc(p.source_note)}</div>` : ""}
            <div class="v2-post-actions">
              <button type="button" class="btn xs primary" data-v2-open-inspect="${esc(url)}">
                ${hasComments ? "💬 跳评论预览" : "👁 预览资源"}
              </button>
              <button type="button" class="btn xs ghost" data-v2-quick-dl="${esc(url)}" title="快捷直下（跳过预览）">⚡ 直下</button>
            </div>
          </div>
        </div>
      `;
    }).join("");

    if (selectable) {
      container.querySelectorAll("[data-v2-card-select]").forEach((cb) => {
        cb.addEventListener("change", () => {
          const u = cb.dataset.v2CardSelect;
          if (cb.checked) v2State.channelSelectedUrls.add(u);
          else v2State.channelSelectedUrls.delete(u);
          updateChannelSelectionBar();
        });
      });
    }
    container.querySelectorAll("[data-v2-open-inspect]").forEach((el) => {
      el.addEventListener("click", () => {
        const u = el.dataset.v2OpenInspect;
        if (u) openVisualInspector(u);
      });
    });
    container.querySelectorAll("[data-v2-quick-dl]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const u = btn.dataset.v2QuickDl;
        if (!u) return;
        const res = await req("/api/jobs", { method: "POST", body: JSON.stringify({ links: u }) });
        if (res && res.ok) {
          toast(`⚡ 已加入快捷下载队列（${res.count} 项）`);
          if (typeof window.pollJobs === "function") window.pollJobs(true);
        } else {
          toast((res && res.error) || "入队失败");
        }
      });
    });
  }

  /* ------------------------------------------------------------------------
     Channels & Visual Range Downloader (Entries #2 & #5 — T18 Cross-Page Selection & Filters)
     ------------------------------------------------------------------------ */
  async function loadV2Channels(silent = false) {
    const sel = document.getElementById("v2ChannelSelect");
    const status = document.getElementById("v2ChannelStatusBar");
    try {
      const res = await req("/api/channels");
      if (!res || !res.ok) {
        if (!silent && status) status.textContent = (res && res.error) || "获取频道列表失败（请先扫码登录 Telegram）。";
        return;
      }
      v2State.channels = res.channels || [];
      if (sel) {
        sel.innerHTML = `<option value="">-- 选择已加入频道（共 ${v2State.channels.length} 个）--</option>` +
          v2State.channels.map((c) => `<option value="${esc(c.chat_arg)}">[${esc(c.type)}] ${esc(c.title)} (${esc(c.chat_arg)})</option>`).join("");
      }
      if (!silent) toast(`已同步 ${v2State.channels.length} 个频道/会话`);
    } catch {
      if (!silent && status) status.textContent = "加载频道列表失败，请检查本地服务。";
    }
  }

  async function fetchV2ChannelPosts(append = false) {
    const manual = (document.getElementById("v2ChannelManualInput")?.value || "").trim();
    const sel = (document.getElementById("v2ChannelSelect")?.value || "").trim();
    const chat = manual || sel;
    const status = document.getElementById("v2ChannelStatusBar");
    const grid = document.getElementById("v2ChannelGrid");
    const pager = document.getElementById("v2ChannelPager");
    if (!chat) {
      if (status) status.textContent = "请先选择一个频道或输入 @频道名 / 私有链接。";
      return;
    }
    v2State.selectedChannel = chat;
    if (status) status.textContent = `⏳ 正在拉取频道「${chat}」的帖子封面与评论统计...`;
    const body = {
      chat,
      limit: 24,
      media_filter: document.getElementById("v2ChannelMediaFilter")?.value || "all",
      size_filter: document.getElementById("v2ChannelSizeFilter")?.value || "all",
      min_resolution: document.getElementById("v2ChannelResFilter")?.value || "",
      date_from: document.getElementById("v2ChannelDateFrom")?.value || undefined,
      keyword: (document.getElementById("v2ChannelKwInput")?.value || "").trim(),
    };
    if (append && v2State.channelOldestId) body.before_id = v2State.channelOldestId;

    const res = await req("/api/channels/posts", { method: "POST", body: JSON.stringify(body) });
    if (!res || !res.ok) {
      if (status) status.textContent = `❌ ${(res && res.error) || "拉取失败"}`;
      return;
    }
    const incoming = res.posts || [];
    v2State.channelPosts = append ? [...v2State.channelPosts, ...incoming] : incoming;
    v2State.channelOldestId = res.oldest_post_id || null;
    v2State.channelHasMore = Boolean(res.has_more);
    const scopeTxt = res.searched_scope
      ? (typeof res.searched_scope === "string" ? res.searched_scope : (res.searched_scope.summary || ""))
      : "";
    if (status) {
      status.textContent = `频道「${res.chat}」已加载 ${v2State.channelPosts.length} 个帖子` + (scopeTxt ? ` · 搜索范围：${scopeTxt}` : "（已写入本地搜索索引）");
    }
    renderResourceCards(grid, v2State.channelPosts, { emptyText: "该筛选条件下暂无帖子", selectable: true });
    updateChannelSelectionBar();
    if (pager) pager.style.display = v2State.channelHasMore ? "" : "none";
  }

  async function fetchV2ChannelRange() {
    const manual = (document.getElementById("v2ChannelManualInput")?.value || "").trim();
    const sel = (document.getElementById("v2ChannelSelect")?.value || "").trim();
    const chat = manual || sel;
    const status = document.getElementById("v2ChannelStatusBar");
    const grid = document.getElementById("v2ChannelGrid");
    if (!chat) return toast("请先选择或输入频道");

    const mode = document.getElementById("v2RangeMode")?.value || "id";
    const payload = {
      chat,
      mode,
      start_id: document.getElementById("v2RangeStartId")?.value || undefined,
      end_id: document.getElementById("v2RangeEndId")?.value || undefined,
      start_date: document.getElementById("v2RangeStartDate")?.value || undefined,
      end_date: document.getElementById("v2RangeEndDate")?.value || undefined,
      anchor_id: document.getElementById("v2RangeAnchorId")?.value || undefined,
      direction: document.getElementById("v2RangeDirection")?.value || "before",
      count: Number(document.getElementById("v2RangeCount")?.value || 30),
      media_filter: document.getElementById("v2ChannelMediaFilter")?.value || "all",
      keyword: (document.getElementById("v2ChannelKwInput")?.value || "").trim(),
    };
    if (status) status.textContent = "⏳ 正在按范围拉取频道帖子...";
    const res = await req("/api/channels/range", { method: "POST", body: JSON.stringify(payload) });
    if (!res || !res.ok) {
      if (status) status.textContent = `❌ ${(res && res.error) || "范围拉取失败"}`;
      return;
    }
    v2State.rangePosts = res.posts || [];
    if (status) status.textContent = `📦 范围「${res.range_desc}」共发现 ${res.total} 个帖子，点击任意卡片即可跳入评论区预览！`;
    renderResourceCards(grid, v2State.rangePosts, { emptyText: "该范围内没有符合条件的帖子" });
    const pager = document.getElementById("v2ChannelPager");
    if (pager) pager.style.display = "none";
  }

  /* ------------------------------------------------------------------------
     Saved Messages (Entry #6)
     ------------------------------------------------------------------------ */
  async function scanV2SavedMessages() {
    const status = document.getElementById("v2SavedStatus");
    const grid = document.getElementById("v2SavedGrid");
    if (status) status.textContent = "⏳ 正在同步 Telegram 收藏夹 (Saved Messages)...";
    const res = await req("/api/saved-messages/scan", { method: "POST", body: JSON.stringify({ limit: 50 }) });
    if (!res || !res.ok) {
      if (status) status.textContent = `❌ ${(res && res.error) || "同步收藏夹失败"}`;
      return;
    }
    v2State.savedItems = res.items || [];
    renderFilteredSaved();
  }

  function renderFilteredSaved() {
    const cat = document.getElementById("v2SavedCatFilter")?.value || "all";
    const status = document.getElementById("v2SavedStatus");
    const grid = document.getElementById("v2SavedGrid");
    const filtered = v2State.savedItems.filter((it) => cat === "all" || it.item_category === cat);
    if (status) status.textContent = `已同步 ${v2State.savedItems.length} 条收藏内容（当前显示 ${filtered.length} 条）`;
    renderResourceCards(grid, filtered, { emptyText: "收藏夹暂无匹配项目" });
  }

  /* ------------------------------------------------------------------------
     Cross-Channel Search (Entry #4)
     ------------------------------------------------------------------------ */
  async function runV2Search(explicitKeyword) {
    const kwInput = document.getElementById("v2SearchKwInput");
    const kw = (explicitKeyword != null ? explicitKeyword : (kwInput?.value || "")).trim();
    if (kwInput && explicitKeyword != null) kwInput.value = kw;
    if (!kw) return toast("请输入搜索关键词");

    const chatsRaw = (document.getElementById("v2SearchChatsInput")?.value || "").trim();
    const chats = chatsRaw ? chatsRaw.split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean) : [];
    const mediaFilter = document.getElementById("v2SearchMediaFilter")?.value || "all";
    const warnBox = document.getElementById("v2SearchWarnings");
    const grid = document.getElementById("v2SearchGrid");
    if (grid) grid.innerHTML = `<div class="empty" style="grid-column:1/-1;padding:28px;">⏳ 正在跨频道搜索「${esc(kw)}」...</div>`;

    const res = await req("/api/search", {
      method: "POST",
      body: JSON.stringify({ keyword: kw, chats, media_filter: mediaFilter, limit: 60 }),
    });
    if (!res || !res.ok) {
      if (grid) grid.innerHTML = `<div class="v2-alert-banner danger">❌ ${(res && res.error) || "搜索失败"}</div>`;
      return;
    }
    const idxBadge = document.getElementById("v2SearchIndexBadge");
    if (idxBadge && res.index_stats) {
      idxBadge.textContent = `本地缓存：${res.index_stats.indexed_channels} 频道 / ${res.index_stats.indexed_posts} 帖`;
    }
    if (warnBox) {
      const modeNames = (res.search_modes || []).map((m) => (
        m === "telethon_server" ? "Telethon 服务端全历史搜索" : m === "tdl_live_window" ? "频道在线扫描" : "本地浏览索引"
      ));
      warnBox.innerHTML =
        (modeNames.length ? `<div class="hint" style="margin-bottom:6px;">命中来源：${esc(modeNames.join(" + "))} · 共 ${res.total} 条结果</div>` : "") +
        (res.warnings || []).map((w) => `<div class="v2-alert-banner info" style="margin-bottom:6px;">ℹ ${esc(w)}</div>`).join("");
    }
    renderResourceCards(grid, res.results || [], { emptyText: `未搜索到包含「${kw}」的资源` });
  }

  /* ------------------------------------------------------------------------
     Rule-Based Subscriptions (Entry #8)
     ------------------------------------------------------------------------ */
  async function loadV2Subscriptions() {
    const listEl = document.getElementById("v2SubsList");
    if (!listEl) return;
    try {
      const res = await req("/api/subscriptions");
      if (!res || !res.ok) return;
      const subs = res.subscriptions || [];
      if (!subs.length) {
        listEl.innerHTML = `<div class="empty" style="padding:20px;">暂无追更规则。上方输入频道名与作品关键词即可开始自动追更。</div>`;
        return;
      }
      listEl.innerHTML = subs.map((s) => {
        const scanCur = s.scan_cursor != null ? s.scan_cursor : (s.last_seen_post_id || 0);
        const delivCur = s.delivered_cursor != null ? s.delivered_cursor : (s.delivered_post_id || 0);
        const paused = Boolean(s.paused);
        return `
        <div class="v2-cluster-card">
          <div>
            <div style="font-weight:700;font-size:13.5px;">
              🔔 ${esc(s.title || s.chat)}
              ${paused ? `<span class="v2-chip warn">已暂停</span>` : `<span class="v2-chip done">监控中</span>`}
              ${(s.keywords || []).length ? `<span class="v2-chip info">作品词：${esc(s.keywords.join(", "))}</span>` : `<span class="v2-chip">全频道追更</span>`}
              ${s.min_resolution ? `<span class="v2-chip">${esc(s.min_resolution)}+</span>` : ""}
              <span class="v2-chip">${s.auto_action === "cart" ? "进待下载清单" : s.auto_action === "download" ? "自动入队列" : "仅提醒"}</span>
            </div>
            <div class="hint" style="margin:2px 0 0;">
              @${esc(s.chat)} · 扫描水位 #${scanCur} · 已交付证据 #${delivCur} · 上次检查 ${fmtDate(s.last_checked_at)}
            </div>
            ${s.last_error ? `<div style="font-size:11.5px;color:#fda4af;margin-top:2px;">上次异常：${esc(s.last_error)}</div>` : ""}
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <button type="button" class="btn xs ghost" data-v2-sub-pause="${esc(s.chat)}" data-paused="${paused ? "0" : "1"}">${paused ? "▶ 恢复" : "⏸ 暂停"}</button>
            <button type="button" class="btn xs primary" data-v2-sub-check="${esc(s.chat)}" ${paused ? "disabled" : ""}>只查更新</button>
            <button type="button" class="btn xs danger" data-v2-sub-del="${esc(s.chat)}">删除</button>
          </div>
        </div>
      `;
      }).join("");

      listEl.querySelectorAll("[data-v2-sub-pause]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const paused = btn.dataset.paused === "1";
          const r = await req("/api/subscriptions/toggle", { method: "POST", body: JSON.stringify({ chat: btn.dataset.v2SubPause, paused }) });
          if (r && r.ok) {
            toast(paused ? "已暂停该追更规则（暂停期间不触发任务）" : "已恢复该追更规则");
            loadV2Subscriptions();
          } else {
            toast((r && r.error) || "切换状态失败");
          }
        });
      });
      listEl.querySelectorAll("[data-v2-sub-check]").forEach((btn) => {
        btn.addEventListener("click", () => checkV2Subscriptions(btn.dataset.v2SubCheck, true));
      });
      listEl.querySelectorAll("[data-v2-sub-del]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const r = await req("/api/subscriptions/remove", { method: "POST", body: JSON.stringify({ chat: btn.dataset.v2SubDel }) });
          if (r && r.ok) loadV2Subscriptions();
        });
      });
    } catch {
      // ignore
    }
  }

  async function checkV2Subscriptions(chat, readOnly = true) {
    const box = document.getElementById("v2SubsUpdatesBox");
    if (box) box.innerHTML = `<div class="hint">⏳ 正在执行只读更新检查（不推进已交付游标、0 媒体下载）...</div>`;
    const res = await req("/api/subscriptions/check", {
      method: "POST",
      body: JSON.stringify({ chat: chat || "", limit_per_channel: 20, advance_cursor: !readOnly, read_only: Boolean(readOnly) }),
    });
    if (!res || !res.ok) {
      if (box) {
        box.innerHTML = `
          <div class="v2-alert-banner danger">
            <span>❌ ${esc((res && res.error) || "检查更新失败")}</span>
            <button type="button" class="btn xs primary" id="v2SubsRetryBtn">🔄 重试检查</button>
          </div>
        `;
        document.getElementById("v2SubsRetryBtn")?.addEventListener("click", () => checkV2Subscriptions(chat, readOnly));
      }
      return;
    }
    const posts = res.new_posts || [];
    const errs = res.errors || [];
    if (box) {
      box.innerHTML = `
        <h4 style="margin:0 0 8px;">✨ 本次发现 ${posts.length} 条符合条件的新更新${res.cursor_advanced === false ? "（只读检查 · 未推进交付游标）" : ""}</h4>
        ${errs.length ? `<div class="v2-alert-banner warn" style="margin-bottom:8px;">⚠ 部分频道检查失败：${esc(errs.map((e) => typeof e === "string" ? e : `${e.chat || ""}:${e.error || ""}`).join("；"))}</div>` : ""}
        <div id="v2SubsGrid" class="v2-media-grid"></div>
      `;
      renderResourceCards(document.getElementById("v2SubsGrid"), posts, { emptyText: "所有未暂停订阅均已是最新，暂无新更新" });
    }
    loadV2Subscriptions();
  }

  /* ------------------------------------------------------------------------
     Missing Episodes Center (Entry #10)
     ------------------------------------------------------------------------ */
  async function loadMissingEpisodes() {
    const sumEl = document.getElementById("v2MissingSummary");
    const listEl = document.getElementById("v2MissingList");
    const badge = document.getElementById("v2NavMissingBadge");
    if (!listEl) return;
    try {
      const res = await req("/api/library/missing-episodes");
      if (!res || !res.ok) return;
      v2State.missingReport = res;
      if (badge) {
        const gaps = Number(res.total_missing_chapters || 0);
        badge.style.display = gaps > 0 ? "" : "none";
        badge.textContent = String(gaps);
        badge.className = "v2-nav-badge warn";
      }
      if (sumEl) {
        sumEl.textContent = `已识别 ${res.total_series} 个连载系列 · 存在缺集 ${res.series_with_gaps} 部（共缺 ${res.total_missing_chapters} 话/集，疑似重复章节 ${res.total_duplicate_chapters} 处）`;
      }
      const series = res.series || [];
      if (!series.length) {
        listEl.innerHTML = `<div class="empty" style="padding:28px;">本地资源库暂未检测到多章节连载系列（下载带话数/集数的漫画或动漫后会自动汇总在此）。</div>`;
        return;
      }
      listEl.innerHTML = series.map((s) => `
        <div class="v2-gap-card">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
            <div>
              <strong style="font-size:15px;">📚 ${esc(s.series_name)}</strong>
              <span class="v2-chip" style="margin-left:6px;">本地已有 ${s.local_count} 部（${esc(s.present_range)}）</span>
              ${s.missing_count > 0 ? `<span class="v2-chip danger">缺 ${s.missing_count} 话</span>` : `<span class="v2-chip done">章节连续完整</span>`}
              ${s.duplicate_count > 0 ? `<span class="v2-chip warn">重复章节 ${s.duplicate_count} 处</span>` : ""}
            </div>
            ${s.missing_count > 0 ? `
              <button type="button" class="btn xs primary" data-v2-find-missing="${esc(s.series_key)}">
                🔍 去频道自动寻找缺失章节
              </button>
            ` : ""}
          </div>
          ${s.missing_labels.length ? `
            <div class="v2-gap-pills">
              <span style="font-size:12px;color:var(--tg-muted);">缺失：</span>
              ${s.missing_labels.map((lbl) => `<span class="v2-chip danger">${esc(lbl)}</span>`).join("")}
            </div>
          ` : ""}
          ${s.duplicate_chapters.length ? `
            <div class="v2-gap-pills">
              <span style="font-size:12px;color:var(--tg-muted);">重复：</span>
              ${s.duplicate_chapters.map((d) => `<span class="v2-chip warn">${esc(d.label)} (×${d.count})</span>`).join("")}
            </div>
          ` : ""}
        </div>
      `).join("");

      listEl.querySelectorAll("[data-v2-find-missing]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const s = series.find((x) => x.series_key === btn.dataset.v2FindMissing);
          if (!s) return;
          const candBox = document.getElementById("v2MissingCandidatesBox");
          if (candBox) candBox.innerHTML = `<div class="hint">⏳ 正在频道中搜索《${esc(s.series_name)}》缺失的 ${esc(s.missing_labels.join("、"))}...</div>`;
          const r = await req("/api/library/missing-episodes/search", {
            method: "POST",
            body: JSON.stringify({
              series_name: s.series_name,
              missing_chapters: s.missing_chapters,
              chats: s.source_channels,
            }),
          });
          if (!r || !r.ok) {
            if (candBox) candBox.innerHTML = `<div class="v2-alert-banner danger">❌ ${(r && r.error) || "寻源失败"}</div>`;
            return;
          }
          if (candBox) {
            candBox.innerHTML = `
              <div class="v2-section-card">
                <div class="v2-section-head">
                  <h3>🎯 《${esc(r.series_name)}》缺集寻源结果（命中 ${(r.found_missing || []).length} 话，点击即可跳评论预览确认补全）</h3>
                </div>
                <div id="v2MissingCandGrid" class="v2-media-grid"></div>
              </div>
            `;
            renderResourceCards(document.getElementById("v2MissingCandGrid"), r.candidates || [], {
              emptyText: "暂未在绑定频道搜到缺失章节，可前往「搜索资源」扩大频道范围",
            });
          }
        });
      });
    } catch {
      // ignore
    }
  }

  /* ------------------------------------------------------------------------
     Clipboard Inbox (Entry #7) & Drag-Drop File Importer (Entry #9)
     ------------------------------------------------------------------------ */
  async function refreshClipboardInbox() {
    try {
      const res = await req("/api/clipboard/inbox");
      if (!res || !res.ok) return;
      v2State.clipboardInbox = res.items || [];
      const wrap = document.getElementById("v2HomeClipboardInbox");
      const list = document.getElementById("v2HomeInboxList");
      if (!wrap || !list) return;
      if (!v2State.clipboardInbox.length) {
        wrap.style.display = "none";
        return;
      }
      wrap.style.display = "";
      list.innerHTML = v2State.clipboardInbox.map((it) => `
        <div class="v2-cluster-card">
          <div>
            <strong>${esc(it.url)}</strong>
            <div class="hint" style="margin:2px 0 0;">剪贴板自动捕获 · 频道 ${esc(it.chat)} #${it.post_id}${it.comment_id ? ` 评论#${it.comment_id}` : ""}</div>
          </div>
          <button type="button" class="btn xs primary" data-v2-inbox-inspect="${esc(it.url)}">👁 在线预览并选文件</button>
        </div>
      `).join("");
      list.querySelectorAll("[data-v2-inbox-inspect]").forEach((btn) => {
        btn.addEventListener("click", () => openVisualInspector(btn.dataset.v2InboxInspect));
      });
    } catch {
      // ignore
    }
  }

  async function refreshHomeHub() {
    const card = document.getElementById("v2HomeHubCard");
    const body = document.getElementById("v2HomeHubBody");
    if (!card || !body || v2State.homeHubDismissed) {
      if (card) card.style.display = "none";
      return;
    }
    try {
      const res = await req("/api/home/hub");
      if (!res || !res.ok) return;
      const reading = res.continue_reading || [];
      const attention = res.needs_attention || [];
      const savedPending = Number(res.saved_pending_count || 0);
      if (!reading.length && !attention.length && !savedPending) {
        card.style.display = "none";
        return;
      }
      card.style.display = "";
      body.innerHTML = `
        <div class="v2-delivery-3col">
          <div class="v2-delivery-box">
            <div style="font-weight:700;margin-bottom:6px;">📖 继续阅读 (${reading.length})</div>
            ${reading.length ? reading.map((c) => `
              <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;padding:4px 0;border-bottom:1px dashed var(--border);">
                <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(c.title)}</span>
                <button type="button" class="btn xs primary" data-hub-read="${esc(c.id)}">读第${Math.max(1, Number(c.last_read_page || 1))}页</button>
              </div>
            `).join("") : `<div class="hint" style="margin:0;">暂无阅读进度</div>`}
          </div>
          <div class="v2-delivery-box">
            <div style="font-weight:700;margin-bottom:6px;">🔧 需要处理 (${attention.length})</div>
            ${attention.length ? attention.map((j) => `
              <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;padding:4px 0;border-bottom:1px dashed var(--border);">
                <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(j.title || j.url)}</span>
                <button type="button" class="btn xs warn" data-hub-jobs="1">查看</button>
              </div>
            `).join("") : `<div class="hint" style="margin:0;">全部队列状态正常</div>`}
          </div>
          <div class="v2-delivery-box">
            <div style="font-weight:700;margin-bottom:6px;">⭐ 手机收藏待确认</div>
            <div class="hint" style="margin:0 0 8px;">${savedPending > 0 ? `有 ${savedPending} 条收藏待核对整理` : "随时同步 Telegram Saved Messages 整理候选清单"}</div>
            <button type="button" class="btn xs" data-hub-saved="1">前往收藏夹核对</button>
          </div>
        </div>
      `;
      body.querySelectorAll("[data-hub-read]").forEach((btn) => {
        btn.addEventListener("click", () => {
          switchV2View("library");
          if (typeof window.openReader === "function") setTimeout(() => window.openReader(btn.dataset.hubRead), 100);
        });
      });
      body.querySelectorAll("[data-hub-jobs]").forEach((btn) => btn.addEventListener("click", () => switchV2View("jobs")));
      body.querySelectorAll("[data-hub-saved]").forEach((btn) => btn.addEventListener("click", () => switchV2View("saved")));
    } catch {
      // ignore offline transient
    }
  }

  async function handleDroppedFile(file) {
    if (!file) return;
    const isImg = /\.(png|jpg|jpeg|webp|bmp)$/i.test(file.name || "");
    let payload;
    if (isImg) {
      const buf = await file.arrayBuffer();
      let bin = "";
      const bytes = new Uint8Array(buf);
      for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
      payload = { filename: file.name, content: "", content_base64: btoa(bin) };
    } else {
      const text = await file.text();
      payload = { filename: file.name, content: text };
    }
    const res = await req("/api/import/file", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    const box = document.getElementById("v2DroppedResultBox");
    if (!res || !res.ok) {
      if (box) box.innerHTML = `<div class="v2-alert-banner danger">❌ ${(res && res.error) || "文件解析失败"}</div>`;
      return;
    }
    if (res.kind === "cart_plan") {
      const imp = await req("/api/cart/plans/import", { method: "POST", body: JSON.stringify({ plan: res.plan }) });
      if (imp && imp.ok) {
        toast(`✅ 已导入下载方案（${imp.imported} 部作品进入待下载清单）`);
        v2State.cart = imp.cart;
        renderCartBar(imp.cart);
        switchV2View("cart");
      }
      return;
    }
    const items = res.items || [];
    const errors = res.errors || [];
    if (box) {
      box.innerHTML = `
        <div class="v2-alert-banner info" style="margin-bottom:10px;">
          <span>✅ ${esc(res.summary)}${errors.length ? ` · 失败片段 ${errors.length} 行` : ""}</span>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            ${errors.length ? `<button type="button" class="btn xs warn" id="v2DroppedExportErrorsBtn">导出失败行 (${errors.length})</button>` : ""}
            <button type="button" class="btn xs primary" id="v2DroppedToLegacyBatchBtn">全部送入批量核对箱</button>
          </div>
        </div>
        ${errors.length ? `
          <div class="v2-alert-banner warn" style="margin-bottom:10px;flex-direction:column;align-items:flex-start;">
            <strong>⚠ 无法识别的片段（已保留文件名与行号，未丢弃合法链接）：</strong>
            ${errors.slice(0, 12).map((er) => `<div style="font-size:12px;">• ${esc(er.source_file || file.name)} 第 ${er.line || "?"} 行：<code>${esc(er.raw || "")}</code> — ${esc(er.reason || "格式无效")}</div>`).join("")}
          </div>
        ` : ""}
        ${items.slice(0, 30).map((it) => `
          <div class="v2-cluster-card">
            <div style="min-width:0;">
              <div style="font-weight:600;font-size:13px;">${esc(it.title || it.url)}</div>
              <div class="hint" style="margin:2px 0 0;word-break:break-all;">
                ${it.source_file || file.name ? `${esc(it.source_file || file.name)}${it.source_line ? `:${it.source_line}` : ""} · ` : ""}${esc(it.url)}
              </div>
            </div>
            <button type="button" class="btn xs primary" data-v2-drop-inspect="${esc(it.url)}">👁 预览选文件</button>
          </div>
        `).join("")}
      `;
      box.querySelectorAll("[data-v2-drop-inspect]").forEach((btn) => {
        btn.addEventListener("click", () => openVisualInspector(btn.dataset.v2DropInspect));
      });
      document.getElementById("v2DroppedExportErrorsBtn")?.addEventListener("click", () => {
        const errTxt = res.export_errors_text || errors.map((er) => `${er.source_file || file.name}:${er.line || "?"}\t${er.raw || ""}\t${er.reason || ""}`).join("\n");
        const blob = new Blob([errTxt], { type: "text/plain;charset=utf-8" });
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = `${(file.name || "import")}.errors.txt`;
        a.click();
        toast("已导出失败片段清单");
      });
      const toBatchBtn = document.getElementById("v2DroppedToLegacyBatchBtn");
      if (toBatchBtn) {
        toBatchBtn.addEventListener("click", () => {
          const inp = document.getElementById("linksInput");
          if (inp) {
            inp.value = (res.urls || []).join("\n");
            if (typeof window.onLinksInputChanged === "function") window.onLinksInputChanged();
          }
          switchV2View("jobs");
        });
      }
    }
  }

  /* ------------------------------------------------------------------------
     T12 Unified Multi-Link Batch Preview (Stale-Response Guard + Cancel + Per-Item Retry)
     ------------------------------------------------------------------------ */
  function renderBatchPreviewBox(data) {
    const box = document.getElementById("v2HomeBatchPreviewBox");
    if (!box) return;
    if (!data) {
      box.style.display = "none";
      box.innerHTML = "";
      return;
    }
    box.style.display = "";
    const counts = data.counts || {};
    const cands = data.candidates || [];
    const errs = data.errors || [];
    box.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px;">
        <div>
          <strong>📦 批量链接核对结果</strong>
          <span class="v2-chip info" style="margin-left:6px;">候选 ${Number(counts.candidates || cands.filter((c) => c.status === "ready").length)}</span>
          ${Number(counts.duplicates || 0) ? `<span class="v2-chip warn">重复 ${counts.duplicates}</span>` : ""}
          ${Number(counts.invalid || errs.length) ? `<span class="v2-chip danger">无效 ${counts.invalid || errs.length}</span>` : ""}
          ${Number(counts.needs_login || 0) ? `<span class="v2-chip warn">待登录 ${counts.needs_login}</span>` : ""}
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          ${errs.length ? `<button type="button" class="btn xs warn" id="v2BatchExportErrBtn">导出错误行</button>` : ""}
          <button type="button" class="btn xs ghost" id="v2BatchCloseBtn">收起</button>
        </div>
      </div>
      ${data.range_capped ? `<div class="v2-alert-banner warn" style="margin-bottom:6px;">⚠ ${esc(data.range_cap_note || "区间已触发展开上限，未静默截断，请分批处理")}</div>` : ""}
      ${data.budget_stopped ? `<div class="v2-alert-banner warn" style="margin-bottom:6px;">⚠ ${esc(data.budget_reason || "已触达批量请求预算上限")}</div>` : ""}
      ${cands.map((c, idx) => `
        <div class="v2-batch-row">
          <div style="min-width:0;flex:1;">
            <div style="font-weight:600;word-break:break-all;">
              ${c.source_line ? `<span class="v2-chip">第 ${c.source_line} 行</span> ` : ""}${esc(c.title || c.url)}
            </div>
            <div class="hint" style="margin:2px 0 0;word-break:break-all;">
              ${esc(c.canonical_url || c.url)}
              ${c.status === "duplicate" ? ` · <span style="color:var(--amber);">重复：${esc(c.duplicate_reason || "已在列表中")}</span>` : ""}
              ${c.status === "needs_login" ? ` · <span style="color:var(--amber);">需登录 Telegram 后解析</span>` : ""}
              ${c.error ? ` · <span style="color:#fda4af;">${esc(c.error)}</span>` : ""}
            </div>
          </div>
          <div style="display:flex;gap:5px;flex-wrap:wrap;">
            ${c.status === "ready" || c.status === "needs_login" ? `<button type="button" class="btn xs primary" data-v2-batch-inspect="${esc(c.canonical_url || c.url)}">👁 预览选文件</button>` : ""}
            ${c.error || c.status === "invalid" ? `<button type="button" class="btn xs" data-v2-batch-retry="${esc(c.url || "")}" data-v2-batch-idx="${idx}">🔄 重试单项</button>` : ""}
          </div>
        </div>
      `).join("")}
      ${errs.length ? `
        <div style="margin-top:8px;">
          <div style="font-size:12px;font-weight:600;color:#fde68a;margin-bottom:4px;">⚠ 无法识别的片段（可修改上方输入框后重检，未丢失任何合法链接）：</div>
          ${errs.map((er) => `
            <div class="v2-batch-row" style="border-color:rgba(244,63,94,0.35);">
              <span>第 ${er.line || "?"} 行：<code>${esc(er.raw || "")}</code> — ${esc(er.reason || "无效片段")}</span>
            </div>
          `).join("")}
        </div>
      ` : ""}
    `;
    box.querySelectorAll("[data-v2-batch-inspect]").forEach((btn) => {
      btn.addEventListener("click", () => openVisualInspector(btn.dataset.v2BatchInspect));
    });
    box.querySelectorAll("[data-v2-batch-retry]").forEach((btn) => {
      btn.addEventListener("click", () => openVisualInspector(btn.dataset.v2BatchRetry));
    });
    document.getElementById("v2BatchCloseBtn")?.addEventListener("click", () => renderBatchPreviewBox(null));
    document.getElementById("v2BatchExportErrBtn")?.addEventListener("click", () => {
      const txt = errs.map((er) => `Line ${er.line || "?"}\t${er.raw || ""}\t${er.reason || ""}`).join("\n");
      const blob = new Blob([txt], { type: "text/plain;charset=utf-8" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "batch-invalid-lines.txt";
      a.click();
    });
  }

  async function runUnifiedBatchInspect(rawText) {
    const seq = ++v2State.batchRequestSeq;
    const box = document.getElementById("v2HomeBatchPreviewBox");
    if (box) {
      box.style.display = "";
      box.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
          <span>⏳ 正在提取并核对多条链接（不会把私有链接发往搜索）…</span>
          <button type="button" class="btn xs ghost" id="v2BatchCancelBtn">取消</button>
        </div>
      `;
      document.getElementById("v2BatchCancelBtn")?.addEventListener("click", () => {
        v2State.batchRequestSeq++;
        renderBatchPreviewBox(null);
      });
    }
    const localParsed = extractUnifiedLinks(rawText);
    try {
      const res = await req("/api/inspect/batch", {
        method: "POST",
        body: JSON.stringify({ text: rawText }),
      });
      if (seq !== v2State.batchRequestSeq) return; // T11/T12 stale response guard!
      if (res && res.ok) {
        v2State.batchPreview = res;
        renderBatchPreviewBox(res);
        return;
      }
    } catch {
      // Fallback gracefully to deterministic client-side multi-link extraction if server offline
    }
    if (seq !== v2State.batchRequestSeq) return;
    v2State.batchPreview = localParsed;
    renderBatchPreviewBox(localParsed);
  }

  /* ------------------------------------------------------------------------
     Event Wiring
     ------------------------------------------------------------------------ */
  function bindShellEvents() {
    // Sidebar navigation
    document.querySelectorAll(".v2-nav-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchV2View(btn.dataset.v2Nav));
    });
    document.querySelectorAll("[data-v2-jump]").forEach((el) => {
      el.addEventListener("click", () => switchV2View(el.dataset.v2Jump));
    });
    document.querySelectorAll("[data-v2-entry]").forEach((card) => {
      card.addEventListener("click", () => {
        const eid = card.dataset.v2Entry;
        if (eid === "inspect_comment") {
          switchV2View("inspect");
          document.getElementById("v2InspectUrlInput")?.focus();
        } else if (eid === "inspect_drop") {
          switchV2View("inspect");
          document.getElementById("v2FileDropzone")?.scrollIntoView({ behavior: "smooth" });
        } else if (eid === "channels_range") {
          switchV2View("channels");
          const p = document.getElementById("v2RangeBuilderPanel");
          if (p) p.style.display = "";
        } else if (eid === "clipboard") {
          if (typeof window.toggleClipboardWatch === "function") window.toggleClipboardWatch();
          switchV2View("home");
        } else {
          switchV2View(eid);
        }
      });
    });

    // T11 & T12 Unified Router: Single URL -> Inspector | Multiple/Mixed/Range URLs -> Batch Preview (never leaks private links to search!) | Chinese Intent -> Studio | Keyword -> Search
    const routeUnifiedInput = (raw) => {
      const val = (raw || "").trim();
      if (!val) return toast("请粘贴链接、输入搜索关键词或中文指令");
      v2State.homeDraft = val;
      try { window.sessionStorage.setItem("tg_v2_home_draft", val); } catch {}
      const extracted = extractUnifiedLinks(val);
      const isRange = /\/\d+\s*[-~～]\s*\d+/.test(val);
      if (extracted.hasAnyLinkLike) {
        if (extracted.uniqueUrls.length === 1 && extracted.errors.length === 0 && extracted.counts.duplicates === 0 && !isRange) {
          renderBatchPreviewBox(null);
          openVisualInspector(extracted.uniqueUrls[0]);
        } else {
          switchV2View("home");
          runUnifiedBatchInspect(val);
        }
        return;
      }
      if (/只看|不要|只要|只下|只收|整理一下|通勤|失败的任务|少了什么|今晚|补完|排除|先问我/.test(val)) {
        switchV2View("studio");
        if (window.V2Studio) {
          window.V2Studio.switchStudioTab("intent");
          window.V2Studio.runChineseIntent(val);
        }
      } else {
        switchV2View("search");
        runV2Search(val);
      }
    };
    document.getElementById("v2GlobalActionBtn")?.addEventListener("click", () => routeUnifiedInput(document.getElementById("v2GlobalInput")?.value));
    document.getElementById("v2GlobalInput")?.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.isComposing) routeUnifiedInput(ev.currentTarget.value);
    });
    const homeInputEl = document.getElementById("v2HomeUnifiedInput");
    if (homeInputEl) {
      try {
        const savedDraft = window.sessionStorage.getItem("tg_v2_home_draft");
        if (savedDraft) homeInputEl.value = savedDraft;
      } catch {}
      homeInputEl.addEventListener("input", () => {
        v2State.homeDraft = homeInputEl.value;
        try { window.sessionStorage.setItem("tg_v2_home_draft", homeInputEl.value); } catch {}
      });
      homeInputEl.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
          ev.preventDefault();
          routeUnifiedInput(homeInputEl.value);
        }
      });
    }
    const heroDrop = document.getElementById("v2HomeHeroDrop");
    if (heroDrop) {
      heroDrop.addEventListener("dragover", (ev) => { ev.preventDefault(); heroDrop.style.borderColor = "var(--sky)"; });
      heroDrop.addEventListener("dragleave", () => { heroDrop.style.borderColor = ""; });
      heroDrop.addEventListener("drop", (ev) => {
        ev.preventDefault();
        heroDrop.style.borderColor = "";
        if (ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0]) {
          switchV2View("inspect");
          handleDroppedFile(ev.dataTransfer.files[0]);
        }
      });
    }
    document.getElementById("v2HomeUnifiedGoBtn")?.addEventListener("click", () => routeUnifiedInput(document.getElementById("v2HomeUnifiedInput")?.value));
    document.getElementById("v2ClipPauseBtn")?.addEventListener("click", async (ev) => {
      const paused = ev.currentTarget.dataset.paused === "1";
      const nextPaused = !paused;
      const r = await req("/api/clipboard", { method: "POST", body: JSON.stringify({ action: nextPaused ? "pause" : "resume", ignore_own_links: true }) });
      if (r && r.ok) {
        ev.currentTarget.dataset.paused = nextPaused ? "1" : "0";
        ev.currentTarget.textContent = nextPaused ? "▶ 恢复监听" : "⏸ 暂停监听";
        toast(nextPaused ? "已暂停剪贴板监听" : "已恢复剪贴板监听（自动去重且忽略本机回环）");
      }
    });
    document.getElementById("v2ChannelPreviewSelectedBtn")?.addEventListener("click", () => {
      const urls = [...v2State.channelSelectedUrls];
      if (!urls.length) return;
      if (urls.length === 1) openVisualInspector(urls[0]);
      else {
        switchV2View("home");
        runUnifiedBatchInspect(urls.join("\n"));
      }
    });
    document.getElementById("v2ChannelClearSelectedBtn")?.addEventListener("click", () => {
      v2State.channelSelectedUrls.clear();
      updateChannelSelectionBar();
      renderResourceCards(document.getElementById("v2ChannelGrid"), v2State.channelPosts, { emptyText: "该筛选条件下暂无帖子", selectable: true });
    });
    document.getElementById("v2HomeHubDismissBtn")?.addEventListener("click", () => {
      v2State.homeHubDismissed = true;
      const c = document.getElementById("v2HomeHubCard");
      if (c) c.style.display = "none";
    });

    // Collapsible Sidebar & Light/Dark Theme Toggle
    document.getElementById("v2SideCollapseBtn")?.addEventListener("click", () => {
      document.body.classList.toggle("v2-side-collapsed");
    });
    const applyTheme = (mode) => {
      v2State.theme = mode === "light" ? "light" : "dark";
      document.body.classList.toggle("v2-theme-light", v2State.theme === "light");
      const tb = document.getElementById("v2ThemeToggleBtn");
      if (tb) tb.textContent = v2State.theme === "light" ? "🌙 深色主题" : "🌓 浅色主题";
      try { window.localStorage.setItem("tg_v2_theme", v2State.theme); } catch {}
    };
    try {
      const savedTheme = window.localStorage.getItem("tg_v2_theme");
      if (savedTheme === "light") applyTheme("light");
    } catch {}
    document.getElementById("v2ThemeToggleBtn")?.addEventListener("click", () => {
      applyTheme(v2State.theme === "light" ? "dark" : "light");
    });

    // Channels Compact List / Cover Wall toggle (#13)
    document.getElementById("v2ChannelLayoutToggleBtn")?.addEventListener("click", (ev) => {
      v2State.channelCompactList = !v2State.channelCompactList;
      document.getElementById("v2ChannelGrid")?.classList.toggle("compact-list", v2State.channelCompactList);
      ev.currentTarget.textContent = v2State.channelCompactList ? "🖼 封面墙" : "☰ 紧凑列表";
    });

    // 30-second real-component demo & Inspector demo triggers
    document.getElementById("v2Demo30TopBtn")?.addEventListener("click", () => window.V2Studio && window.V2Studio.openDemo30Modal("album_120"));
    document.getElementById("v2HeroDemo30Btn")?.addEventListener("click", () => window.V2Studio && window.V2Studio.openDemo30Modal("album_120"));
    document.getElementById("v2DemoInspectBtn")?.addEventListener("click", () => openVisualInspector("trial://qingkong", { demo: true }));
    document.getElementById("v2HeroDemoBtn")?.addEventListener("click", () => openVisualInspector("trial://qingkong", { demo: true }));
    document.getElementById("v2InspectDemoComicBtn")?.addEventListener("click", () => openVisualInspector("trial://qingkong", { demo: true }));
    document.getElementById("v2InspectDemoAnimeBtn")?.addEventListener("click", () => openVisualInspector("trial://anime", { demo: true }));

    // Clipboard mode toggle (Cart Inbox vs Direct)
    document.getElementById("v2ClipModeToggleBtn")?.addEventListener("click", async () => {
      if (isReadOnlyMode()) return toast("局域网只读模式未开放剪贴板管理");
      const curMode = (window.appStatus && window.appStatus.config && window.appStatus.config.clipboard_mode) || "direct";
      const nextMode = curMode === "cart" ? "direct" : "cart";
      const res = await req("/api/clipboard", { method: "POST", body: JSON.stringify({ mode: nextMode }) });
      if (res && res.ok) {
        if (window.appStatus && window.appStatus.config) window.appStatus.config.clipboard_mode = nextMode;
        updateClipModeBtn(nextMode);
        toast(res.message || "已切换剪贴板模式");
      }
    });
    document.getElementById("v2ClearInboxBtn")?.addEventListener("click", async () => {
      if (isReadOnlyMode()) return;
      await req("/api/clipboard", { method: "POST", body: JSON.stringify({ action: "clear_inbox" }) });
      refreshClipboardInbox();
    });

    // Inspect view
    document.getElementById("v2InspectStartBtn")?.addEventListener("click", () => {
      const url = (document.getElementById("v2InspectUrlInput")?.value || "").trim();
      if (!url) return toast("请先粘贴链接");
      openVisualInspector(url);
    });

    // File dropzone
    const dz = document.getElementById("v2FileDropzone");
    const fi = document.getElementById("v2FileInput");
    if (dz && fi) {
      dz.addEventListener("click", () => fi.click());
      dz.addEventListener("dragover", (ev) => { ev.preventDefault(); dz.classList.add("dragover"); });
      dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
      dz.addEventListener("drop", (ev) => {
        ev.preventDefault();
        dz.classList.remove("dragover");
        if (ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0]) {
          handleDroppedFile(ev.dataTransfer.files[0]);
        }
      });
      fi.addEventListener("change", () => {
        if (fi.files && fi.files[0]) handleDroppedFile(fi.files[0]);
        fi.value = "";
      });
    }

    // Channels & Range
    document.getElementById("v2LoadChannelsBtn")?.addEventListener("click", () => loadV2Channels(false));
    document.getElementById("v2FetchChannelPostsBtn")?.addEventListener("click", () => fetchV2ChannelPosts(false));
    document.getElementById("v2ChannelLoadMoreBtn")?.addEventListener("click", () => fetchV2ChannelPosts(true));
    document.getElementById("v2ToggleRangePanelBtn")?.addEventListener("click", () => {
      const p = document.getElementById("v2RangeBuilderPanel");
      if (p) p.style.display = p.style.display === "none" ? "" : "none";
    });
    document.getElementById("v2RangeMode")?.addEventListener("change", (ev) => {
      const m = ev.target.value;
      document.getElementById("v2RangeIdInputs").style.display = m === "id" ? "inline-flex" : "none";
      document.getElementById("v2RangeDateInputs").style.display = m === "date" ? "inline-flex" : "none";
      document.getElementById("v2RangeAnchorInputs").style.display = m === "anchor" ? "inline-flex" : "none";
    });
    document.getElementById("v2RunRangeFetchBtn")?.addEventListener("click", fetchV2ChannelRange);

    // Saved Messages
    document.getElementById("v2ScanSavedBtn")?.addEventListener("click", scanV2SavedMessages);
    document.getElementById("v2SavedCatFilter")?.addEventListener("change", renderFilteredSaved);

    // Search
    document.getElementById("v2RunSearchBtn")?.addEventListener("click", () => runV2Search());
    document.getElementById("v2SearchKwInput")?.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") runV2Search();
    });

    // Subscriptions
    document.getElementById("v2CheckAllSubsBtn")?.addEventListener("click", () => checkV2Subscriptions(""));
    document.getElementById("v2AddSubRuleBtn")?.addEventListener("click", async () => {
      const chat = (document.getElementById("v2SubChatInput")?.value || "").trim();
      if (!chat) return toast("请输入要追更的频道");
      const res = await req("/api/subscriptions", {
        method: "POST",
        body: JSON.stringify({
          chat,
          keywords: (document.getElementById("v2SubKwInput")?.value || "").trim(),
          exclude_keywords: (document.getElementById("v2SubExInput")?.value || "").trim(),
          min_resolution: document.getElementById("v2SubResSelect")?.value || "",
          auto_action: document.getElementById("v2SubActionSelect")?.value || "cart",
        }),
      });
      if (res && res.ok) {
        toast("已添加追更规则");
        loadV2Subscriptions();
      } else {
        toast((res && res.error) || "添加失败");
      }
    });

    // Cart Bar & Cart View
    document.getElementById("v2BarOpenCartBtn")?.addEventListener("click", () => switchV2View("cart"));
    document.getElementById("v2BarQuickCommitBtn")?.addEventListener("click", commitCartDownload);
    document.getElementById("v2CartCommitBtn")?.addEventListener("click", commitCartDownload);
    document.getElementById("v2CartUndoBtn")?.addEventListener("click", async () => {
      const r = await req("/api/cart/undo", { method: "POST", body: "{}" });
      if (r && r.ok && r.cart) {
        v2State.inspector.cartUndoAvailable = Boolean(r.cart.can_undo);
        v2State.cart = r.cart;
        renderCartBar(r.cart);
        renderCartView(r.cart);
        toast(r.message || "已撤销最近一次清单改动");
      } else {
        toast((r && r.error) || "暂无可撤销的清单操作");
      }
    });
    document.getElementById("v2CartCheckAllBtn")?.addEventListener("click", async () => {
      v2State.inspector.cartUndoAvailable = true;
      const r = await req("/api/cart/toggle", { method: "POST", body: JSON.stringify({ all: true, checked: true }) });
      if (r && r.ok) { v2State.cart = r.cart; renderCartBar(r.cart); renderCartView(r.cart); }
    });
    document.getElementById("v2CartUncheckAllBtn")?.addEventListener("click", async () => {
      v2State.inspector.cartUndoAvailable = true;
      const r = await req("/api/cart/toggle", { method: "POST", body: JSON.stringify({ all: true, checked: false }) });
      if (r && r.ok) { v2State.cart = r.cart; renderCartBar(r.cart); renderCartView(r.cart); }
    });
    document.getElementById("v2CartClearBtn")?.addEventListener("click", async () => {
      v2State.inspector.cartUndoAvailable = true;
      const r = await req("/api/cart/remove", { method: "POST", body: JSON.stringify({ all: true }) });
      if (r && r.ok) { v2State.cart = r.cart; renderCartBar(r.cart); renderCartView(r.cart); }
    });
    document.getElementById("v2CartSavePlanBtn")?.addEventListener("click", async () => {
      const name = window.prompt("为当前待下载方案命名：", `清单方案_${new Date().toISOString().slice(0, 10)}`);
      if (name === null) return;
      const r = await req("/api/cart/plans/save", { method: "POST", body: JSON.stringify({ name }) });
      if (r && r.ok) {
        v2State.plans = r.plans || [];
        renderSavedPlans();
        toast(`已保存方案「${r.plan.name}」`);
      }
    });
    document.getElementById("v2CartExportPlanBtn")?.addEventListener("click", async () => {
      const r = await req("/api/cart/plans/save", { method: "POST", body: JSON.stringify({ name: `导出方案_${new Date().toISOString().slice(0, 10)}` }) });
      if (r && r.ok && r.export_payload) {
        const blob = new Blob([JSON.stringify(r.export_payload, null, 2)], { type: "application/json;charset=utf-8" });
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = `${r.plan.name}.tgcart.json`;
        a.click();
        toast("已导出 .tgcart.json 下载方案文件");
      }
    });

    // Missing Episodes
    document.getElementById("v2ScanMissingBtn")?.addEventListener("click", loadMissingEpisodes);

    // Inspector Modal Actions
    document.getElementById("v2InspCloseBtn")?.addEventListener("click", closeVisualInspector);
    document.getElementById("v2InspectorModal")?.addEventListener("click", (ev) => {
      if (ev.target && ev.target.id === "v2InspectorModal") closeVisualInspector();
    });
    document.getElementById("v2InspAddCartBtn")?.addEventListener("click", async () => {
      const insp = v2State.inspector;
      const snap = insp.snapshot;
      if (!snap) return;
      const stats = computeInspectorStats(insp);
      if (isSnapshotCommentsUnverified(snap) && !insp.mainOnlyConfirmed) {
        return toast("评论区未核实，请先「重试评论」或明确勾选「仅存主帖」");
      }
      if (stats.hiddenSelectedCount > 0) {
        const ok = window.confirm(`注意：当前筛选条件隐藏了 ${stats.hiddenSelectedCount} 个已勾选文件（共 ${stats.selectedCount} 个文件将被锁定加入清单）。确认继续？`);
        if (!ok) return;
      }
      const chosenSequels = insp.selectedSequelUrls ? [...insp.selectedSequelUrls] : [];
      const payload = {
        snapshot_id: snap.snapshot_id,
        selected_item_ids: [...insp.selectedIds],
        scope: insp.mainOnlyConfirmed ? "main_only" : insp.scope,
        custom_title: (document.getElementById("v2InspTitleInput")?.value || "").trim(),
        category_override: document.getElementById("v2InspCategorySelect")?.value || "auto",
        cart_id: insp.editingCartId || undefined,
        follow_sequels: chosenSequels.length > 0,
        selected_sequel_urls: chosenSequels,
        reconfirmed_diff: Boolean(insp.reconfirmedDiff),
      };
      if (insp.mainOnlyConfirmed) {
        payload.scope_override = "main_only";
        payload.confirm_main_only = true;
      }
      const res = await req("/api/cart/add", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      if (!res || !res.ok) return toast((res && res.error) || "加入清单失败");
      v2State.inspector.cartUndoAvailable = true;
      v2State.cart = res.cart;
      renderCartBar(res.cart);
      renderCartView(res.cart);
      closeVisualInspector();
      toast(`🛒 已锁定 ${stats.selectedCount} 个文件并加入待下载清单！`);
    });

    document.getElementById("v2InspDirectDlBtn")?.addEventListener("click", async () => {
      const insp = v2State.inspector;
      const snap = insp.snapshot;
      if (!snap) return;
      const stats = computeInspectorStats(insp);
      if (isSnapshotCommentsUnverified(snap) && !insp.mainOnlyConfirmed) {
        return toast("评论区未核实，请先「重试评论」或明确勾选「仅存主帖」");
      }
      if (stats.hiddenSelectedCount > 0) {
        const ok = window.confirm(`隐藏项提醒：当前有 ${stats.hiddenSelectedCount} 个已勾选文件被筛选隐藏，本次将锁定下载共 ${stats.selectedCount} 个文件。确认立即下载？`);
        if (!ok) return;
      }
      const chosenSequels = insp.selectedSequelUrls ? [...insp.selectedSequelUrls] : [];
      const payload = {
        snapshot_id: snap.snapshot_id,
        selected_item_ids: [...insp.selectedIds],
        scope: insp.mainOnlyConfirmed ? "main_only" : insp.scope,
        custom_title: (document.getElementById("v2InspTitleInput")?.value || "").trim(),
        category_override: document.getElementById("v2InspCategorySelect")?.value || "auto",
        follow_sequels: chosenSequels.length > 0,
        selected_sequel_urls: chosenSequels,
        reconfirmed_diff: Boolean(insp.reconfirmedDiff),
      };
      if (insp.mainOnlyConfirmed) {
        payload.scope_override = "main_only";
        payload.confirm_main_only = true;
      }
      const res = await req("/api/inspect/direct-download", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      if (!res || !res.ok) return toast((res && res.error) || "启动锁定下载失败");
      closeVisualInspector();
      toast(`🔒 已锁定 ${res.locked_count} 个文件并启动下载（快照 #${(res.manifest_hash || "").slice(0, 8)}）`);
      switchV2View("jobs");
    });

    // Lightbox & Esc key
    document.getElementById("v2LightboxClose")?.addEventListener("click", closeLightbox);
    document.getElementById("v2Lightbox")?.addEventListener("click", (ev) => {
      if (ev.target && ev.target.id === "v2Lightbox") closeLightbox();
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        if (document.getElementById("v2Lightbox")?.classList.contains("open")) {
          closeLightbox();
        } else if (document.getElementById("v2Demo30Modal")?.classList.contains("open")) {
          if (window.V2Studio) window.V2Studio.closeDemo30Modal(false);
        } else if (v2State.inspector.open) {
          closeVisualInspector();
        }
      }
    });
  }

  function updateClipModeBtn(mode) {
    const btn = document.getElementById("v2ClipModeToggleBtn");
    if (!btn) return;
    btn.textContent = mode === "cart" ? "📋 剪贴板：进待选清单" : "📋 剪贴板：快捷直下";
  }

  function syncBadgesFromLegacyStatus() {
    const st = window.appStatus;
    if (!st) return;
    if (st.read_only) {
      document.body.classList.add("v2-readonly");
      if (v2State.inspector.open) closeVisualInspector();
      if (window.V2Studio && typeof window.V2Studio.closeDemo30Modal === "function") {
        window.V2Studio.closeDemo30Modal(false);
      }
      switchV2View("library");
      return;
    }
    document.body.classList.remove("v2-readonly");
    if (st.cart_summary) {
      renderCartBar(st.cart_summary);
    }
    if (st.config && st.config.clipboard_mode) {
      updateClipModeBtn(st.config.clipboard_mode);
    }
    const libBadge = document.getElementById("v2NavLibBadge");
    if (libBadge && st.library_summary) {
      const total = Number(st.library_summary.total_comics || 0);
      libBadge.style.display = total > 0 ? "" : "none";
      libBadge.textContent = String(total);
    }
    const legacyJobsBadge = document.getElementById("activeJobsBadge");
    const v2JobsBadge = document.getElementById("v2NavJobsBadge");
    if (legacyJobsBadge && v2JobsBadge) {
      const txt = (legacyJobsBadge.textContent || "0").trim();
      const n = Number(txt || 0);
      v2JobsBadge.style.display = n > 0 ? "" : "none";
      v2JobsBadge.textContent = txt;
      v2JobsBadge.className = "v2-nav-badge accent";
    }
    syncLoginUi(st);
  }

  function renderHomeLoginDrawer(statusObj) {
    const drawer = document.getElementById("v2HomeLoginDrawer");
    const sum = document.getElementById("v2HomeLoginSummary");
    const body = document.getElementById("v2HomeLoginDrawerBody");
    if (!drawer || !sum || !body) return;
    const info = getUnifiedLoginInfo(statusObj);
    const tdl = info.tdl;
    const tl = info.telethon;
    if (tdl.code === "logged_in") {
      drawer.style.display = "none";
      return;
    }
    drawer.style.display = "";
    sum.textContent = `🔐 Telegram 登录（tdl：${tdl.pillText} · ${tl.text}）— 点击展开登录/重试，离线示例无需登录`;
    body.innerHTML = `
      <span style="color:var(--text-soft);flex:1 1 220px;">${esc(tdl.bannerDetail || tdl.channelHint)}</span>
      ${tdl.showLoginActions ? `<button type="button" class="btn xs primary" id="v2HomeDrawerQrBtn">📷 扫码登录</button>` : ""}
      ${tdl.showRetry ? `<button type="button" class="btn xs" id="v2HomeDrawerVerifyBtn">🔄 重新验证</button>` : ""}
      <button type="button" class="btn xs success" id="v2HomeDrawerDemoBtn">⚡ 免登录示例</button>
    `;
    document.getElementById("v2HomeDrawerQrBtn")?.addEventListener("click", () => {
      if (typeof window.launchLogin === "function") window.launchLogin("qr");
    });
    document.getElementById("v2HomeDrawerVerifyBtn")?.addEventListener("click", () => {
      if (typeof window.verifyLogin === "function") window.verifyLogin();
    });
    document.getElementById("v2HomeDrawerDemoBtn")?.addEventListener("click", () => {
      if (window.V2Studio) window.V2Studio.openDemo30Modal("album_120");
      else openVisualInspector("trial://qingkong", { demo: true });
    });
  }

  function syncLoginUi(statusObj) {
    renderChannelLoginBar(statusObj);
    renderHomeLoginDrawer(statusObj);
  }

  // Bridge legacy `switchTab('library'|'download')` calls to v2 shell cleanly
  function hookLegacyTabSwitcher() {
    if (typeof window.switchTab === "function") {
      const origSwitch = window.switchTab;
      window.switchTab = function (tab) {
        origSwitch(tab);
        if (tab === "library" && v2State.view !== "library") switchV2View("library");
        else if (tab === "download" && v2State.view === "library") switchV2View("jobs");
      };
    }
  }

  function boot() {
    if (typeof document === "undefined") return;
    buildShellDom();
    hookLegacyTabSwitcher();
    if (!isReadOnlyMode()) {
      loadCart();
      refreshHomeHub();
    } else {
      document.body.classList.add("v2-readonly");
      switchV2View("library");
    }
    setInterval(syncBadgesFromLegacyStatus, 2500);
    setTimeout(syncBadgesFromLegacyStatus, 600);
  }

  // Export testable pure helpers & API
  const exported = {
    V2_NAV_ITEMS,
    TEN_ENTRIES,
    v2State,
    isReadOnlyMode,
    getFilteredInspectorItems,
    computeInspectorStats,
    extractUnifiedLinks,
    isSnapshotCommentsUnverified,
    buildUnverifiedHeadline,
    isItemSafeCover,
    buildConfirmationSummary,
    getUnifiedLoginInfo,
    syncLoginUi,
    switchV2View,
    openVisualInspector,
    closeVisualInspector,
    applyInspectorScope,
    runUnifiedBatchInspect,
    loadCart,
    runV2Search,
    loadMissingEpisodes,
    boot,
  };

  if (typeof window !== "undefined") {
    window.V2Browser = exported;
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", boot);
    } else {
      boot();
    }
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})();
