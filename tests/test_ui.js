"use strict";
// Exercise the actual offline bundle with controlled delivery order and no network.
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const test = require("node:test");
const assert = require("node:assert/strict");
const script = fs.readFileSync(path.join(__dirname, "../web/index.html"), "utf8")
  .match(/<script>([\s\S]*?)<\/script>/)[1];
const start = script.lastIndexOf("    loadInitialStatus()");
assert.ok(start > 0);

function mount() {
  const pending = [], timers = new Map(), elements = new Map(), renders = [];
  let next = 0;
  const noop = () => {};
  function element(id) {
    if (!elements.has(id)) elements.set(id, {
      value: "", addEventListener: noop, style: {}, classList: {add: noop, remove: noop, toggle: noop},
      querySelectorAll: () => []
    });
    return elements.get(id);
  }
  const ctx = vm.createContext({
    document: {getElementById: element, addEventListener: noop, querySelectorAll: () => [], body: element("body")},
    window: {addEventListener: noop}, console, URLSearchParams, AbortController,
    clearTimeout: id => timers.delete(id), setTimeout: fn => (timers.set(++next, fn), next)
  });
  vm.runInContext(script.slice(0, start), ctx);
  ctx.api = url => new Promise(resolve => pending.push({url, resolve}));
  ctx.renderComicGrid = ctx.renderJobs = (rows, append) => renders.push([rows.map(r => r.id).join(), Boolean(append)]);
  ctx.onNovelScroll = ctx.updateNovelChapterUi = ctx.showToast = noop;
  return {ctx, pending, timers, renders, element, run: js => vm.runInContext(js, ctx)};
}

test("late preview cannot replace the newest paste, active jobs stay excluded", async () => {
  const {ctx, pending, element, run} = mount();
  element("optSkipDownloaded").checked = true;
  element("linksInput").value = "t.me/alpha/1";
  const old = ctx.checkDuplicates(element("linksInput").value);
  element("linksInput").value = "t.me/beta/1-3";
  ctx.onLinksInputChanged();
  const recent = ctx.checkDuplicates(element("linksInput").value);
  pending[1].resolve({ok: true, rows: [{chat: "beta", active: true}, {chat: "beta", stored: true}, {chat: "beta"}]});
  await recent;
  pending[0].resolve({ok: true, rows: []});
  await old;
  assert.equal(run("[...currentBatch.selected].join()"), "2");
  element("optForceRedownload").checked = true;
  ctx.selectBatch("stored");
  assert.equal(run("[...currentBatch.selected].sort().join()"), "1,2");
  ctx.selectBatch("none");
  assert.equal(element("startBtn").disabled, true);
  ctx.selectBatch("new");
  assert.equal(run("[...currentBatch.selected].join()"), "2");
});

test("refresh after a partial submission never selects omitted posts", async () => {
  const {ctx, pending, element, run} = mount();
  const raw = "t.me/example/1-2";
  element("linksInput").value = raw;
  const data = ctx.checkDuplicates(raw, 0, false);
  pending[0].resolve({ok: true, rows: [{chat: "example", active: true}, {chat:"example"}]});
  await data;
  assert.equal(element("startBtn").disabled, true);
  assert.equal(run("currentBatch.selected.size"), 0);
  ctx.selectBatch("new");
  element("linksInput").value = "t.me/other/2\n" + raw;
  await ctx.submitJobs();
  assert.equal(pending.length, 1);
});

test("channel size filters separate unknown sizes and report hidden selections", () => {
  const {ctx, element, run} = mount();
  run('channelPicker.posts = [{url:"a", estimated_size_bytes:1048576}, {url:"b", estimated_size_bytes:600*1048576}, {url:"c"}]');
  run('channelPicker.selectedUrls = new Set(["a","b","c"])');
  for (const [size, url] of [["small","a"], ["large","b"], ["unknown","c"]]) {
    element("channelSize").value = size;
    assert.equal(ctx.getFilteredChannelPosts()[0].url, url);
  }
  ctx.updateChannelSelectionCount();
  assert.match(element("channelSelCount").textContent, /含隐藏 2 条.*1 条大小未知/);
});

