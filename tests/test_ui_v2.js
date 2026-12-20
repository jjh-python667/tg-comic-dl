"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const v2 = require("../web/assets/v2_browser.js");

test("v2 browser exposes all 10 download methods and desktop nav views", () => {
  assert.equal(v2.TEN_ENTRIES.length, 10);
  const navIds = v2.V2_NAV_ITEMS.map((x) => x.id);
  for (const required of ["home", "inspect", "channels", "saved", "search", "subscriptions", "cart", "jobs", "library", "missing", "settings"]) {
    assert.ok(navIds.includes(required), `Missing nav item: ${required}`);
  }
});

test("Safety Guard #5 & #6: inspector detects hidden selected items and isolates unknown sizes", () => {
  const insp = {
    snapshot: {
      items: [
        { item_id: "comment:1", kind: "image", filename: "p1.jpg", size_bytes: 200000, size_known: true, resolution_label: "原图", already_downloaded: false, suspected_ad: false },
        { item_id: "comment:2", kind: "video", filename: "ep1.mp4", size_bytes: 50000000, size_known: true, resolution_label: "1080P", already_downloaded: false, suspected_ad: false },
        { item_id: "comment:3", kind: "telegraph", filename: "ext_comic", size_bytes: 0, size_known: false, resolution_label: "外链图集", already_downloaded: false, suspected_ad: false },
      ],
    },
    selectedIds: new Set(["comment:1", "comment:2", "comment:3"]),
    filterKind: "image", // hides comment:2 (video) and comment:3 (telegraph)!
    filterRes: "all",
    filterKeyword: "",
    filterMinKb: 0,
    filterMaxMb: 0,
    includeUnknownSize: true,
    hideDownloaded: false,
  };

  const visible = v2.getFilteredInspectorItems(insp);
  assert.equal(visible.length, 1);
  assert.equal(visible[0].item_id, "comment:1");

  const stats = v2.computeInspectorStats(insp);
  assert.equal(stats.selectedCount, 3);
  assert.equal(stats.hiddenSelectedCount, 2); // Guard #5 accurately warns about 2 hidden checked files!
  assert.equal(stats.unknownCount, 1);        // Guard #6 isolates the 1 unknown-size item!
  assert.equal(stats.selectedBytes, 50200000);
});

test("T14: 1000-item preview filter speed, hidden selection accuracy, and studio presets", () => {
  const studio = require("../web/assets/v2_studio.js");
  assert.equal(studio.INTENT_PRESETS.length, 8);
  assert.ok(studio.INTENT_PRESETS[7].includes("不要下载"));
  assert.ok(v2.V2_NAV_ITEMS.some((x) => x.id === "studio"));

  const items1000 = [];
  const selectedIds = new Set();
  for (let i = 1; i <= 1000; i++) {
    const kind = i % 50 === 0 ? "video" : "image";
    const id = `comment:${i}`;
    items1000.push({
      item_id: id,
      kind,
      resolution_label: i % 10 === 0 ? "4K" : "1080P",
      size_bytes: 500_000,
      size_known: i % 25 !== 0,
      already_downloaded: i <= 50,
      filename: `page_${String(i).padStart(4, "0")}.${kind === "video" ? "mp4" : "jpg"}`,
      sender_label: i <= 800 ? "主发布者" : "补档管理员",
    });
    if (i > 50 && kind === "image") selectedIds.add(id);
  }

  const t0 = Date.now();
  const insp = {
    snapshot: { items: items1000 },
    selectedIds,
    filterKind: "video",
    filterRes: "all",
    filterKeyword: "",
    filterMinKb: 0,
    filterMaxMb: 0,
    includeUnknownSize: true,
    hideDownloaded: false,
  };
  const stats = v2.computeInspectorStats(insp);
  const elapsedMs = Date.now() - t0;

  assert.equal(stats.totalCount, 1000);
  assert.equal(stats.visibleCount, 20);
  assert.equal(stats.selectedCount, selectedIds.size);
  assert.equal(stats.hiddenSelectedCount, selectedIds.size);
  assert.ok(elapsedMs < 500, `1000-item compute should be fast, took ${elapsedMs}ms`);
});

