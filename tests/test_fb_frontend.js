// fb.html 前端逻辑回归测试（无浏览器：用最小 DOM/定时器替身执行页面内联脚本）
"use strict";
const fs = require("fs");

const htmlPath = process.argv[2];
const html = fs.readFileSync(htmlPath, "utf8");
const m = html.match(/<script>([\s\S]*?)<\/script>/);
if (!m) { console.error("no inline script"); process.exit(1); }
let src = m[1];

// 最小 DOM 替身
const elements = {};
function mkEl(id) {
  return {
    id: id, textContent: "", innerHTML: "", className: "",
    style: { props: {}, setProperty(k, v) { this.props[k] = v; },
             getPropertyValue(k) { return this.props[k] || ""; } },
    classList: {
      _s: {},
      add(c) { this._s[c] = true; }, remove(c) { delete this._s[c]; },
      contains(c) { return !!this._s[c]; },
      toggle(c, on) { if (on) this._s[c] = true; else delete this._s[c]; }
    },
    parentElement: null
  };
}
["host", "extra", "pg", "clock", "page", "dots", "left"].forEach(id => elements[id] = mkEl(id));

global.document = {
  documentElement: {
    style: { props: {}, setProperty(k, v) { this.props[k] = v; },
             getPropertyValue(k) { return this.props[k] || ""; } }
  },
  body: mkEl("body"),
  getElementById(id) { return elements[id] || (elements[id] = mkEl(id)); }
};
global.window = {
  innerWidth: 1280, innerHeight: 800,
  __fbReady: null
};
Object.defineProperty(global, "window", { value: window, writable: true });
const realSetTimeout = setTimeout;
const timers = [];
global.setInterval = (fn, ms) => { const t = { fn, ms, cleared: false }; timers.push(t); return t; };
global.clearInterval = (t) => { if (t) t.cleared = true; };
global.setTimeout = (fn, ms) => { return 0; };
global.fetch = () => Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true, config: {}, modules: {} }) });

// 把函数挂到全局后以全局脚本上下文执行页面脚本
const vm = require("vm");
vm.runInThisContext(src, { filename: "fb.html-inline.js" });
// 页面脚本的顶层 var 在全局上下文执行后成为全局属性
const G = globalThis;

function assert(cond, msg) {
  if (!cond) { console.error("FAIL: " + msg); process.exit(1); }
}
function ok(name) { console.log("ok - " + name); }

// 1) 天气单开（无日历）也要生成 calwx 页
G.modules = { weather: { current: { temp: 20 }, daily: [] } };
G.cfg = { album_mode: "filler" };
let pages = G.buildPages();
assert(pages.some(p => p.k === "calwx"), "weather-only must add calwx page");
ok("weather-only enters page list");

// 2) 日历单开也生成 calwx；两者都开同一页
G.modules = { calendar: { year: 2026, month: 12, day: 17, weekday: "周三", weeks: [] } };
assert(G.buildPages().some(p => p.k === "calwx"), "calendar-only must add calwx");
G.modules.calendar.weeks = [];
G.modules.weather = { current: { temp: 20 }, daily: [] };
assert(G.buildPages().filter(p => p.k === "calwx").length === 1, "both -> one calwx page");
ok("calendar/weather page list combos");

// 3) 浅色主题不产生 NaN 底色，正文色正确
G.cfg = { theme: "sakura", rotate_seconds: 15 };
G.applyCfg();
const props = document.documentElement.style.props;
assert(props["--panel"] === "#ffffff" && !/NaN/.test(props["--panel"]), "sakura panel");
assert(props["--text"] === "#402a35" && props["--dim"] === "#8c5d70", "sakura text/dim");
assert(G.blend("#0a1322", "#e8eefb", 0.5) === "rgb(121,129,143)", "blend with explicit t");
ok("light theme palette & blend");