test("old search cannot overwrite new results and pagination is incremental", async () => {
  const {ctx, pending, renders, element, run} = mount();
  const a = ctx.loadLibraryComics();
  element("libSearch").value = "new";
  const b = ctx.loadLibraryComics();
  pending[1].resolve({comics: [{id: 2}], has_more: true});
  await b;
  pending[0].resolve({comics: [{id: 1}]});
  await a;
  assert.deepEqual(renders, [["2", false]]);
  const more = ctx.loadLibraryComics(true);
  assert.match(pending[2].url, /compact=1/);
  assert.match(pending[2].url, /offset=1/);
  pending[2].resolve({comics: [{id: 2}, {id: 3}], has_more: false});
  await more;
  assert.deepEqual(renders[1], ["3", true]);
  assert.equal(run("libraryComics.map(c => c.id).join()"), "2,3");
});

test("two quick jobs refreshes leave only one timer and the newest state", async () => {
  const {ctx, pending, timers, renders} = mount();
  const a = ctx.pollJobs(true), b = ctx.pollJobs(true);
  pending[1].resolve({jobs: [{id: 2}]});
  await b;
  pending[0].resolve({jobs: [{id: 1}]});
  await a;
  assert.deepEqual(renders, [["2", false]]);
  assert.equal(timers.size, 1);
});

test("late novel chapter must not replace newer text", async () => {
  const {ctx, pending, element} = mount();
  const a = ctx.loadNovelFileIndex(0, 1), b = ctx.loadNovelFileIndex(0, 2);
  pending[1].resolve({ok: true, text: "second"});
  await b;
  pending[0].resolve({ok: true, text: "first"});
  await a;
  assert.equal(element("novelContent").textContent, "second");
});

test("only advance over the contiguous selection in each channel", () => {
  const {ctx} = mount();
  const posts = [105, 104, 103].map(post_id => ({chat: "x", post_id, url: String(post_id)}));
  posts.push({chat: "y", post_id: 8, url: "y8"});
  assert.equal(JSON.stringify(ctx.selectedCursorAdvances(posts, ["105"])), "[]");
  assert.deepEqual(JSON.parse(JSON.stringify(ctx.selectedCursorAdvances(posts, ["103", "105", "y8"]))),
    [{chat: "x", latest_post_id: 103}, {chat: "y", latest_post_id: 8}]);
});

test("local examples come first, stay locked while pending, and allow a retry", async () => {
  const {ctx, pending, element} = mount();
  const initial = element("jobsList").innerHTML;
  assert.match(initial, /加载本地示例包[\s\S]*免登录实网试下漫画/);
  assert.match(initial, /连接 Telegraph/);
  const seed = {hasAttribute: () => true}, live = {hasAttribute: () => false};
  ctx.document.querySelectorAll = () => [seed, live];
  const first = ctx.seedTrialLibrary();
  await ctx.seedTrialLibrary();
  await ctx.runLiveTrialDownload();
  assert.deepEqual(pending.map(p => p.url), ["/api/trial/seed"]);
  assert.ok(seed.disabled && live.disabled);
  assert.match(seed.textContent, /正在生成/);
  assert.match(ctx.renderTrialActions(), /disabled>正在生成/);
  pending[0].resolve({ok:false, error:"retry"});
  await first;
  assert.equal(seed.disabled, false);
  assert.equal(live.disabled, false);
  assert.equal(seed.textContent, "加载本地示例包");
  assert.equal(ctx.renderEmptyJobsHtml(), initial);
});

test("read-only viewers cannot start local or network trials", async () => {
  const {ctx, pending, run} = mount();
  run("appStatus = {read_only: true}");
  assert.equal(ctx.renderTrialActions(), "");
  await ctx.seedTrialLibrary();
  await ctx.runLiveTrialDownload();
  assert.equal(pending.length, 0);
});