test("T01–T03: unverified comments detection, exact headline, and 120-page confirmation summary", () => {
  const unverifiedSnap = {
    scope_verified: false,
    comment_scan_status: "unverified",
    expected_replies: 130,
    total_comments_scanned: 0,
    comment_jump_status: "error",
    items: [
      { item_id: "main:1", origin: "main_post", kind: "image", size_bytes: 100000, size_known: true },
      { item_id: "main:2", origin: "main_post", kind: "image", size_bytes: 120000, size_known: true },
    ],
  };
  assert.equal(v2.isSnapshotCommentsUnverified(unverifiedSnap), true);
  assert.equal(v2.buildUnverifiedHeadline(unverifiedSnap), "已找到 2 张主帖图，评论区未核实");

  const verifiedNoComments = {
    scope_verified: true,
    comment_scan_status: "none",
    expected_replies: 0,
    total_comments_scanned: 0,
    comment_jump_status: "none",
    items: [{ item_id: "main:1", origin: "main_post", kind: "image", size_bytes: 100000, size_known: true }],
  };
  assert.equal(v2.isSnapshotCommentsUnverified(verifiedNoComments), false);

  // Story confirmation card: 120 body pages, 1 locally verified reused (page 57), cover save OFF -> 119 new
  const items120 = [];
  const sel = new Set();
  for (let i = 1; i <= 120; i++) {
    const id = `comment:${i}`;
    items120.push({
      item_id: id,
      origin: "comment",
      kind: "image",
      size_bytes: i === 120 ? 0 : 100_000,
      size_known: i !== 120,
      already_downloaded: i === 57,
    });
    sel.add(id);
  }
  const summary = v2.buildConfirmationSummary({
    snapshot: { items: items120, selection: { selected_item_ids: [...sel] } },
    selectedIds: sel,
    includeCoverWithComments: false,
  });
  assert.equal(summary.text, "正文 120 页 · 已有 1 页 · 本次取 119 页");
  assert.equal(summary.bodyCount, 120);
  assert.equal(summary.reusedCount, 1);
  assert.equal(summary.newCount, 119);
  assert.equal(summary.unknownCount, 1);
  assert.equal(summary.selectedBytes, 118 * 100_000);

  // Excluded cover with unknown size or known size must NOT inflate unknownCount or selectedBytes
  const snapWithCover = {
    items: [
      { item_id: "main:1", origin: "main_post", kind: "image", is_cover: true, size_bytes: 0, size_known: false, already_downloaded: false },
      { item_id: "comment:1", origin: "comment", kind: "image", size_bytes: 50_000, size_known: true, already_downloaded: true },
    ],
  };
  const covOff = v2.buildConfirmationSummary({
    snapshot: snapWithCover,
    selectedIds: new Set(["main:1", "comment:1"]),
    includeCoverWithComments: false,
  });
  assert.equal(covOff.coverCount, 0);
  assert.equal(covOff.unknownCount, 0);
  assert.equal(covOff.selectedBytes, 0);
  assert.equal(covOff.reusedCount, 1);
});

test("T06: non-image main-post media (MP4/PDF/EPUB/TXT/archive) is never mislabeled as cover", () => {
  const snapWithComments = {
    items: [
      { item_id: "main:1", origin: "main_post", kind: "video", filename: "ep01.mp4" },
      { item_id: "main:2", origin: "main_post", kind: "novel", filename: "book.epub" },
      { item_id: "main:3", origin: "main_post", kind: "archive", filename: "pack.zip" },
      { item_id: "main:4", origin: "main_post", kind: "image", filename: "cover.jpg" },
      { item_id: "comment:1", origin: "comment", kind: "image", filename: "p01.jpg" },
    ],
  };
  assert.equal(v2.isItemSafeCover(snapWithComments.items[0], 0, snapWithComments), false);
  assert.equal(v2.isItemSafeCover(snapWithComments.items[1], 1, snapWithComments), false);
  assert.equal(v2.isItemSafeCover(snapWithComments.items[2], 2, snapWithComments), false);
  assert.equal(v2.isItemSafeCover({ ...snapWithComments.items[0], is_cover: true }, 0, snapWithComments), false);
  assert.equal(v2.isItemSafeCover(snapWithComments.items[3], 0, snapWithComments), true);
});