// 4) 华氏度换算
G.cfg = { theme: "midnight", temp_unit: "F" };
G.applyCfg();
assert(G.tempFmt(20, 0, true) === "68℉", "20C -> 68F, got " + G.tempFmt(20, 0, true));
assert(G.tempFmt(0, 1, false) === "32.0", "0C -> 32.0F");
G.cfg = { theme: "midnight", temp_unit: "C" };
G.applyCfg();
assert(G.tempFmt(20, 0, true) === "20℃", "20C -> 20°C");
ok("temperature unit conversion");

// 5) 中位数偶数样本取平均
assert(G.med([20, 80]) === 50, "median even = 50");
assert(G.med([30, 10, 20]) === 20, "median odd = 20");
ok("median helper");

// 6) 翻页定时器随 rotate_seconds 变化重建
G.cfg = { theme: "midnight", rotate_seconds: 60 };
G.applyCfg();
const active = timers.filter(t => !t.cleared && t.ms === 60000);
assert(active.length === 1, "rotate timer rescheduled to 60s");
ok("rotate timer follows config");

// 7) Plan 卡第 3 个窗口 pct 为字符串时不拼入 HTML
let cell = G.planCell({ title: "x", windows: [
  { label: "a", pct: 10, remain_s: 60 },
  { label: "b", pct: 20, remain_s: 60 },
  { label: "c", pct: "<img onerror=alert(1)>", remain_s: 60 }
] });
assert(cell.indexOf("<img onerror") === -1, "non-numeric pct must not inject HTML");
assert(cell.indexOf("c --%") !== -1, "non-numeric pct rendered as --");
ok("plan extra window pct unknown rendered as --");

// 8) ring 文字不再放在旋转的 SVG 根上，只旋转圆环组
let svg = G.ring(50, 50, "%", 96, "#fff");
assert(svg.indexOf('<g transform="rotate(-90 ') !== -1, "ring circles rotated in <g>");
ok("ring label stays upright");

// 10) 天气首取失败（无数据）不得显示“缓存”
let wxErr = G.wxCardHtml({ provider: "open-meteo", city: "x", current: {},
  daily: [], error: "网络错误" });
assert(wxErr.indexOf("网络错误") !== -1 && wxErr.indexOf("缓存") === -1,
  "first failure must not claim stale cache");
let wxStale = G.wxCardHtml({ provider: "open-meteo", city: "x",
  current: { temp: 20, text: "晴" }, daily: [{ date: "2026-12-17", max: 21, min: 10 }],
  error: "网络错误", stale: true });
assert(wxStale.indexOf("缓存") !== -1, "stale fallback labelled cache");
ok("weather first-failure vs stale cache label");

// 11) 华氏度下温度环仍按摄氏刻度（40°C 不因显示 104℉ 变满环）
G.cfg = { theme: "midnight", temp_unit: "F", rotate_seconds: 15, refresh: 2 };
G.applyCfg();
const origRing = G.ring;
const ringCalls = [];
G.ring = function (pct, val, unit, size, color, tick) {
  ringCalls.push({ pct: pct, val: val, unit: unit });
  return origRing.apply(null, arguments);
};
G.tempTile([{ label: "CPU", chip: "coretemp", celsius: 40 }], true);
G.ring = origRing;
assert(ringCalls.length === 1 && ringCalls[0].pct === 40,
  "temp ring scale stays Celsius: " + JSON.stringify(ringCalls[0]));
assert(ringCalls[0].val === "104" && ringCalls[0].unit === "℉",
  "temp ring label shows Fahrenheit");
ok("temp ring scale independent of unit");

// 12) 刷新间隔随 cfg.refresh 重建；screen_inches 产生缩放
G.cfg = { theme: "midnight", rotate_seconds: 15, refresh: 30, screen_inches: 24 };
G.applyCfg();
assert(timers.filter(t => !t.cleared && t.ms === 30000).length === 1,
  "poll timer rescheduled to 30s");
assert(document.body.style.zoom === "0.75", "body zoom for 24 inch: " + document.body.style.zoom);
G.cfg = { theme: "midnight", rotate_seconds: 15, refresh: 2, screen_inches: 0 };
G.applyCfg();
assert(document.body.style.zoom === "", "zoom cleared when screen_inches=0");
ok("poll interval and screen_inches zoom");

