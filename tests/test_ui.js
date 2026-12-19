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