test("T10: v2 unified login helper separates all tdl states consistently", () => {
  for (const [st, expectedText] of [
    ["missing", "缺少 tdl"],
    ["no_session", "无会话"],
    ["checking", "验证中…"],
    ["logged_out", "明确未登录"],
    ["proxy_timeout", "代理超时 / 无法验证"],
    ["logged_in", "Telegram 已验证"],
  ]) {
    const info = v2.getUnifiedLoginInfo({ tdl_login_state: st, tdl_logged_in: st === "logged_in" });
    assert.equal(info.tdl.pillText, expectedText);
  }
});

test("T11–T12: unified multi-link extraction preserves /41 & /42, flags duplicates & invalid lines, never drops valid items", () => {
  const mixed = [
    "备注：这两话先看下",
    "https://t.me/demo_chan/41 和 https://t.me/demo_chan/42",
    "https://t.me/demo_chan/41",
    "http://t.me/",
    "https://t.me/c/123456/99?comment=555",
  ].join("\n");
  const parsed = v2.extractUnifiedLinks(mixed);
  assert.equal(parsed.counts.candidates, 3);
  assert.equal(parsed.counts.duplicates, 1);
  assert.equal(parsed.counts.invalid, 1);
  assert.deepEqual(parsed.uniqueUrls, [
    "https://t.me/demo_chan/41",
    "https://t.me/demo_chan/42",
    "https://t.me/c/123456/99?comment=555",
  ]);
  assert.equal(parsed.errors[0].line, 4);
  assert.equal(parsed.hasAnyLinkLike, true);

  // TEN_ENTRIES no longer contain self-rated stars
  for (const e of v2.TEN_ENTRIES) {
    assert.ok(!String(e.badge).includes("⭐"), `Self-rated stars should be removed: ${e.badge}`);
  }
});

test("T13: unknown-size filter works independently even when min/max bounds are 0", () => {
  const insp = {
    snapshot: {
      items: [
        { item_id: "1", kind: "image", filename: "a.jpg", size_bytes: 100000, size_known: true },
        { item_id: "2", kind: "image", filename: "b.jpg", size_bytes: 0, size_known: false },
      ],
    },
    selectedIds: new Set(["1", "2"]),
    filterKind: "all",
    filterRes: "all",
    filterKeyword: "",
    filterMinKb: 0,
    filterMaxMb: 0,
    includeUnknownSize: false,
    hideDownloaded: false,
  };
  const visible = v2.getFilteredInspectorItems(insp);
  assert.equal(visible.length, 1);
  assert.equal(visible[0].item_id, "1");
  const stats = v2.computeInspectorStats(insp);
  assert.equal(stats.hiddenSelectedCount, 1);
});

test("T19: studio executeReadOnlyUpdateCheck calls real /api/subscriptions/check with advance_cursor=false and read_only=true", async () => {
  const studio = require("../web/assets/v2_studio.js");
  const prevWin = global.window;
  const calls = [];
  global.window = {
    api: async (url, opts) => {
      calls.push({ url, body: opts && opts.body ? JSON.parse(opts.body) : null });
      return { ok: true, read_only: true, cursor_advanced: false, new_posts: [{ title: "第13话", url: "https://t.me/c/1/13" }] };
    },
    showToast: () => {},
  };
  try {
    const res = await studio.executeReadOnlyUpdateCheck("只看有哪些更新，不要下载", null);
    assert.equal(res.ok, true);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, "/api/subscriptions/check");
    assert.equal(calls[0].body.advance_cursor, false);
    assert.equal(calls[0].body.read_only, true);
  } finally {
    if (prevWin === undefined) delete global.window;
    else global.window = prevWin;
  }
});

