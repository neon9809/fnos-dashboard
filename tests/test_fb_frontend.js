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

// 9) poll 404/非 ok JSON 不标记在线/就绪
global.fetch = () => Promise.resolve({ ok: false, status: 404,
  json: () => Promise.resolve({ ok: false, error: "Not Found" }) });
G.offline = true; G.firstData = false;
G.poll();
realSetTimeout(() => {
  assert(window.__fbReady() === false, "404 must not mark page ready");
  console.log("ALL_OK");
}, 50);
