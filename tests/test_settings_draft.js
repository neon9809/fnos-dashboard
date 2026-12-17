// settings.js 草稿合并逻辑回归测试（最小 DOM 替身，不启动网络）
"use strict";
const fs = require("fs");
const vm = require("vm");

const src = fs.readFileSync(process.argv[2], "utf8");
function mkEl() {
  return {
    textContent: "", innerHTML: "", value: "", checked: false, disabled: false,
    className: "", title: "",
    style: { setProperty() {}, removeProperty() {} },
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    dataset: {}, appendChild() {}, addEventListener() {}, querySelectorAll() { return []; }
  };
}
const els = {};
global.document = {
  getElementById(id) { return els[id] || (els[id] = mkEl()); },
  querySelectorAll() { return []; },
  addEventListener() {},
  visibilityState: "visible",
  createElement() { return mkEl(); }
};
global.window = { devicePixelRatio: 1 };
global.fetch = function () { return new Promise(function () {}); }; // boot 的初始 GET 不落地
global.confirm = function () { return true; };
global.setInterval = function () { return 0; };
global.clearInterval = function () {};
global.setTimeout = function () { return 0; };
global.clearTimeout = function () {};

vm.runInThisContext(src, { filename: "settings.js-inline.js" });
const G = globalThis;

function assert(c, m) { if (!c) { console.error("FAIL: " + m); process.exit(1); } }
function ok(name) { console.log("ok - " + name); }
function clone(o) { return JSON.parse(JSON.stringify(o)); }

// 1) 源文件不再在保存回调里整体覆盖 state
assert(src.indexOf("state = JSON.parse(JSON.stringify(r.config))") === -1,
  "full overwrite removed");
ok("no full state overwrite on save");

// 2) 单项开关：只合并目标模组，保留主题/强调色/B 模组草稿
G.state = {
  theme: "solar", accent: "#123456",
  ext_modules: {
    A: { enabled: true, config: { key: "MASK" } },
    B: { enabled: true, config: { api_key: "draft-b" } }
  }
};
const rToggle = {
  ok: true,
  module: { id: "A", enabled: false, config: { key: "MASK" } },
  config: {
    theme: "midnight", accent: "",
    ext_modules: {
      A: { enabled: false, config: { key: "MASK" } },
      B: { enabled: true, config: { api_key: "MASK" } }
    }
  }
};
G.applyToggleResult("A", false, { key: "MASK" }, rToggle);
assert(G.state.theme === "solar", "theme draft preserved");
assert(G.state.accent === "#123456", "accent draft preserved");
assert(G.state.ext_modules.B.config.api_key === "draft-b", "B draft preserved");
assert(G.state.ext_modules.A.enabled === false, "A updated");
assert(G.serverState.theme === "midnight", "serverState snapshot updated");
ok("toggle merges only target module");

// 3) 保存回包：发送后继续编辑的字段不被旧回包覆盖，未编辑字段采用服务端值
const sent = {
  theme: "midnight", accent: "#111111", temp_unit: "C",
  ext_modules: {
    A: { enabled: false, config: { key: "MASK" } },
    B: { enabled: true, config: { api_key: "MASK" } },
    Old: { enabled: true, config: {} }
  }
};
G.state = clone(sent);
G.state.theme = "solar";                                // 保存期间改主题
G.state.ext_modules.B.config.api_key = "new-edited";    // 保存期间改 B
G.state.ext_modules.C = { enabled: false, config: {} }; // 保存期间新装模组
const srv = {
  theme: "midnight", accent: "#222222", temp_unit: "F",
  ext_modules: {
    A: { enabled: true, config: { key: "MASK" } },       // 服务端另有变化
    B: { enabled: true, config: { api_key: "MASK" } }
  }
};
G.mergeAfterSave(srv, sent);
assert(G.state.theme === "solar", "in-flight theme edit preserved");
assert(G.state.accent === "#222222", "untouched accent takes server value");
assert(G.state.temp_unit === "F", "untouched temp_unit takes server value");
assert(G.state.ext_modules.A.enabled === true, "untouched module takes server value");
assert(G.state.ext_modules.B.config.api_key === "new-edited", "B edit preserved");
assert(("C" in G.state.ext_modules), "module installed during save preserved");
assert(!("Old" in G.state.ext_modules), "server-removed untouched module dropped");
ok("save merge separates server state and local drafts");

console.log("ALL_OK");