test("T10: describeLoginState & renderStatus separate all 6 tdl states and Telethon independently", async () => {
  const {ctx, pending, element} = mount();
  const cases = [
    ["missing", /缺少 tdl/, true, false],
    ["no_session", /无会话/, true, true],
    ["checking", /验证中/, false, false],
    ["logged_out", /明确未登录/, true, true],
    ["proxy_timeout", /代理超时/, true, true],
    ["logged_in", /已验证/, false, false],
  ];
  for (const [state, pillRe, expectBanner, expectLoginBtn] of cases) {
    const info = ctx.describeLoginState({
      tdl_login_state: state,
      tdl_logged_in: state === "logged_in",
      telethon_login_state: "verified",
      telethon_logged_in: true,
      config: { engine: "auto", proxy: "http://127.0.0.1:7897", telethon_api_id: "1", telethon_api_hash: "h" },
    });
    assert.match(info.tdl.pillText, pillRe);
    assert.equal(info.tdl.showBanner, expectBanner, `banner mismatch for ${state}`);
    assert.equal(info.tdl.showLoginActions, expectLoginBtn, `login action mismatch for ${state}`);
    assert.equal(info.telethon.code, "verified");
    assert.match(info.telethon.text, /Telethon：已验证/);
  }

  // Manual verify sends force:true and discards stale response
  ctx.renderStatus({ tdl_login_state: "proxy_timeout", tdl_logged_in: false, config: { proxy: "http://127.0.0.1:7897" } });
  assert.match(element("loginText").textContent, /代理超时/);
  const first = ctx.verifyLogin();
  const second = ctx.verifyLogin();
  assert.equal(pending[0].url, "/api/login/tdl/verify");
  assert.equal(pending[1].url, "/api/login/tdl/verify");
  // Resolve stale first response BEFORE or AFTER second: statusRevision already bumped to 2, so first MUST be ignored!
  pending[0].resolve({ ok: true, tdl_login_state: "logged_out", logged_in: false, message: "stale" });
  await first;
  pending[1].resolve({ ok: true, tdl_login_state: "logged_in", logged_in: true, message: "ok" });
  for (let i = 0; i < 6 && !pending[2]; i++) await Promise.resolve();
  assert.equal(pending[2].url, "/api/status");
  pending[2].resolve({ ok: true, tdl_login_state: "logged_in", tdl_logged_in: true, config: {} });
  await second;
  assert.match(element("loginText").textContent, /已验证/);
});

