/* ==========================================================================
   tg-comic-dl v2.1 — Intelligent Studio, 30s Real-Component Demo,
   Chinese Intent Command Console, Catalog Organizer, Budget Offline Pack,
   Old-Book Repair, Reversible Channel Habits & Redacted Share Exporter.
   100% offline native JS; zero remote dependencies.
   ========================================================================== */
(function () {
  "use strict";

  const INTENT_PRESETS = [
    "把我昨天收藏里的漫画整理一下，只收没下过的，封面单独放。",
    "这个频道最近 30 天的课程视频，只要 1080p 以上，排除预告和剪辑，每集保留一个版本。",
    "只下这个帖子的评论正文，不要主帖。管理员后来补的 24 页也要。",
    "我有第 1 到 12 话，查一下中间少了什么，繁中版和简中版分开。",
    "明天通勤 2 GB，先装我在看的两部漫画，装不下整话就留到下次。",
    "把昨天失败的任务补完，已经成功的别再下。PDF 失败只重做 PDF。",
    "今晚 23 点后下载收藏夹里这本小说的 EPUB，找不到 EPUB 先问我。",
    "只看有哪些更新，不要下载。",
  ];

  const studioState = {
    demoSession: null,
    demoReaderPage: null,
    activeStudioTab: "intent",
    lastIntentResult: null,
    lastCatalogResult: null,
    lastOfflineResult: null,
    habits: [],
    schedule: null,
    dropFolder: null,
  };

  function isReadOnlyMode() {
    if (typeof window !== "undefined" && window.appStatus && window.appStatus.read_only) return true;
    if (typeof document !== "undefined" && document.body && (document.body.classList.contains("v2-readonly") || document.body.classList.contains("read-only"))) {
      return true;
    }
    return false;
  }

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function toast(msg) {
    if (typeof window !== "undefined" && typeof window.showToast === "function") window.showToast(msg);
  }

  async function req(url, opts) {
    if (typeof window !== "undefined" && typeof window.api === "function") return await window.api(url, opts);
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json" },
      ...(opts || {}),
    });
    return await res.json();
  }

  async function postWithFallback(primaryUrl, fallbackUrl, payload) {
    const body = JSON.stringify(payload || {});
    let res = null;
    try {
      res = await req(primaryUrl, { method: "POST", body });
    } catch {
      res = null;
    }
    const errStr = String((res && res.error) || "");
    const isAuthBlocked = /403|forbidden|只读|未授权|权限/i.test(errStr);
    const shouldFallback = !res || (!res.ok && !isAuthBlocked && (!errStr || /404|not found|未知接口|unsupported/i.test(errStr)));
    if (shouldFallback && fallbackUrl) {
      try {
        res = await req(fallbackUrl, { method: "POST", body });
      } catch {
        // preserve prior failure
      }
    }
    return res;
  }

  function formatCommutePackViewModel(res) {
    const data = res && typeof res === "object" ? res : {};
    const selected = (Array.isArray(data.selected) ? data.selected : []).map((s) => ({
      ...s,
      selection_reason: String(
        s.selection_reason || s.reason || (s.is_reading ? "在读作品优先，预算内整话装入" : "按预算与优先级整话装入")
      ),
    }));
    const alreadyRead = (Array.isArray(data.already_read) ? data.already_read : (Array.isArray(data.excluded_read) ? data.excluded_read : [])).map((r) => ({
      ...r,
      reason: String(r.reason || r.skip_reason || "本地已读完，默认排除以节省通勤空间"),
    }));
    const unknownItems = Array.isArray(data.unknown_pending)
      ? data.unknown_pending
      : (Array.isArray(data.unknown_size_items) ? data.unknown_size_items : []);
    const unknownCount = Number(data.unknown_size_count != null ? data.unknown_size_count : unknownItems.length);
    const skipped = Array.isArray(data.skipped) ? data.skipped : [];
    return {
      selected,
      alreadyRead,
      unknownItems,
      unknownCount,
      skipped,
      autoDownloadTriggered: Boolean(data.auto_download_triggered || data.auto_queued),
      requiresConfirm: data.requires_confirm !== false,
      usedRealSources: Boolean(data.used_real_sources),
      demoFallbackUsed: Boolean(data.demo_fallback_used),
      unitNote: String(data.unit_note || "1 GiB = 1024 MiB"),
      summary: String(data.summary || ""),
    };
  }

  const _CLIENT_LEAK_PATTERNS = [
    { re: /https?:\/\/(?:t\.me|telegram\.me|telegram\.dog|telegra\.ph|graph\.org|teletype\.in)\/\S+/i, label: "Telegram/外链URL" },
    { re: /tg:\/\/\S+/i, label: "tg://深链" },
    { re: /[A-Za-z]:[\\/][^\s"'<>|]+/, label: "Windows本机目录路径" },
    { re: /\/(?:Users|home|mnt|var|tmp|opt|etc)\/[^\s"'<>|]+/, label: "POSIX本机路径" },
    { re: /(?:\+\d{1,3}[-\s]?)?\b1[3-9]\d{9}\b|\+\d{8,15}/, label: "手机号" },
    { re: /(?:socks5h?|socks4):\/\/[^\s"']+/i, label: "代理地址/凭据" },
    { re: /(?:api_hash|bot_token|session|password|passwd|secret)\s*[:=]\s*(?!\[已脱敏)[^\s,;'"}\]]+/i, label: "敏感凭据" },
  ];

  function verifyRedactedExportSafety(res) {
    const data = res && typeof res === "object" ? res : {};
    const preview = String(data.preview_text || "");
    const payloadStr = data.payload ? JSON.stringify(data.payload) : "";
    const combined = `${preview}\n${payloadStr}`;
    const leaks = [];
    for (const pat of _CLIENT_LEAK_PATTERNS) {
      if (pat.re.test(combined)) leaks.push(pat.label);
    }
    const redactedFields = Array.isArray(data.redacted_fields)
      ? data.redacted_fields
      : (data.payload && Array.isArray(data.payload.redacted_fields) ? data.payload.redacted_fields : []);
    const serverVerified = data.privacy_verified !== false && Number(data.leaks_detected || 0) === 0;
    const safe = Boolean(data.ok) && serverVerified && leaks.length === 0;
    return {
      safe,
      leaks,
      redactedFields,
      serverLeaksDetected: Number(data.leaks_detected || 0),
    };
  }

  /* ------------------------------------------------------------------------
     1. Offline Zero-Login Isolated Demo Sandbox Modal (T24: /api/demo/* + /api/demo30/*)
     ------------------------------------------------------------------------ */
  function ensureDemo30ModalDom() {
    if (typeof document === "undefined" || document.getElementById("v2Demo30Modal")) return;
    const modal = document.createElement("div");
    modal.id = "v2Demo30Modal";
    modal.className = "v2-modal-backdrop";
    modal.setAttribute("role", "dialog");
    modal.setAttribute("aria-modal", "true");
    modal.innerHTML = `
      <div class="v2-inspector-dialog" style="width:min(980px,96vw);">
        <div class="v2-insp-header">
          <div>
            <div style="font-size:17px;font-weight:700;">⚡ 离线可核验补页示例（免登录 · 真实核验与打包组件）</div>
            <div class="hint" style="margin:4px 0 0;">
              体验「2 张封面 → 120 页正文（第 57 页复用）→ 仅补第 73 页 → 核验后阅读」，全程运行于独立临时沙箱。
            </div>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button id="v2Demo30CleanupCloseBtn" type="button" class="btn xs danger">🚪 退出示例</button>
            <button id="v2Demo30CloseBtn" type="button" class="btn xs ghost">✕ 暂存收起</button>
          </div>
        </div>
        <div id="v2DemoSandboxBanner" class="v2-demo-sandbox-banner">
          <span>🛡 离线示例隔离模式（不写实库 · 不写任务历史 · 无需登录 Telegram）</span>
          <span class="v2-demo-sandbox-pills">
            <span class="v2-chip done">独立沙箱</span>
            <span class="v2-chip">实库写入: 0</span>
            <span class="v2-chip">网络消耗: 0</span>
          </span>
        </div>
        <div style="padding:12px 20px 0;display:flex;flex-wrap:wrap;gap:7px;" id="v2Demo30Tabs">
          <button type="button" class="v2-studio-tab active" data-demo30-scene="album_120">① 评论区 120 页 + 补第 73 页</button>
          <button type="button" class="v2-studio-tab" data-demo30-scene="blocked">② 评论区无权限（拒报完成）</button>
          <button type="button" class="v2-studio-tab" data-demo30-scene="single_comment">③ 指定评论 #555（不扩组）</button>
          <button type="button" class="v2-studio-tab" data-demo30-scene="article_button">④ 按钮外链正文（需确认）</button>
        </div>
        <div id="v2Demo30Body" class="v2-insp-body"></div>
      </div>
    `;
    document.body.appendChild(modal);

    modal.addEventListener("click", (ev) => {
      if (ev.target && ev.target.id === "v2Demo30Modal") closeDemo30Modal(false);
    });
    document.getElementById("v2Demo30CloseBtn")?.addEventListener("click", () => closeDemo30Modal(false));
    document.getElementById("v2Demo30CleanupCloseBtn")?.addEventListener("click", () => exitDemoSandbox());
    modal.querySelectorAll("[data-demo30-scene]").forEach((btn) => {
      btn.addEventListener("click", () => startDemo30Scenario(btn.dataset.demo30Scene));
    });
  }

  async function openDemo30Modal(scenarioId = "album_120") {
    if (isReadOnlyMode()) {
      toast("当前处于局域网只读阅读模式，未开放离线示例或跨端管理操作。");
      return { ok: false, read_only_blocked: true };
    }
    ensureDemo30ModalDom();
    const modal = typeof document !== "undefined" ? document.getElementById("v2Demo30Modal") : null;
    if (modal) modal.classList.add("open");
    return await startDemo30Scenario(scenarioId);
  }

  async function exitDemoSandbox(explicitSessionId) {
    const modal = typeof document !== "undefined" ? document.getElementById("v2Demo30Modal") : null;
    if (modal) modal.classList.remove("open");
    const sid = explicitSessionId || (studioState.demoSession && studioState.demoSession.session_id) || "";
    studioState.demoReaderPage = null;
    if (isReadOnlyMode()) {
      studioState.demoSession = null;
      return { ok: false, read_only_blocked: true };
    }
    const res = await postWithFallback("/api/demo/exit", "/api/demo30/cleanup", sid ? { session_id: sid } : {});
    studioState.demoSession = null;
    toast("已退出示例并清理独立沙箱，未写入任何真实图库或任务历史。");
    return res || { ok: true };
  }

  async function closeDemo30Modal(cleanup = false) {
    if (cleanup) return await exitDemoSandbox();
    const modal = typeof document !== "undefined" ? document.getElementById("v2Demo30Modal") : null;
    if (modal) modal.classList.remove("open");
    studioState.demoReaderPage = null;
    return { ok: true, closed: true };
  }

  async function startDemo30Scenario(scenarioId = "album_120") {
    if (isReadOnlyMode()) {
      toast("当前处于局域网只读阅读模式，未开放离线示例操作。");
      return { ok: false, read_only_blocked: true };
    }
    studioState.demoReaderPage = null;
    if (typeof document !== "undefined") {
      document.querySelectorAll("#v2Demo30Tabs [data-demo30-scene]").forEach((b) => {
        b.classList.toggle("active", b.dataset.demo30Scene === scenarioId);
      });
    }
    const body = typeof document !== "undefined" ? document.getElementById("v2Demo30Body") : null;
    if (body) body.innerHTML = `<div class="empty" style="padding:30px;">⏳ 正在初始化离线示例隔离沙箱...</div>`;
    const res = await postWithFallback("/api/demo/start", "/api/demo30/start", { scenario: scenarioId });
    if (!res || !res.ok) {
      if (body) body.innerHTML = `<div class="v2-alert-banner danger">❌ ${esc((res && res.error) || "启动演示失败")}</div>`;
      return res || { ok: false };
    }
    studioState.demoSession = res.session;
    renderDemo30Body();
    return res;
  }

  function renderDemo30Body() {
    const sess = studioState.demoSession;
    const body = typeof document !== "undefined" ? document.getElementById("v2Demo30Body") : null;
    if (!sess || !body) return;

    const recon = sess.reconciliation;
    const deliv = sess.delivery_status;
    const selectedGroups = new Set(sess.selected_group_ids || []);
    const ambiguity = (sess.groups || []).find((g) => g.ambiguity_question);
    const isIsolated = sess.isolated_sandbox !== false && sess.writes_real_library !== true;

    const slotStates = (recon && recon.slot_states) ? recon.slot_states.filter((s) => !s.is_cover) : [];
    const slotMapHtml = slotStates.length
      ? `
        <div>
          <div style="display:flex;justify-content:space-between;font-size:12.5px;">
            <strong>📖 正文阅读顺序逐页核验图（独立沙箱落盘状态）</strong>
            <span style="color:var(--tg-muted);">已核验 ${recon.body_verified} / ${recon.body_total} 页${recon.reused_count ? `（复用 ${recon.reused_count} 页）` : ""}</span>
          </div>
          <div class="v2-slot-map" role="img" aria-label="逐页核验状态图">
            ${slotStates.map((s) => `<i class="${esc(s.status)}" title="第 ${s.slot_index} 页 · ${s.status === "verified" ? "已核验" : s.status === "reused" ? "本地复用" : "需补取"}"></i>`).join("")}
          </div>
          <div class="v2-slot-legend">
            <span><i></i>待取</span>
            <span><i class="reused"></i>本地复用（第 57 页）</span>
            <span><i class="verified"></i>已核验</span>
            <span><i class="missing"></i>需补取（如第 73 页）</span>
          </div>
        </div>
      `
      : "";

    const delivery3ColHtml = deliv
      ? `
        <div class="v2-delivery-3col">
          <div class="v2-delivery-box">
            <div style="color:var(--tg-muted);font-size:11.5px;">① 来源检查</div>
            <strong>${esc(deliv.source_check.label)}</strong>
          </div>
          <div class="v2-delivery-box">
            <div style="color:var(--tg-muted);font-size:11.5px;">② 所选文件核验</div>
            <strong>${deliv.selected_files.verified} / ${deliv.selected_files.expected} 项（复用 ${deliv.selected_files.reused} · 新下 ${deliv.selected_files.new_downloaded}）</strong>
          </div>
          <div class="v2-delivery-box">
            <div style="color:var(--tg-muted);font-size:11.5px;">③ 归档与 ComicInfo.xml</div>
            <strong>${deliv.packaging.cbz_verified ? "✅ CBZ 校验通过" : (deliv.full_book_complete ? "已保存原件" : "未标记整本完成")}</strong>
          </div>
        </div>
      `
      : "";

    const maxPage = Math.max(1, Number((recon && (recon.body_total || recon.verified_total)) || 1));
    const readerPage = studioState.demoReaderPage != null ? Math.max(1, Math.min(maxPage, Number(studioState.demoReaderPage) || 1)) : null;
    const demoReaderHtml = readerPage != null
      ? `
        <div id="v2DemoReaderBox" class="v2-demo-reader-box">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <strong>📖 沙箱内嵌阅读器 · 第 ${readerPage} / ${maxPage} 页（隔离读取，未写入真实图库）</strong>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
              <button type="button" class="btn xs ghost" id="v2DemoRdPrevBtn" ${readerPage <= 1 ? "disabled" : ""}>◀ 上一页</button>
              <button type="button" class="btn xs ghost" id="v2DemoRdNextBtn" ${readerPage >= maxPage ? "disabled" : ""}>下一页 ▶</button>
              ${maxPage >= 57 ? `<button type="button" class="btn xs" data-demo-jump="57">第57页(复用)</button>` : ""}
              ${maxPage >= 73 ? `<button type="button" class="btn xs primary" data-demo-jump="73">第73页(补取)</button>` : ""}
              <button type="button" class="btn xs ghost" id="v2DemoRdHideBtn">收起预览</button>
              <button type="button" class="btn xs danger" id="v2DemoRdExitBtn">🚪 退出示例</button>
            </div>
          </div>
          <div class="v2-demo-reader-stage">
            <img id="v2DemoRdImg" src="/api/demo/page/${encodeURIComponent(sess.session_id)}/${Math.max(0, readerPage - 1)}" alt="沙箱示例第 ${readerPage} 页" />
            <div class="hint" id="v2DemoRdCaption">仅从临时演示沙箱读取第 ${readerPage} 页，不污染真实媒体库与阅读进度。</div>
          </div>
        </div>
      `
      : "";

    body.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;flex-wrap:wrap;">
        <div>
          <div style="font-size:12px;color:var(--sky);font-weight:700;">${esc(sess.meta.source)} · 离线示例隔离沙箱（${isIsolated ? "不写实库 · 不写任务历史" : "试用隔离空间"}）</div>
          <h3 style="margin:2px 0 6px;font-size:17px;">${esc(sess.meta.title)}</h3>
          <p class="hint" style="margin:0;">${esc(sess.meta.note)}</p>
        </div>
        <span class="v2-chip ${deliv && !deliv.full_book_complete ? "warn" : "info"}">${esc(sess.meta.badge)}</span>
      </div>

      ${ambiguity && !sess.locked ? `
        <div class="v2-alert-banner info">
          <span>💬 <strong>歧义确认</strong>：${esc(ambiguity.ambiguity_question)}</span>
          <label style="font-size:12px;display:inline-flex;align-items:center;gap:5px;">
            <input type="checkbox" id="v2Demo30RememberRule" /> 仅演示确认（不改动实库规则）
          </label>
        </div>
      ` : ""}

      <div style="display:flex;gap:8px;overflow-x:auto;padding:2px 0;">
        ${(sess.sample_thumbs || []).slice(0, 6).map((t) => `
          <div class="v2-thumb-tile" style="width:84px;flex:0 0 84px;">
            <img src="${esc(t.thumb_url)}" style="width:84px;height:106px;" alt="${esc(t.filename)}" />
            <div class="v2-thumb-caption">${t.slot_index ? `第${t.slot_index}页` : "封面"}</div>
          </div>
        `).join("")}
      </div>

      <div>
        ${(sess.groups || []).map((g) => `
          <label class="v2-group-row" style="margin-bottom:6px;">
            <input type="checkbox" data-demo30-group="${esc(g.id)}" ${selectedGroups.has(g.id) ? "checked" : ""} ${sess.locked ? "disabled" : ""} />
            <div>
              <strong>${esc(g.title)}</strong>
              <div style="font-size:11.5px;color:var(--tg-muted);">${esc(g.subtitle)}</div>
            </div>
            <span class="v2-chip">${g.count} 项</span>
            <span></span>
          </label>
        `).join("")}
      </div>

      <div class="v2-form-row" style="margin:4px 0;">
        <label style="font-size:12.5px;display:inline-flex;align-items:center;gap:6px;">
          本轮最多新存文件（0=不限）：
          <input id="v2Demo30Limit" class="v2-input" type="number" min="0" max="999" value="${sess.file_limit || 0}" style="width:84px;padding:4px 8px;" ${sess.locked ? "disabled" : ""} />
        </label>
        ${sess.scenario_id === "album_120" ? `
          <label style="font-size:12.5px;display:inline-flex;align-items:center;gap:6px;">
            <input id="v2Demo30Damage73" type="checkbox" ${sess.simulate_page73_damage ? "checked" : ""} ${sess.locked ? "disabled" : ""} />
            模拟第 73 页坏图校验失败（体验一键只补 1 页）
          </label>
        ` : ""}
      </div>

      ${delivery3ColHtml}
      ${slotMapHtml}
      ${demoReaderHtml}

      ${deliv ? `
        <div class="v2-alert-banner ${deliv.full_book_complete ? "info" : "warn"}">
          <div>
            <strong>${esc(deliv.headline)}</strong>
            ${sess.elapsed_sec ? `<div style="font-size:11.5px;color:var(--tg-muted);margin-top:2px;">本次真实校验与打包耗时 ${sess.elapsed_sec} 秒 · 复用节省 ${Math.round((sess.reused_saved_bytes || 0) / 1024)} KB · 实库写入 0</div>` : ""}
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            ${deliv.primary_action ? `<button type="button" class="btn primary sm" id="v2Demo30PrimaryActionBtn" data-act="${esc(deliv.primary_action.id)}">${esc(deliv.primary_action.label)}</button>` : ""}
            ${deliv.secondary_action ? `<button type="button" class="btn sm" id="v2Demo30SecondaryActionBtn" data-act="${esc(deliv.secondary_action.id)}">${esc(deliv.secondary_action.label)}</button>` : ""}
            <button type="button" class="btn xs danger" id="v2Demo30FooterExitBtn">🚪 退出示例</button>
          </div>
        </div>
      ` : `
        <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
          <button type="button" class="btn primary" id="v2Demo30StartRunBtn">🔒 锁定清单并执行沙箱校验</button>
          <button type="button" class="btn ghost sm" id="v2Demo30ResetBtn">重置本场景</button>
          <button type="button" class="btn danger sm" id="v2Demo30FooterExitBtn">🚪 退出示例</button>
        </div>
      `}
    `;

    document.getElementById("v2Demo30FooterExitBtn")?.addEventListener("click", () => exitDemoSandbox());
    document.getElementById("v2DemoRdExitBtn")?.addEventListener("click", () => exitDemoSandbox());
    document.getElementById("v2DemoRdHideBtn")?.addEventListener("click", () => {
      studioState.demoReaderPage = null;
      renderDemo30Body();
    });
    document.getElementById("v2DemoRdPrevBtn")?.addEventListener("click", () => {
      studioState.demoReaderPage = Math.max(1, (studioState.demoReaderPage || 1) - 1);
      renderDemo30Body();
    });
    document.getElementById("v2DemoRdNextBtn")?.addEventListener("click", () => {
      studioState.demoReaderPage = Math.min(maxPage, (studioState.demoReaderPage || 1) + 1);
      renderDemo30Body();
    });
    body.querySelectorAll("[data-demo-jump]").forEach((btn) => {
      btn.addEventListener("click", () => {
        studioState.demoReaderPage = Number(btn.dataset.demoJump || 1);
        renderDemo30Body();
      });
    });

    document.getElementById("v2Demo30StartRunBtn")?.addEventListener("click", async () => {
      const checkedGroups = Array.from(body.querySelectorAll("[data-demo30-group]:checked")).map((el) => el.dataset.demo30Group);
      const lim = Number(document.getElementById("v2Demo30Limit")?.value || 0);
      const dmg = document.getElementById("v2Demo30Damage73")?.checked !== false;
      const res = await postWithFallback("/api/demo/run", "/api/demo30/run", {
        session_id: sess.session_id,
        selected_group_ids: checkedGroups,
        file_limit: lim,
        simulate_page73_damage: dmg,
      });
      if (!res || !res.ok) {
        toast((res && res.error) || "请先勾选至少一个分组");
        if (res && res.session) { studioState.demoSession = res.session; renderDemo30Body(); }
        return;
      }
      studioState.demoSession = res.session;
      renderDemo30Body();
    });

    document.getElementById("v2Demo30ResetBtn")?.addEventListener("click", () => startDemo30Scenario(sess.scenario_id));

    const handleDemoAction = async (actId) => {
      if (actId === "repair_missing") {
        const res = await postWithFallback("/api/demo/run", "/api/demo30/run", {
          session_id: sess.session_id,
          repair_missing_only: true,
        });
        if (res && res.ok) {
          studioState.demoSession = res.session;
          toast("✅ 仅补取了第 73 页（1 个文件），独立沙箱 CBZ 与 ComicInfo.xml 校验通过！");
          renderDemo30Body();
        }
      } else if (actId === "lift_quota") {
        const res = await postWithFallback("/api/demo/run", "/api/demo30/run", {
          session_id: sess.session_id,
          lift_quota: true,
        });
        if (res && res.ok) {
          studioState.demoSession = res.session;
          renderDemo30Body();
        }
      } else if (actId === "open_reader" || actId === "read_existing") {
        if (isIsolated || !sess.comic_id) {
          const targetPage = sess.scenario_id === "album_120" && recon && recon.complete ? 73 : (sess.recommended_read_page || 1);
          studioState.demoReaderPage = Math.max(1, Math.min(maxPage, Number(targetPage) || 1));
          renderDemo30Body();
          toast("已在独立沙箱内打开阅读预览（未写入真实媒体库）。");
        } else {
          const cid = sess.comic_id;
          closeDemo30Modal(false);
          if (window.V2Browser) window.V2Browser.switchV2View("library");
          if (cid && typeof window.openReader === "function") {
            setTimeout(() => window.openReader(cid), 150);
          }
        }
      } else if (actId === "check_access") {
        toast("提示：私密讨论组可通过「扫码登录」或配置 Telethon 直连恢复访问。");
      }
    };

    document.getElementById("v2Demo30PrimaryActionBtn")?.addEventListener("click", (e) => handleDemoAction(e.currentTarget.dataset.act));
    document.getElementById("v2Demo30SecondaryActionBtn")?.addEventListener("click", (e) => handleDemoAction(e.currentTarget.dataset.act));
  }

  /* ------------------------------------------------------------------------
     2. Intelligent Studio View (Chinese Intent / Catalog / Offline Pack /
        Old-Book Repair / Habit Rules / Schedule / Drop Folder / Redacted Share)
     ------------------------------------------------------------------------ */
  function buildStudioViewDom() {
    if (typeof document === "undefined") return;
    const content = document.getElementById("v2Content");
    if (!content || document.getElementById("v2ViewStudio")) return;

    const sec = document.createElement("section");
    sec.id = "v2ViewStudio";
    sec.className = "v2-view";
    sec.innerHTML = `
      <div class="v2-section-card">
        <div class="v2-section-head">
          <h3>🧠 智能工作台（中文指令 · 目录整理 · 预算离线包 · 旧书修复 · 可逆规则 · 脱敏导出）</h3>
          <button type="button" class="btn xs success" id="v2StudioOpenDemo30Btn">⚡ 30秒补页演示</button>
        </div>

        <div class="v2-studio-tabs" id="v2StudioTabs">
          <button type="button" class="v2-studio-tab active" data-st-tab="intent">💬 中文意图指令</button>
          <button type="button" class="v2-studio-tab" data-st-tab="catalog">📑 置顶目录整理 (#17)</button>
          <button type="button" class="v2-studio-tab" data-st-tab="offline">🎒 预算离线包 (#35)</button>
          <button type="button" class="v2-studio-tab" data-st-tab="repair">🩹 旧书残缺修复 (#32)</button>
          <button type="button" class="v2-studio-tab" data-st-tab="habits">⚙ 习惯规则 & 定时 & 投递 (#12/#30)</button>
          <button type="button" class="v2-studio-tab" data-st-tab="share">🛡 脱敏导出预览</button>
        </div>

        <!-- PANE 1: Chinese Intent -->
        <div class="v2-studio-pane active" data-st-pane="intent">
          <p class="hint" style="margin-top:0;">
            本地优先确定性解析：用本机时区换算日期，未识别限制全部标黄、绝不默默丢弃「不要 / 仅 / 最多 / 先问我」。「只看更新，不要下载」保证 0 次媒体下载。
          </p>
          <div class="v2-form-row">
            <input id="v2IntentInput" class="v2-input grow" type="text" placeholder="输入中文指令，例如：明天通勤 2 GB，先装我在看的两部漫画，装不下整话就留到下次。" />
            <button id="v2IntentParseBtn" type="button" class="btn primary">🧠 解析生成下载方案</button>
          </div>
          <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:12px;">
            ${INTENT_PRESETS.map((txt, idx) => `
              <button type="button" class="btn xs ghost" data-intent-preset="${idx}" title="${esc(txt)}">例${idx + 1}: ${esc(txt.slice(0, 20))}…</button>
            `).join("")}
          </div>
          <div id="v2IntentResultBox"></div>
        </div>

        <!-- PANE 2: Pinned Catalog Organizer (#17) -->
        <div class="v2-studio-pane" data-st-pane="catalog">
          <p class="hint" style="margin-top:0;">
            粘贴频道置顶目录或合集索引文本，自动提取正文/按钮链接（限一层防循环），与本地资源库比对并严格区分「本地已有 / 明确缺失可补 / 多译本冲突（禁止无确认下载） / 无权限」。
          </p>
          <div class="v2-form-row">
            <input id="v2CatalogSeriesInput" class="v2-input" style="min-width:190px;" placeholder="系列名（可选，如：晴空物语）" />
            <input id="v2CatalogChatInput" class="v2-input" style="min-width:180px;" placeholder="原目录频道（识别跨源链接）" />
            <button id="v2CatalogSampleBtn" type="button" class="btn xs">填入 12 话目录样例</button>
            <button id="v2CatalogRunBtn" type="button" class="btn primary sm">📑 一键整理整套目录</button>
          </div>
          <textarea id="v2CatalogTextInput" rows="5" placeholder="粘贴置顶目录全文（每行含话数标题与 https://t.me/... 链接）"></textarea>
          <div id="v2CatalogResultBox" style="margin-top:12px;"></div>
        </div>

        <!-- PANE 3: Budget Offline Pack (#35 — T19/T23 Real Candidates + Selection Reasons + Already Read + Unknown Size + Redacted Export) -->
        <div class="v2-studio-pane" data-st-pane="offline">
          <p class="hint" style="margin-top:0;">
            默认按本地真实库存、阅读进度与剩余下载额度估算（1 GiB = 1024 MiB）；先扣除已核验复用体积，自动排除已读项、绝不拆开单话，超限或未知体积项绝不自动下载。
          </p>
          <div class="v2-form-row">
            <label style="font-size:13px;">容量预算 (GiB)：
              <input id="v2OfflineBudgetGb" class="v2-input" type="number" step="0.5" min="0.1" value="2" style="width:90px;" />
            </label>
            <label style="font-size:13px;">文件上限 (0=不限)：
              <input id="v2OfflineMaxFiles" class="v2-input" type="number" min="0" value="0" style="width:90px;" />
            </label>
            <label style="font-size:13px;display:inline-flex;align-items:center;gap:5px;">
              <input id="v2OfflineExcludeRead" type="checkbox" checked /> 自动排除已读项
            </label>
            <button id="v2OfflineRealBtn" type="button" class="btn primary sm">🎒 按真实库存与进度规划通勤包</button>
            <button id="v2OfflineSampleBtn" type="button" class="btn xs ghost">演练示例数据（非实库）</button>
            <button id="v2OfflineExportRulesBtn" type="button" class="btn xs success">🛡 导出脱敏规则模板</button>
          </div>
          <div id="v2OfflineResultBox"></div>
        </div>

        <!-- PANE 4: Old Book Repair (#32 — T17 Reference Snapshot Alignment + Diff Preview) -->
        <div class="v2-studio-pane" data-st-pane="repair">
          <p class="hint" style="margin-top:0;">
            检查已授权目录内的旧 CBZ 或文件夹，先选择在线参考原帖/快照，区分「可复用（含指纹证据）/ 疑缺 / 错序 / 不确定（不按文件名强配）」，提交前预览新增流量与将替换的文件。
          </p>
          <div id="v2RepairReturnBanner" class="v2-alert-banner info" style="display:none;margin-bottom:10px;"></div>
          <div class="v2-form-row">
            <input id="v2RepairPathInput" class="v2-input grow" type="text" placeholder="输入已授权媒体库内的旧 CBZ 文件或文件夹绝对路径" />
            <input id="v2RepairRefUrlInput" class="v2-input grow" type="text" placeholder="在线参考原帖链接或快照 ID（可选，用于精确对齐缺页）" />
            <button id="v2RepairInspectBtn" type="button" class="btn primary sm">🩹 扫描并与在线参考对齐</button>
          </div>
          <div id="v2RepairResultBox"></div>
        </div>

        <!-- PANE 5: Habits + Schedule + Read-only Drop Folder (T15 / T18 / T19) -->
        <div class="v2-studio-pane" data-st-pane="habits">
          <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:14px;">
            <div class="v2-delivery-box">
              <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;gap:6px;flex-wrap:wrap;">
                <strong>🧠 频道习惯规则（可预演/停用/撤销）</strong>
                <div style="display:flex;gap:5px;">
                  <button id="v2HabitsUndoBtn" type="button" class="btn xs ghost">↩ 撤销最近规则</button>
                  <button id="v2HabitsClearBtn" type="button" class="btn xs danger">清空全部</button>
                </div>
              </div>
              <div id="v2HabitsList" class="hint">加载中...</div>
            </div>

            <div class="v2-delivery-box">
              <strong style="display:block;margin-bottom:6px;">🌙 定时/空闲下载窗口（不自动开机/关机）</strong>
              <div id="v2SchedStatusBadge" class="v2-alert-banner warn" style="margin-bottom:8px;padding:6px 10px;font-size:12px;">
                ℹ 已保存规则，当前不会自动执行
              </div>
              <div class="v2-form-row" style="margin-bottom:8px;">
                <label style="font-size:12.5px;"><input id="v2SchedEnabled" type="checkbox" /> 启用夜间时段</label>
                <input id="v2SchedStart" class="v2-input" type="number" min="0" max="23" value="23" style="width:66px;" /> 点 ~
                <input id="v2SchedEnd" class="v2-input" type="number" min="0" max="23" value="7" style="width:66px;" /> 点
              </div>
              <div class="v2-form-row" style="margin-bottom:8px;">
                <label style="font-size:12.5px;">限速 (KB/s，0=不限)：<input id="v2SchedRate" class="v2-input" type="number" min="0" value="0" style="width:90px;" /></label>
                <label style="font-size:12.5px;"><input id="v2SchedPaused" type="checkbox" /> 手动暂停派发</label>
              </div>
              <button id="v2SchedSaveBtn" type="button" class="btn primary xs">保存定时与限速设置</button>
              <div id="v2SchedMissedBox" style="margin-top:8px;"></div>
            </div>

            <div class="v2-delivery-box">
              <strong style="display:block;margin-bottom:8px;">📥 本地只读投递文件夹（#12 · 持久收件箱不改原件）</strong>
              <div class="v2-form-row" style="margin-bottom:8px;">
                <input id="v2DropDirInput" class="v2-input grow" type="text" placeholder="指定单个清单目录（非磁盘根目录）" />
              </div>
              <div style="display:flex;gap:8px;flex-wrap:wrap;">
                <button id="v2DropDirSaveBtn" type="button" class="btn xs primary">启用监听目录</button>
                <button id="v2DropDirScanBtn" type="button" class="btn xs">立即扫描一次</button>
              </div>
              <div id="v2DropDirStatus" class="hint" style="margin-top:6px;">未启用</div>
              <div id="v2DropInboxList" style="margin-top:8px;"></div>
            </div>
          </div>
        </div>

        <!-- PANE 6: Redacted Low-Risk Share Export (T23) -->
        <div class="v2-studio-pane" data-st-pane="share">
          <p class="hint" style="margin-top:0;">
            低风险分享导出：导出前完整展示脱敏内容与已脱敏字段清单，强制移除账号/手机号、频道名、消息链接、作者、私有标题、缩略图、头像、本机路径、会话与代理；绝不自动上传或发送。
          </p>
          <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px;">
            <button id="v2SharePreviewRulesBtn" type="button" class="btn primary sm">🛡 导出脱敏规则模板（先预览）</button>
            <button id="v2SharePreviewCardBtn" type="button" class="btn success sm">🏆 预览本地脱敏成果卡</button>
            <button id="v2ShareDownloadBtn" type="button" class="btn sm" disabled>💾 确认并保存到本地</button>
          </div>
          <div id="v2ShareRedactionBanner" style="display:none;"></div>
          <pre id="v2SharePreviewBox" class="v2-pre-preview">点击上方按钮先查看完整脱敏内容，核对确认不含账号、链接与本机路径后再决定是否保存到本地。</pre>
        </div>
      </div>
    `;
    content.appendChild(sec);
    bindStudioEvents();
  }

  function switchStudioTab(tabId) {
    studioState.activeStudioTab = tabId;
    document.querySelectorAll("#v2StudioTabs [data-st-tab]").forEach((b) => {
      b.classList.toggle("active", b.dataset.stTab === tabId);
    });
    document.querySelectorAll("#v2ViewStudio [data-st-pane]").forEach((p) => {
      p.classList.toggle("active", p.dataset.stPane === tabId);
    });
    if (tabId === "habits") loadHabitsAndAutomation();
  }

  async function executeReadOnlyUpdateCheck(intentText, boxEl) {
    const out = (typeof document !== "undefined" ? document.getElementById("v2IntentExecBox") : null) || boxEl;
    if (out) out.innerHTML = `<div class="hint">⏳ 正在执行真实只读更新检查（<code>advance_cursor=false</code> · 0 入队 · 0 媒体请求）…</div>`;
    try {
      // T19: Call REAL backend read-only check (/api/subscriptions/check with advance_cursor: false, read_only: true)
      const res = await req("/api/subscriptions/check", {
        method: "POST",
        body: JSON.stringify({
          chat: "",
          limit_per_channel: 20,
          advance_cursor: false,
          read_only: true,
          intent_text: intentText || "",
        }),
      });
      if (!res || !res.ok) {
        const errMsg = (res && res.error) || "只读更新检查失败（请检查登录状态或网络连接）";
        if (out) {
          out.innerHTML = `
            <div class="v2-alert-banner danger">
              <span>❌ 真实检查失败：${esc(errMsg)}（未推进游标 · 0 媒体下载）</span>
              <button type="button" class="btn xs primary" id="v2IntentRetryCheckBtn">🔄 重试只读检查</button>
            </div>
          `;
          document.getElementById("v2IntentRetryCheckBtn")?.addEventListener("click", () => executeReadOnlyUpdateCheck(intentText, boxEl));
        }
        toast(`❌ ${errMsg}`);
        return res;
      }
      const posts = res.new_posts || res.candidates || [];
      const errs = res.errors || [];
      if (out) {
        out.innerHTML = `
          <div class="v2-alert-banner info" style="margin-bottom:8px;">
            <span>✅ 真实只读检查完成：发现 <strong>${posts.length}</strong> 条更新候选 · 已交付游标未推进（<code>advance_cursor=false</code>）· 入队 0 · 媒体请求 0</span>
            <button type="button" class="btn xs" id="v2IntentRetryCheckBtn">🔄 再次检查</button>
          </div>
          ${errs.length ? `<div class="v2-alert-banner warn" style="margin-bottom:8px;">⚠ 部分频道检查异常：${esc(errs.map((e) => typeof e === "string" ? e : `${e.chat || ""}:${e.error || ""}`).join("；"))}</div>` : ""}
          ${posts.length ? posts.slice(0, 20).map((p) => `
            <div class="v2-cluster-card">
              <div style="min-width:0;">
                <div style="font-weight:600;font-size:13px;">${esc(p.title || p.url)}</div>
                <div class="hint" style="margin:2px 0 0;">${esc(p.channel_title || p.chat || "")} ${p.post_id ? `#${p.post_id}` : ""}</div>
              </div>
              <button type="button" class="btn xs primary" data-intent-inspect="${esc(p.url)}">👁 预览确认</button>
            </div>
          `).join("") : `<div class="hint">当前所有未暂停订阅频道暂无新更新。</div>`}
        `;
        document.getElementById("v2IntentRetryCheckBtn")?.addEventListener("click", () => executeReadOnlyUpdateCheck(intentText, boxEl));
        out.querySelectorAll("[data-intent-inspect]").forEach((b) => {
          b.addEventListener("click", () => window.V2Browser && window.V2Browser.openVisualInspector(b.dataset.intentInspect));
        });
      }
      toast(`✅ 只读检查完成：发现 ${posts.length} 条更新（0 媒体下载，游标未推进）`);
      return res;
    } catch (err) {
      const msg = (err && err.message) || "网络异常，检查未完成";
      if (out) {
        out.innerHTML = `
          <div class="v2-alert-banner danger">
            <span>❌ ${esc(msg)}</span>
            <button type="button" class="btn xs primary" id="v2IntentRetryCheckBtn">🔄 重试只读检查</button>
          </div>
        `;
        document.getElementById("v2IntentRetryCheckBtn")?.addEventListener("click", () => executeReadOnlyUpdateCheck(intentText, boxEl));
      }
      return { ok: false, error: msg };
    }
  }

  async function runChineseIntent(rawText) {
    const inp = document.getElementById("v2IntentInput");
    const txt = (rawText != null ? rawText : (inp?.value || "")).trim();
    if (inp && rawText != null) inp.value = txt;
    if (!txt) return toast("请输入中文指令");

    const box = document.getElementById("v2IntentResultBox");
    if (box) box.innerHTML = `<div class="hint">⏳ 正在本地确定性解析中文指令（零外发模型请求）...</div>`;
    const res = await req("/api/intent/parse", {
      method: "POST",
      body: JSON.stringify({ text: txt }),
    });
    if (!res || !res.ok) {
      if (box) box.innerHTML = `<div class="v2-alert-banner danger">❌ ${esc((res && res.error) || "解析失败")}</div>`;
      return;
    }
    studioState.lastIntentResult = res;
    const plan = res.plan || {};
    if (box) {
      box.innerHTML = `
        <div class="v2-alert-banner ${res.dry_run ? "warn" : "info"}" style="margin-bottom:10px;">
          <div>
            <div><strong>${esc(res.summary)}</strong></div>
            <div style="font-size:11.5px;margin-top:3px;opacity:0.9;">
              来源：${esc(plan.source || "自动识别")} · 范围：${esc(plan.scope || "预览候选")} · 副作用：${esc(plan.side_effects || (res.dry_run ? "只读检查（0 入队 · 不推进游标）" : "仅生成可编辑计划，确认后执行"))} · 本地规则解析（外发 0 次）
            </div>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            ${(res.next_actions || []).map((a) => `<button type="button" class="btn xs primary" data-intent-act="${esc(a.id)}">${esc(a.label)}</button>`).join("")}
          </div>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px;">
          ${(res.condition_chips || []).map((c) => `<span class="v2-chip ${c.tone === "warn" ? "warn" : c.tone === "success" ? "done" : "info"}">${esc(c.label)}</span>`).join("")}
        </div>
        ${plan.time_window && (plan.time_window.start_iso || plan.time_window.label) ? `
          <div class="hint" style="margin:0 0 8px;">🕒 本机时区时间窗口：${esc(plan.time_window.label || `${plan.time_window.start_iso} ~ ${plan.time_window.end_iso}`)}</div>
        ` : ""}
        ${(plan.key_gaps || []).length ? `
          <div class="v2-alert-banner warn" style="margin-bottom:8px;">
            ❓ 关键缺口待确认：${esc(plan.key_gaps.join("；"))}
          </div>
        ` : ""}
        ${res.unrecognized_clauses && res.unrecognized_clauses.length ? `
          <div class="v2-alert-banner warn" style="margin-bottom:8px;">
            ⚠ 检测到未识别限制词：<strong>${esc(res.unrecognized_clauses.join(" / "))}</strong>，已标黄保留，需人工确认后再执行。
          </div>
        ` : ""}
        <div id="v2IntentExecBox"></div>
      `;
      box.querySelectorAll("[data-intent-act]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const act = btn.dataset.intentAct;
          if (act === "run_check_only") {
            btn.disabled = true;
            try {
              await executeReadOnlyUpdateCheck(txt, box);
            } finally {
              btn.disabled = false;
            }
          } else if (act === "open_missing") {
            if (window.V2Browser) window.V2Browser.switchV2View("missing");
          } else if (act === "plan_offline_pack") {
            switchStudioTab("offline");
            runOfflinePackPlan(true);
          } else if (act === "schedule_download") {
            switchStudioTab("habits");
            loadHabitsAndAutomation();
          } else if (act === "retry_failed_only") {
            if (window.V2Browser) window.V2Browser.switchV2View("jobs");
          } else {
            const execOut = document.getElementById("v2IntentExecBox");
            if (execOut) execOut.innerHTML = `<div class="hint">⏳ 正在按本机时区筛选候选…</div>`;
            const ex = await req("/api/intent/execute", { method: "POST", body: JSON.stringify({ text: txt, action: act }) }).catch(() => null);
            if (ex && ex.ok && execOut) {
              const items = ex.candidates || ex.items || [];
              execOut.innerHTML = `<div class="v2-alert-banner info">✅ ${esc(ex.summary || `已筛选出 ${items.length} 个候选（预览模式，未自动下载）`)}</div>`;
            } else if (window.V2Browser) {
              window.V2Browser.switchV2View("saved");
            }
          }
        });
      });
    }
  }

  async function runCatalogOrganize() {
    const txt = (document.getElementById("v2CatalogTextInput")?.value || "").trim();
    const series = (document.getElementById("v2CatalogSeriesInput")?.value || "").trim();
    const chat = (document.getElementById("v2CatalogChatInput")?.value || "").trim();
    const box = document.getElementById("v2CatalogResultBox");
    if (!txt) return toast("请先粘贴目录内容或点「填入 12 话目录样例」");
    const res = await req("/api/catalog/organize", {
      method: "POST",
      body: JSON.stringify({ text: txt, series_name: series, source_chat: chat }),
    });
    if (!res || !res.ok) {
      if (box) box.innerHTML = `<div class="v2-alert-banner danger">❌ ${esc((res && res.error) || "目录整理失败")}</div>`;
      return;
    }
    const org = res.organized || res;
    const lowConf = org.low_confidence || res.low_confidence || [];
    const unverifiedPriv = org.unverified_private || res.unverified_private || [];
    studioState.lastCatalogResult = org;
    if (box) {
      box.innerHTML = `
        <div class="v2-alert-banner info" style="margin-bottom:10px;">
          <span>${esc(org.summary)}</span>
        </div>
        <div class="v2-delivery-3col" style="grid-template-columns:repeat(auto-fit,minmax(160px,1fr));">
          <div class="v2-delivery-box"><div style="color:var(--tg-muted);">✅ 本地已有</div><strong style="font-size:18px;">${org.counts.already_local} 话</strong></div>
          <div class="v2-delivery-box"><div style="color:var(--tg-muted);">📥 明确缺失可补</div><strong style="font-size:18px;color:var(--sky);">${org.counts.missing_available} 话</strong></div>
          <div class="v2-delivery-box"><div style="color:var(--tg-muted);">⚠ 多译本/版本冲突</div><strong style="font-size:18px;color:var(--amber);">${org.counts.variant_conflicts} 话</strong></div>
          <div class="v2-delivery-box"><div style="color:var(--tg-muted);">🔍 低置信度/私链待验证</div><strong style="font-size:18px;color:var(--amber);">${lowConf.length + unverifiedPriv.length} 项</strong></div>
          <div class="v2-delivery-box"><div style="color:var(--tg-muted);">🔒 无权限/失效</div><strong style="font-size:18px;color:var(--red);">${org.counts.no_access} 话</strong></div>
        </div>
        ${(org.missing_available || []).map((m) => `
          <div class="v2-cluster-card">
            <div>
              <strong>${esc(m.chapter_label)}</strong> <span class="v2-chip info">推荐补全</span>
              ${m.match_basis ? `<span class="v2-chip">${esc(m.match_basis)}</span>` : ""}
              <div class="hint" style="margin:2px 0 0;">${esc(m.url)}</div>
            </div>
            <button type="button" class="btn xs primary" data-cat-inspect="${esc(m.url)}">👁 预览选文件</button>
          </div>
        `).join("")}
        ${lowConf.map((lc) => `
          <div class="v2-cluster-card" style="border-color:rgba(245,158,11,0.40);">
            <label style="display:flex;align-items:center;gap:8px;flex:1;min-width:0;">
              <input type="checkbox" data-cat-opt-url="${esc(lc.url)}" />
              <div>
                <strong>${esc(lc.chapter_label || lc.label || lc.url)}</strong> <span class="v2-chip warn">低置信度建议 · 默认不勾选</span>
                <div class="hint" style="margin:2px 0 0;">${esc(lc.match_basis || lc.note || "匹配依据待人工确认")}</div>
              </div>
            </label>
            <button type="button" class="btn xs" data-cat-inspect="${esc(lc.url)}">👁 预览核对</button>
          </div>
        `).join("")}
        ${unverifiedPriv.map((up) => `
          <div class="v2-cluster-card" style="border-color:rgba(245,158,11,0.45);">
            <label style="display:flex;align-items:center;gap:8px;flex:1;min-width:0;">
              <input type="checkbox" data-cat-opt-url="${esc(up.url)}" />
              <div>
                <strong>${esc(up.chapter_label || up.label || up.url)}</strong> <span class="v2-chip warn">私有链接权限未验证 · 默认不勾选</span>
                <div class="hint" style="margin:2px 0 0;">${esc(up.reason || "跨源私链尚未核验访问权限，预览验证后再决定是否加入")}</div>
              </div>
            </label>
            <button type="button" class="btn xs" data-cat-inspect="${esc(up.url)}">🔐 先预览验证</button>
          </div>
        `).join("")}
        ${(org.variant_conflicts || []).map((vc) => `
          <div class="v2-cluster-card" style="border-color:rgba(245,158,11,0.45);">
            <div>
              <strong>${esc(vc.chapter_label)}</strong> <span class="v2-chip warn">多译本冲突 · 未自动勾选</span>
              <div class="hint" style="margin:2px 0 0;">${esc(vc.note)}</div>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
              ${(vc.candidates || []).map((c) => `<button type="button" class="btn xs" data-cat-inspect="${esc(c.url)}">${esc((c.variants || []).join("/") || c.label.slice(0, 14))}</button>`).join("")}
            </div>
          </div>
        `).join("")}
      `;
      box.querySelectorAll("[data-cat-inspect]").forEach((btn) => {
        btn.addEventListener("click", () => {
          if (window.V2Browser) window.V2Browser.openVisualInspector(btn.dataset.catInspect);
        });
      });
    }
  }

  async function runOfflinePackPlan(useReal = true) {
    if (isReadOnlyMode()) {
      toast("局域网只读模式未开放通勤包规划操作。");
      return { ok: false, read_only_blocked: true };
    }
    const budgetGb = Math.max(0.1, Number((typeof document !== "undefined" ? document.getElementById("v2OfflineBudgetGb")?.value : 2) || 2));
    const maxFiles = Math.max(0, Number((typeof document !== "undefined" ? document.getElementById("v2OfflineMaxFiles")?.value : 0) || 0));
    const excludeReadEl = typeof document !== "undefined" ? document.getElementById("v2OfflineExcludeRead") : null;
    const excludeAlreadyRead = excludeReadEl ? Boolean(excludeReadEl.checked) : true;
    const mib = 1024 * 1024;
    const payload = {
      budget_gb: budgetGb,
      max_files: maxFiles,
      keep_originals_only: true,
      exclude_already_read: excludeAlreadyRead,
    };
    if (useReal) {
      payload.use_real_candidates = true;
    } else {
      payload.chapters = [
        { work_id: "qingkong", series_name: "晴空物语", chapter_num: 12, title: "晴空物语 第12话", size_bytes: 520 * mib, size_known: true, is_reading: true, already_read: true, priority: 1, file_count: 36 },
        { work_id: "qingkong", series_name: "晴空物语", chapter_num: 13, title: "晴空物语 第13话", size_bytes: 700 * mib, size_known: true, is_reading: true, priority: 1, file_count: 42 },
        { work_id: "qingkong", series_name: "晴空物语", chapter_num: 14, title: "晴空物语 第14话", size_bytes: 800 * mib, size_known: true, is_reading: true, priority: 1, file_count: 48 },
        { work_id: "qingkong", series_name: "晴空物语", chapter_num: 15, title: "晴空物语 第15话", size_bytes: 900 * mib, size_known: true, is_reading: true, priority: 1, file_count: 55 },
        { work_id: "extra", series_name: "番外合集", chapter_num: 1, title: "番外篇（外链大小未知）", size_bytes: 0, size_known: false, is_reading: false, priority: 2, file_count: 20 },
      ];
    }
    const res = await req("/api/offline-pack/plan", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    const box = typeof document !== "undefined" ? document.getElementById("v2OfflineResultBox") : null;
    if (!res || !res.ok) {
      if (box) box.innerHTML = `<div class="v2-alert-banner danger">❌ ${esc((res && res.error) || "通勤包规划失败")}</div>`;
      return res || { ok: false };
    }
    studioState.lastOfflineResult = res;
    const vm = formatCommutePackViewModel(res);
    if (box) {
      box.innerHTML = `
        <div class="v2-alert-banner info" style="margin-bottom:8px;">
          <span>${esc(vm.summary)}${vm.usedRealSources ? "（基于真实库存与剩余额度，未使用演示样本）" : "（演练示例数据）"}</span>
          <span class="v2-chip">${esc(vm.unitNote)}</span>
        </div>
        <div class="v2-alert-banner ${vm.autoDownloadTriggered ? "danger" : "info"}" id="v2OfflineNoAutoConfirm" style="margin-bottom:10px;font-size:12.5px;">
          <span>🛡 <strong>严格防自动下载确认</strong>：${vm.autoDownloadTriggered ? "异常：触发了自动入队" : "仅生成规划预览，未自动下载或入队（需人工确认；超限项与未知体积项绝不自动拉取）。"}</span>
          <button type="button" class="btn xs success" id="v2OfflineInlineExportBtn">🛡 导出脱敏规则模板</button>
        </div>

        <div class="v2-commute-section-title">✅ 本轮装入清单（${vm.selected.length} 项 · 含选取理由）</div>
        ${vm.selected.map((s) => `
          <div class="v2-cluster-card">
            <div>
              <strong>✅ ${esc(s.title)}</strong> <span class="v2-chip done">完整装入</span>
              <div class="hint" style="margin:2px 0 0;">选取理由：${esc(s.selection_reason)}</div>
            </div>
            <span>${(Number(s.net_bytes || 0) / mib).toFixed(1)} MiB${s.reusable_bytes ? `（已扣复用 ${(Number(s.reusable_bytes) / mib).toFixed(1)} MiB）` : ""} · ${s.new_file_count || 0} 文件</span>
          </div>
        `).join("") || (useReal ? `<div class="hint">当前本地库存与待选清单暂无可装入的真实未读章节；先浏览频道或加入待下载清单即可按真实体积规划。</div>` : "")}

        ${vm.alreadyRead.length ? `
          <div class="v2-commute-section-title">📖 已读项状态（已默认排除 ${vm.alreadyRead.length} 项，不重复占通勤空间）</div>
          ${vm.alreadyRead.map((r) => `
            <div class="v2-cluster-card">
              <div>
                <strong>📖 ${esc(r.title)}</strong> <span class="v2-chip">已读 · 已排除</span>
                <div class="hint" style="margin:2px 0 0;">${esc(r.reason)}</div>
              </div>
              <span style="color:var(--tg-muted);font-size:12px;">不计入本轮预算</span>
            </div>
          `).join("")}
        ` : ""}

        ${vm.unknownItems.length || vm.unknownCount > 0 ? `
          <div class="v2-commute-section-title">⚠ 未知体积警告（共 ${vm.unknownCount} 项 · 未自动计入与下载）</div>
          ${vm.unknownItems.map((u) => `
            <div class="v2-alert-banner warn" style="margin-top:6px;">
              ⚠ <strong>未知体积待人工确认</strong>：${esc(u.title)} — ${esc(u.skip_reason || u.reason || "体积未知，严格预算下不自动装入或下载。")}
            </div>
          `).join("")}
        ` : ""}

        ${vm.skipped.length ? `
          <div class="v2-commute-section-title">⏭ 超限留待下次（共 ${vm.skipped.length} 项 · 绝不拆章、绝不自动下载）</div>
          ${vm.skipped.map((s) => `
            <div class="v2-cluster-card">
              <div>
                <strong>⏭ ${esc(s.title)}</strong> <span class="v2-chip warn">超限留待下次（不拆章）</span>
                <div class="hint" style="margin:2px 0 0;">${esc(s.skip_reason)}</div>
              </div>
            </div>
          `).join("")}
        ` : ""}
      `;
      document.getElementById("v2OfflineInlineExportBtn")?.addEventListener("click", () => {
        switchStudioTab("share");
        previewRedactedRuleExport();
      });
    }
    return { ...res, viewModel: vm };
  }
  function runOfflinePackSample() {
    return runOfflinePackPlan(false);
  }

  async function previewRedactedRuleExport(opts = {}) {
    if (isReadOnlyMode()) {
      toast("局域网只读模式未开放规则模板导出操作。");
      return { ok: false, read_only_blocked: true };
    }
    const payload = { name: opts.name || "我的纸飞机筛选规则模板" };
    if (Array.isArray(opts.rules)) payload.rules = opts.rules;
    const res = await postWithFallback("/api/share/export", "/api/share/export-rules", payload);
    const box = typeof document !== "undefined" ? document.getElementById("v2SharePreviewBox") : null;
    const banner = typeof document !== "undefined" ? document.getElementById("v2ShareRedactionBanner") : null;
    const dl = typeof document !== "undefined" ? document.getElementById("v2ShareDownloadBtn") : null;
    if (!res || !res.ok) {
      if (banner) {
        banner.style.display = "";
        banner.className = "v2-redaction-banner danger";
        banner.textContent = `❌ ${(res && res.error) || "导出脱敏规则模板失败"}`;
      }
      if (dl) dl.disabled = true;
      return res || { ok: false };
    }
    const safety = verifyRedactedExportSafety(res);
    if (box) box.textContent = res.preview_text || JSON.stringify(res.payload || {}, null, 2);
    if (banner) {
      banner.style.display = "";
      if (safety.safe) {
        banner.className = "v2-redaction-banner ok";
        banner.innerHTML = `
          <div><strong>✅ 脱敏校验通过（0 处敏感泄露）</strong>：已确认不含账号/手机号、Telegram 链接、会话、代理凭据和本机目录，仅保存本地不上传网络。</div>
          <div class="v2-redacted-fields-list">
            <span style="color:var(--tg-muted);font-size:11.5px;">已移除/脱敏字段 (${safety.redactedFields.length})：</span>
            ${safety.redactedFields.map((f) => `<span class="v2-chip done">${esc(f)}</span>`).join("")}
          </div>
        `;
      } else {
        banner.className = "v2-redaction-banner danger";
        banner.innerHTML = `❌ <strong>检测到潜在未脱敏内容</strong>（${esc(safety.leaks.join("、") || "服务端脱敏未通过")}），已阻止保存下载。`;
      }
    }
    if (safety.safe) {
      _pendingShareExport = { filename: "tg-comic-dl-rules-redacted.json", data: res.payload };
      if (dl) dl.disabled = false;
    } else {
      _pendingShareExport = null;
      if (dl) dl.disabled = true;
    }
    return { ...res, safety };
  }

  async function loadHabitsAndAutomation() {
    if (isReadOnlyMode()) return;
    try {
      const [hRes, sRes, dRes] = await Promise.all([
        req("/api/habits"),
        req("/api/schedule"),
        req("/api/drop-folder"),
      ]);
      const hBox = document.getElementById("v2HabitsList");
      if (hRes && hRes.ok && hBox) {
        studioState.habits = hRes.rules || [];
        if (!studioState.habits.length) {
          hBox.innerHTML = `暂无已保存的频道习惯规则。仅在您主动勾选「以后对此频道沿用」时才会记录。`;
        } else {
          hBox.innerHTML = studioState.habits.map((r) => `
            <div class="v2-cluster-card" style="padding:8px 10px;">
              <div style="min-width:0;">
                <div style="font-weight:600;">${esc(r.title)} <span class="v2-chip ${r.enabled ? "done" : ""}">${r.enabled ? "启用" : "停用"}</span></div>
                <div style="font-size:11px;color:var(--tg-muted);">${esc(r.scope_desc)} · 命中 ${(r.recent_hits || []).length} 次</div>
              </div>
              <div style="display:flex;gap:5px;">
                <button type="button" class="btn xs ghost" data-hab-toggle="${esc(r.rule_id)}" data-next="${r.enabled ? "0" : "1"}">${r.enabled ? "停用" : "启用"}</button>
                <button type="button" class="btn xs danger" data-hab-del="${esc(r.rule_id)}">撤销</button>
              </div>
            </div>
          `).join("");
          hBox.querySelectorAll("[data-hab-toggle]").forEach((btn) => {
            btn.addEventListener("click", async () => {
              await req("/api/habits/toggle", { method: "POST", body: JSON.stringify({ rule_id: btn.dataset.habToggle, enabled: btn.dataset.next === "1" }) });
              loadHabitsAndAutomation();
            });
          });
          hBox.querySelectorAll("[data-hab-del]").forEach((btn) => {
            btn.addEventListener("click", async () => {
              await req("/api/habits/delete", { method: "POST", body: JSON.stringify({ rule_id: btn.dataset.habDel }) });
              loadHabitsAndAutomation();
            });
          });
        }
      }
      if (sRes && sRes.ok && sRes.schedule) {
        const sc = sRes.schedule;
        const en = document.getElementById("v2SchedEnabled");
        const st = document.getElementById("v2SchedStart");
        const ed = document.getElementById("v2SchedEnd");
        const rt = document.getElementById("v2SchedRate");
        const ps = document.getElementById("v2SchedPaused");
        const badge = document.getElementById("v2SchedStatusBadge");
        const missedBox = document.getElementById("v2SchedMissedBox");
        if (en) en.checked = Boolean(sc.enabled);
        if (st) st.value = String(sc.start_hour ?? 23);
        if (ed) ed.value = String(sc.end_hour ?? 7);
        if (rt) rt.value = String(sc.rate_limit_kbps ?? 0);
        if (ps) ps.checked = Boolean(sc.paused);
        const active = Boolean(sRes.scheduler_active || sc.scheduler_active);
        const notice = sRes.scheduler_notice || sc.scheduler_notice || (active ? "后台调度器运行中" : "已保存规则，当前不会自动执行");
        if (badge) {
          badge.className = `v2-alert-banner ${active ? "info" : "warn"}`;
          badge.textContent = `${active ? "✅" : "ℹ"} ${notice}`;
        }
        const missed = sRes.missed_runs || sc.missed_runs || [];
        if (missedBox) {
          missedBox.innerHTML = missed.length
            ? `
              <div class="v2-alert-banner warn" style="font-size:12px;">
                <span>检测到 ${missed.length} 次错过时段，请选择是否补跑：</span>
                <div style="display:flex;gap:5px;">
                  <button type="button" class="btn xs primary" id="v2SchedRunMissedBtn">补跑一次</button>
                  <button type="button" class="btn xs ghost" id="v2SchedSkipMissedBtn">跳过</button>
                </div>
              </div>
            `
            : "";
          document.getElementById("v2SchedRunMissedBtn")?.addEventListener("click", async () => {
            await req("/api/schedule", { method: "POST", body: JSON.stringify({ action: "run_missed" }) });
            toast("已选择补跑错过时段（最多触发一次）");
            loadHabitsAndAutomation();
          });
          document.getElementById("v2SchedSkipMissedBtn")?.addEventListener("click", async () => {
            await req("/api/schedule", { method: "POST", body: JSON.stringify({ action: "skip_missed" }) });
            toast("已跳过错过时段");
            loadHabitsAndAutomation();
          });
        }
      }
      if (dRes && dRes.ok) {
        const inp = document.getElementById("v2DropDirInput");
        const stat = document.getElementById("v2DropDirStatus");
        const inboxList = document.getElementById("v2DropInboxList");
        if (inp && dRes.directory) inp.value = dRes.directory;
        if (stat) stat.textContent = dRes.enabled ? `已启用只读监听：${dRes.directory}（持久收件箱写入后才标已接收，不改原件）` : "未启用";
        const inbox = dRes.inbox_items || [];
        if (inboxList) {
          inboxList.innerHTML = inbox.length
            ? `<div style="font-size:11.5px;font-weight:600;margin-bottom:4px;">持久收件箱 (${inbox.length} 项)：</div>` + inbox.slice(0, 10).map((it) => `
              <div class="v2-cluster-card" style="padding:6px 8px;">
                <span style="font-size:11.5px;word-break:break-all;">${esc(it.source_file || "")}${it.source_line ? `:${it.source_line}` : ""} · ${esc(it.url || it.title || "")}</span>
                ${it.url ? `<button type="button" class="btn xs primary" data-drop-inspect="${esc(it.url)}">预览</button>` : ""}
              </div>
            `).join("")
            : "";
          inboxList.querySelectorAll("[data-drop-inspect]").forEach((b) => {
            b.addEventListener("click", () => window.V2Browser && window.V2Browser.openVisualInspector(b.dataset.dropInspect));
          });
        }
      }
    } catch {
      // ignore offline transient
    }
  }

  let _pendingShareExport = null;

  function bindStudioEvents() {
    document.querySelectorAll("#v2StudioTabs [data-st-tab]").forEach((btn) => {
      btn.addEventListener("click", () => switchStudioTab(btn.dataset.stTab));
    });
    document.getElementById("v2StudioOpenDemo30Btn")?.addEventListener("click", () => openDemo30Modal("album_120"));

    // Chinese Intent
    document.getElementById("v2IntentParseBtn")?.addEventListener("click", () => runChineseIntent());
    document.getElementById("v2IntentInput")?.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") runChineseIntent();
    });
    document.querySelectorAll("[data-intent-preset]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.dataset.intentPreset);
        if (INTENT_PRESETS[idx]) runChineseIntent(INTENT_PRESETS[idx]);
      });
    });

    // Catalog (#17)
    document.getElementById("v2CatalogSampleBtn")?.addEventListener("click", () => {
      const ta = document.getElementById("v2CatalogTextInput");
      const sr = document.getElementById("v2CatalogSeriesInput");
      if (sr) sr.value = "晴空物语";
      if (ta) {
        ta.value = [
          "晴空物语 第01话 https://t.me/demo_comic_channel/8801",
          "晴空物语 第02话 https://t.me/demo_comic_channel/8802",
          "晴空物语 第03话 简中版 https://t.me/demo_comic_channel/8803",
          "晴空物语 第03话 繁中版 https://t.me/demo_comic_channel/88031",
          "晴空物语 第04话 https://t.me/demo_comic_channel/8804",
          "晴空物语 第05话 https://t.me/demo_comic_channel/8805",
          "晴空物语 第06话 https://t.me/demo_comic_channel/8806",
        ].join("\n");
      }
    });
    document.getElementById("v2CatalogRunBtn")?.addEventListener("click", runCatalogOrganize);

    // Offline Pack (#35 — T19/T23 real candidates by default, sample explicit, one-click redacted rule export)
    document.getElementById("v2OfflineRealBtn")?.addEventListener("click", () => runOfflinePackPlan(true));
    document.getElementById("v2OfflineSampleBtn")?.addEventListener("click", () => runOfflinePackPlan(false));
    document.getElementById("v2OfflineExportRulesBtn")?.addEventListener("click", () => {
      switchStudioTab("share");
      previewRedactedRuleExport();
    });

    // Repair (#32 — T17 online reference alignment + diff preview before commit)
    document.getElementById("v2RepairInspectBtn")?.addEventListener("click", async () => {
      const lp = (document.getElementById("v2RepairPathInput")?.value || "").trim();
      const refUrl = (document.getElementById("v2RepairRefUrlInput")?.value || "").trim();
      const box = document.getElementById("v2RepairResultBox");
      if (!lp) return toast("请输入已授权媒体库内的 CBZ 或漫画文件夹路径");
      const payload = { local_path: lp };
      if (refUrl) {
        if (/^https?:\/\/|^tg:\/\/|^t\.me\//i.test(refUrl)) payload.reference_url = refUrl;
        else payload.reference_snapshot_id = refUrl;
      }
      const res = await req("/api/repair/inspect", { method: "POST", body: JSON.stringify(payload) });
      if (!res || !res.ok) {
        if (box) box.innerHTML = `<div class="v2-alert-banner danger">❌ ${esc((res && res.error) || "扫描失败")}</div>`;
        return;
      }
      if (box) {
        const reusable = res.aligned_reusable || (res.match && res.match.reusable) || [];
        const missing = res.likely_missing || (res.match && res.match.missing) || [];
        const outOrder = res.out_of_order || (res.match && res.match.out_of_order) || [];
        const uncertain = res.uncertain || (res.match && res.match.uncertain) || [];
        const replaceFiles = res.files_to_replace || [];
        const estBytes = Number(res.estimated_new_bytes || 0);
        const refTitle = (res.reference_work && res.reference_work.title) || refUrl || "未指定在线参考（请填入原帖链接或快照 ID 进行对齐）";
        box.innerHTML = `
          <div class="v2-alert-banner info" style="margin-bottom:8px;">
            ✅ 扫描完成：本地有效 ${res.local.page_count} 页（损坏 ${(res.local.corrupt_files || []).length} 页）· 在线参考：${esc(refTitle)}
          </div>
          <div class="v2-delivery-3col" style="grid-template-columns:repeat(auto-fit,minmax(140px,1fr));">
            <div class="v2-delivery-box"><div style="color:var(--tg-muted);">✅ 可复用（指纹核验）</div><strong>${reusable.length} 页</strong></div>
            <div class="v2-delivery-box"><div style="color:var(--tg-muted);">🩹 确定缺失</div><strong style="color:var(--sky);">${missing.length} 页</strong></div>
            <div class="v2-delivery-box"><div style="color:var(--tg-muted);">🔀 疑错序</div><strong style="color:var(--amber);">${outOrder.length} 页</strong></div>
            <div class="v2-delivery-box"><div style="color:var(--tg-muted);">❓ 不确定（待复核）</div><strong style="color:var(--amber);">${uncertain.length} 项</strong></div>
          </div>
          <div class="hint" style="margin-top:6px;">
            预计新增流量：<strong>${Math.round(estBytes / 1024)} KB</strong>${res.unknown_size_count ? ` + 未知大小 ${res.unknown_size_count} 项` : ""} ·
            将替换的文件：${replaceFiles.length ? esc(replaceFiles.join("、")) : "无（先生成新版本并保留旧包）"}
          </div>
          ${uncertain.length ? `<div class="v2-alert-banner warn" style="margin-top:8px;">⚠ 有 ${uncertain.length} 项无法按指纹可靠对齐，系统绝不按文件名强配，请人工复核后再补取。</div>` : ""}
        `;
      }
    });

    // Habits / Schedule / Drop folder
    document.getElementById("v2HabitsUndoBtn")?.addEventListener("click", async () => {
      const r = await req("/api/habits/undo", { method: "POST", body: "{}" });
      toast((r && r.ok) ? (r.message || "已撤销最近一次规则变动") : ((r && r.error) || "暂无可撤销规则"));
      loadHabitsAndAutomation();
    });
    document.getElementById("v2HabitsClearBtn")?.addEventListener("click", async () => {
      await req("/api/habits/clear", { method: "POST", body: "{}" });
      toast("已清空所有频道习惯规则");
      loadHabitsAndAutomation();
    });
    document.getElementById("v2SchedSaveBtn")?.addEventListener("click", async () => {
      const res = await req("/api/schedule", {
        method: "POST",
        body: JSON.stringify({
          enabled: Boolean(document.getElementById("v2SchedEnabled")?.checked),
          start_hour: Number(document.getElementById("v2SchedStart")?.value || 23),
          end_hour: Number(document.getElementById("v2SchedEnd")?.value || 7),
          rate_limit_kbps: Number(document.getElementById("v2SchedRate")?.value || 0),
          paused: Boolean(document.getElementById("v2SchedPaused")?.checked),
        }),
      });
      toast((res && res.scheduler_notice) || "已保存规则（若无后台调度器则当前不会自动执行）");
      loadHabitsAndAutomation();
    });
    document.getElementById("v2DropDirSaveBtn")?.addEventListener("click", async () => {
      const dir = (document.getElementById("v2DropDirInput")?.value || "").trim();
      const res = await req("/api/drop-folder/config", { method: "POST", body: JSON.stringify({ directory: dir, enabled: Boolean(dir) }) });
      if (!res || !res.ok) return toast((res && res.error) || "配置失败");
      toast(dir ? "已启用只读投递目录监听" : "已停用投递目录");
      loadHabitsAndAutomation();
    });
    document.getElementById("v2DropDirScanBtn")?.addEventListener("click", async () => {
      const res = await req("/api/drop-folder/scan", { method: "POST", body: "{}" });
      if (res && res.ok) {
        const unstable = (res.skipped_unstable_files || []).length;
        toast(`扫描完成：入持久收件箱 ${res.imported_files} 个稳定文件（${(res.urls || []).length} 条链接）${unstable ? `，跳过未写完文件 ${unstable} 个` : ""}`);
        loadHabitsAndAutomation();
      }
    });

    // Low-risk redacted share export (T23)
    document.getElementById("v2SharePreviewRulesBtn")?.addEventListener("click", () => previewRedactedRuleExport());
    document.getElementById("v2SharePreviewCardBtn")?.addEventListener("click", async () => {
      if (isReadOnlyMode()) return toast("局域网只读模式未开放导出操作");
      const s = studioState.demoSession;
      const res = await req("/api/share/achievement-card", {
        method: "POST",
        body: JSON.stringify({
          reused_files: s ? 1 : 0,
          repaired_items: s ? 1 : 0,
          saved_bytes: s ? (s.reused_saved_bytes || 450000) : 0,
          added_works: Number(window.appStatus?.library_summary?.total_comics || 0),
        }),
      });
      const box = document.getElementById("v2SharePreviewBox");
      const banner = document.getElementById("v2ShareRedactionBanner");
      const dl = document.getElementById("v2ShareDownloadBtn");
      if (res && res.ok && box) {
        box.textContent = res.preview_text;
        if (banner) {
          banner.style.display = "";
          banner.className = "v2-redaction-banner ok";
          banner.textContent = "✅ 本地成果卡仅含脱敏统计数字，不含任何频道、链接、路径或账号信息。";
        }
        _pendingShareExport = { filename: "tg-comic-dl-card-redacted.txt", text: res.preview_text };
        if (dl) dl.disabled = false;
      }
    });
    document.getElementById("v2ShareDownloadBtn")?.addEventListener("click", () => {
      if (!_pendingShareExport) return;
      const blob = _pendingShareExport.text
        ? new Blob([_pendingShareExport.text], { type: "text/plain;charset=utf-8" })
        : new Blob([JSON.stringify(_pendingShareExport.data, null, 2)], { type: "application/json;charset=utf-8" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = _pendingShareExport.filename;
      a.click();
      toast("已保存脱敏文件到本地（未上传至任何网络服务）");
    });
  }

  /* ------------------------------------------------------------------------
     3. Reader-to-Continue-Collecting Bridge (Workflow #36 — T20 Fixed Selector + Real Context + Return Position)
     ------------------------------------------------------------------------ */
  function captureCurrentReaderContext() {
    const ctx = (typeof window !== "undefined" && typeof window.getCurrentReaderContext === "function")
      ? window.getCurrentReaderContext()
      : null;
    if (ctx) return ctx;
    const title = document.getElementById("readerTitle")?.textContent || "";
    const pageTxt = document.getElementById("readerPageNum")?.textContent || "1 / 1";
    const pageNum = Math.max(1, Number((pageTxt.split("/")[0] || "1").trim()) || 1);
    return {
      comic_id: "",
      title,
      page_index: pageNum - 1,
      page_number: pageNum,
      source_url: "",
      folder_path: "",
      cbz_path: "",
    };
  }

  function showReturnToReaderBanner(containerId, ctx) {
    const el = document.getElementById(containerId);
    if (!el || !ctx || !ctx.comic_id) return;
    el.style.display = "";
    el.innerHTML = `
      <span>📖 来自《${esc(ctx.title)}》第 ${ctx.page_number} 页${ctx.source_url ? ` · 原帖：${esc(ctx.source_url)}` : ""}</span>
      <button type="button" class="btn xs primary" id="v2ReturnToReaderBtn">↩ 返回第 ${ctx.page_number} 页继续阅读</button>
    `;
    document.getElementById("v2ReturnToReaderBtn")?.addEventListener("click", () => {
      if (typeof window.openReader === "function") {
        window.openReader(ctx.comic_id, { targetPageIndex: ctx.page_index });
      }
    });
  }

  function attachReaderContinueBridge() {
    if (typeof document === "undefined") return;
    // T20 FIX: web/index.html uses class `.reader-hud-bottom` / `.reader-hud-top` (not IDs)!
    const hud = document.getElementById("readerHudBottom")
      || document.querySelector("#readerOverlay .reader-hud-bottom")
      || document.getElementById("readerHudTop")
      || document.querySelector("#readerOverlay .reader-hud-top");
    if (!hud || document.getElementById("v2ReaderContinueBar")) return;
    const bar = document.createElement("div");
    bar.id = "v2ReaderContinueBar";
    bar.className = "v2-readonly-hide";
    bar.style.cssText = "gap:6px;align-items:center;justify-content:center;flex-wrap:wrap;margin-top:6px;";
    bar.innerHTML = `
      <button type="button" class="btn xs" id="v2ReaderFixPageBtn" title="带当前作品、页位与来源跳转修复，完成后返回原页">🩹 缺这一页</button>
      <button type="button" class="btn xs" id="v2ReaderNextChBtn" title="在已授权频道查找下一话（不会偷偷订阅）">🔍 查下一话</button>
      <button type="button" class="btn xs ghost" id="v2ReaderCheckSuppBtn" title="检查原帖是否有新增补档评论">🔄 检查补档</button>
    `;
    hud.appendChild(bar);

    document.getElementById("v2ReaderFixPageBtn")?.addEventListener("click", () => {
      if (window.appStatus && window.appStatus.read_only) return;
      const ctx = captureCurrentReaderContext();
      studioState.readerReturnContext = ctx;
      if (typeof window.closeReader === "function") window.closeReader();
      if (window.V2Browser) window.V2Browser.switchV2View("studio");
      switchStudioTab("repair");
      const pathInput = document.getElementById("v2RepairPathInput");
      const refInput = document.getElementById("v2RepairRefUrlInput");
      if (pathInput && (ctx.cbz_path || ctx.folder_path)) pathInput.value = ctx.cbz_path || ctx.folder_path;
      if (refInput && ctx.source_url) refInput.value = ctx.source_url;
      showReturnToReaderBanner("v2RepairReturnBanner", ctx);
      toast(`已带入《${ctx.title}》第 ${ctx.page_number} 页上下文，修复后可一键返回原阅读位置`);
    });
    document.getElementById("v2ReaderNextChBtn")?.addEventListener("click", () => {
      if (window.appStatus && window.appStatus.read_only) return;
      const ctx = captureCurrentReaderContext();
      studioState.readerReturnContext = ctx;
      if (typeof window.closeReader === "function") window.closeReader();
      if (window.V2Browser) {
        window.V2Browser.switchV2View("missing");
        toast(`已保留《${ctx.title}》第 ${ctx.page_number} 页位置，定位后续话数与缺集`);
      }
    });
    document.getElementById("v2ReaderCheckSuppBtn")?.addEventListener("click", () => {
      if (window.appStatus && window.appStatus.read_only) return;
      const ctx = captureCurrentReaderContext();
      studioState.readerReturnContext = ctx;
      if (typeof window.closeReader === "function") window.closeReader();
      if (ctx.source_url && window.V2Browser) {
        window.V2Browser.openVisualInspector(ctx.source_url);
      } else if (window.V2Browser) {
        window.V2Browser.switchV2View("inspect");
      }
      toast(`已保留《${ctx.title}》第 ${ctx.page_number} 页位置，正在核对原帖补档差异`);
    });
  }

  function bootStudio() {
    if (typeof document === "undefined") return;
    buildStudioViewDom();
    attachReaderContinueBridge();
  }

  const exported = {
    INTENT_PRESETS,
    studioState,
    isReadOnlyMode,
    formatCommutePackViewModel,
    verifyRedactedExportSafety,
    openDemo30Modal,
    closeDemo30Modal,
    exitDemoSandbox,
    startDemo30Scenario,
    switchStudioTab,
    runChineseIntent,
    executeReadOnlyUpdateCheck,
    runCatalogOrganize,
    runOfflinePackPlan,
    runOfflinePackSample,
    previewRedactedRuleExport,
    loadHabitsAndAutomation,
    captureCurrentReaderContext,
    attachReaderContinueBridge,
    bootStudio,
  };

  if (typeof window !== "undefined") {
    window.V2Studio = exported;
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", () => setTimeout(bootStudio, 30));
    } else {
      setTimeout(bootStudio, 30);
    }
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})();