// 13) 相同页面内容不重复重建 DOM
let htmlSets = 0, curHtml = "";
Object.defineProperty(elements.page, "innerHTML", {
  get() { return curHtml; },
  set(v) { curHtml = v; htmlSets++; },
  configurable: true
});
G.pages = [{ k: "system" }];
G.pageIdx = 0;
G.sysData = { stats: { cpu: { usage: 10, cores: [], core_count: 1, load: [0, 0, 0] },
  memory: {}, disks: [], net: { ifaces: [] }, temps: { sensors: [] } } };
G.renderPage();
G.renderPage();
assert(htmlSets === 1, "unchanged page must not rebuild DOM, sets=" + htmlSets);
G.sysData.stats.cpu.usage = 55;
G.renderPage();
assert(htmlSets === 2, "changed data re-renders");
ok("renderPage skips identical DOM rebuild");

// 14) poll 乱序：status/modules 作为同一代原子应用，不混代
function deferred() {
  let resolve;
  const promise = new Promise(r => { resolve = r; });
  return { promise, resolve };
}
function okResp(data) {
  return { ok: true, json: () => Promise.resolve(data) };
}
const d1s = deferred(), d2s = deferred(), d2m = deferred();
let statusCalls = 0;
global.fetch = function (url) {
  if (url === "api/status") {
    statusCalls++;
    return statusCalls === 1 ? d1s.promise : d2s.promise;
  }
  if (url === "api/modules") return d2m.promise;
  if (url === "api/photos/info") return Promise.resolve(okResp({ ok: true, exists: false }));
  return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({ ok: false }) });
};
G.appliedSeq = 0; G.pollSeq = 0; G.firstData = false; G.offline = true;
G.poll();               // 第 1 轮 status 挂起
G.poll();               // 第 2 轮 status 挂起
(async function () {
  // 第 2 轮先返回（含新版主机与模组），置为已应用第 2 代
  d2s.resolve(okResp({ ok: true, config: { theme: "midnight", refresh: 2, rotate_seconds: 15 },
    stats: { host: { hostname: "host2" }, cpu: {}, memory: {}, disks: [], net: { ifaces: [] }, temps: { sensors: [] } } }));
  await new Promise(r => realSetTimeout(r, 10));
  d2m.resolve(okResp({ ok: true, config: { theme: "midnight", refresh: 2, rotate_seconds: 15 },
    modules: { calendar: { year: 2026, month: 12, day: 17, weekday: "周三", weeks: [] } } }));
  await new Promise(r => realSetTimeout(r, 10));
  // 第 1 轮旧 status 后到，不得覆盖第 2 代，也不得再请求第 1 轮 modules
  d1s.resolve(okResp({ ok: true, config: { theme: "midnight", refresh: 2, rotate_seconds: 15 },
    stats: { host: { hostname: "host1" }, cpu: {}, memory: {}, disks: [], net: { ifaces: [] }, temps: { sensors: [] } } }));
  await new Promise(r => realSetTimeout(r, 20));
  assert(G.sysData.stats.host.hostname === "host2", "stale poll must not overwrite status");
  assert(G.modules.calendar && G.pages.some(p => p.k === "calwx"), "modules from gen 2 applied");
  assert(G.appliedSeq === 2, "appliedSeq is gen 2");
  ok("poll status/modules applied atomically (no mixed generation)");

  // 9) poll 404/非 ok JSON 不标记在线/就绪
  global.fetch = () => Promise.resolve({ ok: false, status: 404,
    json: () => Promise.resolve({ ok: false, error: "Not Found" }) });
  G.offline = true; G.firstData = false; G.pollSeq = 0; G.appliedSeq = 0;
  G.poll();
  await new Promise(r => realSetTimeout(r, 30));
  assert(window.__fbReady() === false, "404 must not mark page ready");
  console.log("ALL_OK");
})().catch(function (e) { console.error("FAIL async: " + (e && e.stack || e)); process.exit(1); });