test("T07–T08: job list renders 3-stage badges, per-item missing page 73, legacy reconcile gate, local repack, and verified read CTA", async () => {
  const {ctx, pending, element} = mount();
  // Unmock renderJobs to exercise the real inline renderer!
  const realScript = fs.readFileSync(path.join(__dirname, "../web/index.html"), "utf8").match(/<script>([\s\S]*?)<\/script>/)[1];
  const realStart = realScript.lastIndexOf("    loadInitialStatus()");
  const elements = new Map();
  const noop = () => {};
  const makeEl = (id) => {
    if (!elements.has(id)) elements.set(id, {
      value: "", innerHTML: "", textContent: "", style: {},
      classList: { add: noop, remove: noop, toggle: noop },
      addEventListener: noop, querySelectorAll: () => [],
    });
    return elements.get(id);
  };
  const calls = [];
  const ctx2 = vm.createContext({
    document: { getElementById: makeEl, addEventListener: noop, querySelectorAll: () => [], body: makeEl("body") },
    window: { addEventListener: noop, confirm: () => true }, console, URLSearchParams, AbortController,
    clearTimeout: noop, setTimeout: () => 1,
  });
  vm.runInContext(realScript.slice(0, realStart), ctx2);
  ctx2.api = async (url, opts) => {
    calls.push({ url, body: opts && opts.body ? JSON.parse(opts.body) : null });
    if (url.endsWith("/reconcile")) return { ok: true, delivery: { selected_files: { summary: "已核对" } } };
    if (url.endsWith("/retry-missing")) return { ok: true, message: "仅补第73页" };
    if (url.endsWith("/repackage")) return { ok: true, message: "重包成功" };
    return { ok: true, jobs: [] };
  };
  ctx2.loadLibrarySummary = ctx2.showToast = ctx2.pollJobs = noop;

  ctx2.renderJobs([
    {
      id: "j-miss73",
      title: "晴空物语",
      url: "https://t.me/demo/41",
      status: "partial",
      stage: "第 73 页损坏",
      percent: 99,
      expected_pages: 120,
      downloaded_pages: 120,
      verified_pages: 119,
      reused_pages: 1,
      comic_id: "c1",
      scope_verified: true,
      media_verified: false,
      archive_built: false,
      full_book_complete: false,
      has_item_records: true,
      missing_slots: [73],
      logs: [],
    },
    {
      id: "j-legacy",
      title: "旧任务无明细",
      url: "https://t.me/demo/42",
      status: "error",
      stage: "部分完成",
      percent: 99,
      expected_pages: 120,
      downloaded_pages: 119,
      verified_pages: 119,
      has_item_records: false,
      needs_reconcile: true,
      logs: [],
    },
    {
      id: "j-verified",
      title: "已核验通过作品",
      url: "https://t.me/demo/43",
      status: "done",
      stage: "完成",
      percent: 100,
      expected_pages: 120,
      downloaded_pages: 120,
      verified_pages: 120,
      comic_id: "c2",
      cbz_path: "c2.cbz",
      scope_verified: true,
      media_verified: true,
      archive_built: true,
      full_book_complete: true,
      has_item_records: true,
      logs: [],
    },
    {
      id: "j-archfail",
      title: "仅归档失败",
      url: "https://t.me/demo/44",
      status: "error",
      stage: "打包失败",
      percent: 100,
      expected_pages: 10,
      downloaded_pages: 10,
      verified_pages: 10,
      folder_path: "f44",
      scope_verified: true,
      media_verified: true,
      archive_built: false,
      archive_error: "临时目录空间不足",
      full_book_complete: false,
      has_item_records: true,
      logs: [],
    },
  ]);

  const html = makeEl("jobsList").innerHTML;
  assert.match(html, /已核验 119\/120，缺第 73 页/);
  assert.match(html, /只补缺页 \(1\)/);
  assert.match(html, /预览已有页（未核验完整）/);
  assert.match(html, /旧任务缺少逐页记录，先重新核对/);
  assert.match(html, /先重新核对/);
  assert.match(html, /全量重下/);
  assert.match(html, /正文核验通过 · 打开阅读/);
  assert.match(html, /仅本地重打包 \(CBZ\)/);
  assert.match(html, /归档失败（旧包已保护）/);

  await ctx2.retryMissingJobItems("j-miss73");
  await ctx2.reconcileJobItems("j-legacy");
  await ctx2.repackageJobOnly("j-archfail", "cbz");
  assert.ok(calls.some((c) => c.url === "/api/jobs/j-miss73/retry-missing"));
  assert.ok(calls.some((c) => c.url === "/api/jobs/j-legacy/reconcile"));
  assert.ok(calls.some((c) => c.url === "/api/jobs/j-archfail/repackage" && c.body.target === "cbz"));
});

test("T09: renderQuotaStatus displays used, in_flight, remaining, unknown_size, and disk_pack_headroom separately", () => {
  const {ctx, element} = mount();
  ctx.renderQuotaStatus({
    used_bytes: 512 * 1024 * 1024,
    used_files: 50,
    in_flight_bytes: 64 * 1024 * 1024,
    in_flight_files: 3,
    remaining_bytes: 448 * 1024 * 1024,
    remaining_files: 47,
    max_download_gb: 1,
    max_download_files: 100,
    unknown_size_count: 2,
    unknown_size_policy: "strict_block",
    disk_pack_headroom_bytes: 2 * 1024 * 1024 * 1024,
    tdl_overshoot_bound: "tdl 采样超量上限 ≤ 1 个批次",
    quota_triggered: false,
  });
  assert.match(element("quotaMetricUsed").textContent, /512.*50 项/);
  assert.match(element("quotaMetricInFlight").textContent, /64.*3 项/);
  assert.match(element("quotaMetricRemaining").textContent, /448.*47 项/);
  assert.match(element("quotaMetricUnknown").textContent, /2 项.*严格拦截/);
  assert.match(element("quotaMetricDisk").textContent, /2\.00? GB/);
  assert.match(element("quotaOvershootHint").textContent, /采样超量上限/);
});