test("T23: Commute pack surfaces selection reasons, already-read exclusion, unknown-size warnings, no auto-download & zero-leak rule export", async () => {
  const studio = require("../web/assets/v2_studio.js");
  const mib = 1024 * 1024;

  // 1. View-model normalization covers selected reasons, already_read, unknown_pending, skipped, and strict no-auto-download
  const vm = studio.formatCommutePackViewModel({
    ok: true,
    used_real_sources: true,
    demo_fallback_used: false,
    auto_download_triggered: false,
    auto_queued: false,
    requires_confirm: true,
    selected: [
      { title: "晴空物语 第13话", net_bytes: 700 * mib, selection_reason: "在读作品优先，预算内整话装入", new_file_count: 42 },
    ],
    already_read: [
      { title: "晴空物语 第12话", reason: "已读完，默认不重复占用通勤包预算" },
    ],
    unknown_pending: [
      { title: "番外篇（外链大小未知）", skip_reason: "未知体积，严格预算下不自动计入" },
    ],
    unknown_size_count: 1,
    skipped: [
      { title: "晴空物语 第15话", skip_reason: "剩余预算不足以完整装下本章，不拆章" },
    ],
    summary: "预算规划完成",
  });
  assert.equal(vm.selected.length, 1);
  assert.match(vm.selected[0].selection_reason, /在读作品优先/);
  assert.equal(vm.alreadyRead.length, 1);
  assert.match(vm.alreadyRead[0].reason, /已读完/);
  assert.equal(vm.unknownCount, 1);
  assert.equal(vm.skipped.length, 1);
  assert.equal(vm.autoDownloadTriggered, false);
  assert.equal(vm.requiresConfirm, true);
  assert.equal(vm.usedRealSources, true);

  // 2. Client-side redaction verifier accepts clean redacted template and rejects leaked links/paths/accounts
  const cleanRes = {
    ok: true,
    privacy_verified: true,
    leaks_detected: 0,
    redacted_fields: ["account", "channel_id", "channel_url", "local_path", "phone", "proxy", "session"],
    preview_text: "# 我的纸飞机筛选规则模板\n- 示例来源 #1：exclude_ads=true",
    payload: { format: "tg-comic-dl-redacted-rules", rules: [{ slot: "示例来源 #1", actions: { exclude_ads: true } }] },
  };
  const safeCheck = studio.verifyRedactedExportSafety(cleanRes);
  assert.equal(safeCheck.safe, true);
  assert.equal(safeCheck.leaks.length, 0);
  assert.ok(safeCheck.redactedFields.includes("account"));
  assert.ok(safeCheck.redactedFields.includes("channel_url"));
  assert.ok(safeCheck.redactedFields.includes("local_path"));

  const leakyRes = {
    ok: true,
    privacy_verified: true,
    leaks_detected: 0,
    preview_text: "link https://t.me/secret_chan/99 path E:\\TG_Comics\\secret phone +8613800138000",
    payload: {},
  };
  const leakyCheck = studio.verifyRedactedExportSafety(leakyRes);
  assert.equal(leakyCheck.safe, false);
  assert.ok(leakyCheck.leaks.length >= 3, `Expected >=3 leak detections, got ${leakyCheck.leaks}`);

  // 3. runOfflinePackPlan(true) & previewRedactedRuleExport() call real endpoints with fallback support
  const prevWin = global.window;
  const calls = [];
  global.window = {
    appStatus: { read_only: false },
    api: async (url, opts) => {
      const body = opts && opts.body ? JSON.parse(opts.body) : null;
      calls.push({ url, body });
      if (url === "/api/offline-pack/plan") {
        return {
          ok: true,
          used_real_sources: true,
          auto_download_triggered: false,
          selected: [{ title: "第13话", selection_reason: "在读优先", net_bytes: 100 * mib }],
          already_read: [{ title: "第12话", reason: "已读排除" }],
          unknown_pending: [],
          skipped: [],
          summary: "ok",
        };
      }
      if (url === "/api/share/export") {
        return { ok: false, error: "404 not found" }; // verify transparent fallback to /api/share/export-rules
      }
      if (url === "/api/share/export-rules") {
        return cleanRes;
      }
      return { ok: false };
    },
    showToast: () => {},
  };
  try {
    const packRes = await studio.runOfflinePackPlan(true);
    assert.equal(packRes.ok, true);
    assert.equal(calls[0].url, "/api/offline-pack/plan");
    assert.equal(calls[0].body.use_real_candidates, true);
    assert.equal(calls[0].body.exclude_already_read, true);
    assert.equal(packRes.viewModel.autoDownloadTriggered, false);
    assert.equal(packRes.viewModel.alreadyRead.length, 1);

    const shareRes = await studio.previewRedactedRuleExport({ name: "我的模板" });
    assert.equal(shareRes.ok, true);
    assert.equal(shareRes.safety.safe, true);
    assert.deepEqual(
      calls.slice(1).map((c) => c.url),
      ["/api/share/export", "/api/share/export-rules"]
    );
  } finally {
    if (prevWin === undefined) delete global.window;
    else global.window = prevWin;
  }
});

test("T24: Offline zero-login demo sandbox start/exit isolation & LAN read-only blocks all management actions", async () => {
  const fs = require("node:fs");
  const path = require("node:path");
  const studio = require("../web/assets/v2_studio.js");

  // 1. Offline start -> exit uses /api/demo/start & /api/demo/exit cleanly without login
  const prevWin = global.window;
  const calls = [];
  global.window = {
    appStatus: { read_only: false, tdl_logged_in: false, tdl_login_state: "no_session" },
    api: async (url, opts) => {
      const body = opts && opts.body ? JSON.parse(opts.body) : null;
      calls.push({ url, body });
      if (url === "/api/demo/start") {
        return {
          ok: true,
          isolated_sandbox: true,
          writes_real_library: false,
          writes_real_jobs: false,
          session: {
            session_id: "demo_iso_01",
            scenario_id: "album_120",
            isolated_sandbox: true,
            writes_real_library: false,
            meta: { title: "示例", source: "模拟", badge: "隔离", note: "" },
            groups: [],
          },
        };
      }
      if (url === "/api/demo/exit") {
        return { ok: true, sandbox_cleaned: true, real_library_untouched: true, real_jobs_untouched: true };
      }
      return { ok: false };
    },
    showToast: () => {},
  };
  try {
    const startRes = await studio.startDemo30Scenario("album_120");
    assert.equal(startRes.ok, true);
    assert.equal(studio.studioState.demoSession.session_id, "demo_iso_01");
    assert.equal(calls[0].url, "/api/demo/start");

    const exitRes = await studio.exitDemoSandbox();
    assert.equal(exitRes.ok, true);
    assert.equal(studio.studioState.demoSession, null);
    assert.equal(calls[1].url, "/api/demo/exit");
    assert.equal(calls[1].body.session_id, "demo_iso_01");

    // 2. Switch to read-only LAN mode -> ZERO mutating / demo / export / inspector calls allowed!
    global.window.appStatus = { read_only: true };
    assert.equal(v2.isReadOnlyMode(), true);
    assert.equal(studio.isReadOnlyMode(), true);

    const beforeCalls = calls.length;
    const roDemo = await studio.openDemo30Modal("album_120");
    const roPack = await studio.runOfflinePackPlan(true);
    const roShare = await studio.previewRedactedRuleExport();
    const roInsp = await v2.openVisualInspector("https://t.me/demo/1");
    assert.equal(roDemo.read_only_blocked, true);
    assert.equal(roPack.read_only_blocked, true);
    assert.equal(roShare.read_only_blocked, true);
    assert.equal(roInsp.read_only_blocked, true);
    assert.equal(calls.length, beforeCalls, "Read-only LAN mode must make ZERO management API calls");
  } finally {
    if (prevWin === undefined) delete global.window;
    else global.window = prevWin;
  }

  // 3. Verify UI markup invariants for T24 isolation banner, exit button, and read-only hiding
  const studioSrc = fs.readFileSync(path.join(__dirname, "..", "web", "assets", "v2_studio.js"), "utf8");
  const browserSrc = fs.readFileSync(path.join(__dirname, "..", "web", "assets", "v2_browser.js"), "utf8");
  const cssSrc = fs.readFileSync(path.join(__dirname, "..", "web", "assets", "v2.css"), "utf8");
  assert.match(studioSrc, /离线示例隔离模式（不写实库/);
  assert.match(studioSrc, /退出示例/);
  assert.match(studioSrc, /\/api\/demo\/page\//);
  assert.match(browserSrc, /v2Demo30TopBtn[^>]*v2-readonly-hide/);
  assert.match(browserSrc, /v2ReadOnlyBadge/);
  assert.match(cssSrc, /body\.v2-readonly[\s\S]*#v2ViewStudio/);
  assert.ok(!cssSrc.includes("var(--muted)"), "v2.css must NEVER use var(--muted)");
});
