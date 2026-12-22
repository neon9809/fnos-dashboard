/* 设置页逻辑：左配置右预览，保存后 POST /api/settings 同步到显示屏 */
"use strict";

/* 主题色板正本在 style.css 的 body[data-theme] 变量：
   bg = 各主题 --bg1（与 fb_render.PALETTES 一致），accent = 默认强调色 */
var THEMES = [
  { id: "midnight", name: "午夜蓝", bg: "#0a1322", accent: "#3b82f6" },
  { id: "graphite", name: "石墨黑", bg: "#0e1013", accent: "#2dd4bf" },
  { id: "emerald",  name: "翡翠绿", bg: "#04231a", accent: "#34d399" },
  { id: "solar",    name: "日光橙", bg: "#1c1204", accent: "#f59e0b" },
  { id: "sakura",   name: "樱粉",   bg: "#fdf1f6", accent: "#ec4899" },
  { id: "light",    name: "云白",   bg: "#f1f4f9", accent: "#2563eb" }
];
var PRESET_ACCENTS = [
  "#3b82f6", "#22d3ee", "#2dd4bf", "#34d399", "#a3e635", "#facc15",
  "#f59e0b", "#fb7185", "#ec4899", "#a78bfa", "#f43f5e", "#94a3b8"
];
var CARD_LABELS = {
  cpu: "CPU", memory: "内存", disk: "存储空间", diskio: "磁盘 IO",
  network: "网络", temperature: "温度", info: "系统信息"
};
var VERIFY_BADGE = {
  verified: ["verified", "✓ 已验证"],
  untrusted: ["untrusted", "⚠ 未知签名者"],
  unsigned: ["unsigned", "未签名"]
};
var QWEATHER_MASK = "••••••••";
/* 类型 ID 以和风官方文档为准：
   https://dev.qweather.com/docs/api/indices/indices-type/ */
var QWEATHER_INDICES_MAX = 4;   // 显示屏天气卡最多展示 4 个指数
var QWEATHER_INDICES = [
  { id: "1",  name: "运动" },
  { id: "2",  name: "洗车" },
  { id: "3",  name: "穿衣" },
  { id: "4",  name: "钓鱼" },
  { id: "5",  name: "紫外线" },
  { id: "6",  name: "旅游" },
  { id: "7",  name: "花粉过敏" },
  { id: "8",  name: "舒适度" },
  { id: "9",  name: "感冒" },
  { id: "10", name: "空气污染扩散" },
  { id: "11", name: "空调开启" },
  { id: "12", name: "太阳镜" },
  { id: "13", name: "化妆" },
  { id: "14", name: "晾晒" },
  { id: "15", name: "交通" },
  { id: "16", name: "防晒" }
];

var state = null;   // 本地可编辑草稿
var serverState = null;   // 最近一次服务器已保存的（脱敏）配置
var stateLoaded = false;
var previewTimer = null;
var fbInfo = null;
var fbModeOptions = [];
var fbModeStatus = null;
var fbModeBusy = false;

function deepCopy(o) { return JSON.parse(JSON.stringify(o)); }

/* 单项/全量响应合并：服务端只保存状态，本地草稿仅在未被改动时同步 */
function mergeServerState(r) {
  if (!r || !r.config) return null;
  serverState = deepCopy(r.config);
  return serverState;
}

/* 单项开关响应合并：只更新该模组，不触碰其他模组/主题/强调色草稿 */
function applyToggleResult(mid, on, conf, r) {
  if (r && r.config) serverState = deepCopy(r.config);
  if (!state) return;
  if (!state.ext_modules) state.ext_modules = {};
  var srvMod = (r && r.module) || ((r && r.config && r.config.ext_modules) || {})[mid];
  var cur = state.ext_modules[mid] || { enabled: false, config: {} };
  var next = deepCopy(cur);
  next.enabled = on;
  if (srvMod && srvMod.config &&
      JSON.stringify(cur.config || {}) === JSON.stringify(conf || {})) {
    next.config = deepCopy(srvMod.config);
  } else if (!next.config) {
    next.config = conf;
  }
  state.ext_modules[mid] = next;
}

/* 保存回包：仅当某字段自发送后未被再次编辑才用服务端值覆盖 */
function mergeAfterSave(srv, sent) {
  if (!state || !srv || !sent) return;
  Object.keys(srv).forEach(function (k) {
    if (k === "ext_modules") return;
    if (JSON.stringify(state[k]) === JSON.stringify(sent[k])) {
      state[k] = deepCopy(srv[k]);
    }
  });
  if (!state.ext_modules) state.ext_modules = {};
  var srvExt = srv.ext_modules || {};
  var sentExt = sent.ext_modules || {};
  Object.keys(srvExt).forEach(function (mid) {
    if (JSON.stringify(state.ext_modules[mid]) === JSON.stringify(sentExt[mid])
        || !(mid in state.ext_modules)) {
      state.ext_modules[mid] = deepCopy(srvExt[mid]);
    }
  });
  Object.keys(state.ext_modules).forEach(function (mid) {
    if (!(mid in srvExt) && (mid in sentExt) &&
        JSON.stringify(state.ext_modules[mid]) === JSON.stringify(sentExt[mid])) {
      delete state.ext_modules[mid];
    }
  });
}

function api(method, url, body, raw) {
  var opts = { method: method };
  if (body !== undefined) {
    if (raw) { opts.body = body; }
    else {
      opts.headers = { "Content-Type": "application/json" };
      opts.body = JSON.stringify(body);
    }
  }
  return fetch(url, opts).then(function (r) {
    return r.json().catch(function () { throw new Error("HTTP " + r.status); })
      .then(function (j) {
        if (!r.ok || j.ok === false) throw new Error(j.error || ("HTTP " + r.status));
        return j;
      });
  });
}

function toast(msg, ok) {
  var el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(el._t);
  el._t = setTimeout(function () { el.classList.add("hidden"); }, 2600);
}

function riskConfirm() {
  return new Promise(function (resolve) {
    var mask = document.getElementById("risk-mask");
    mask.classList.remove("hidden");
    function done(v) {
      mask.classList.add("hidden");
      document.getElementById("risk-ok").onclick = null;
      document.getElementById("risk-cancel").onclick = null;
      resolve(v);
    }
    document.getElementById("risk-ok").onclick = function () { done(true); };
    document.getElementById("risk-cancel").onclick = function () { done(false); };
  });
}

/* ---------------- 主题 ---------------- */
function renderThemes() {
  var grid = document.getElementById("theme-grid");
  grid.textContent = "";
  THEMES.forEach(function (t) {
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "theme-card" + (state.theme === t.id ? " active" : "");
    var prev = document.createElement("div");
    prev.className = "theme-preview";
    prev.style.background = t.bg;
    prev.style.setProperty("--tc-accent", state.accent || t.accent);
    var name = document.createElement("span");
    name.className = "theme-name";
    name.textContent = t.name;
    btn.appendChild(prev);
    btn.appendChild(name);
    btn.addEventListener("click", function () {
      state.theme = t.id;
      renderThemes();
      renderSwatches();
    });
    grid.appendChild(btn);
  });
}

function renderSwatches() {
  var wrap = document.getElementById("accent-swatches");
  wrap.textContent = "";
  PRESET_ACCENTS.forEach(function (color) {
    var b = document.createElement("button");
    b.type = "button";
    b.className = "swatch" + (state.accent === color ? " active" : "");
    b.style.setProperty("--sw", color);
    b.title = color;
    b.addEventListener("click", function () {
      state.accent = color;
      renderThemes();   // 主题卡预览即时跟随强调色（内部重绘强调色区）
      renderSwatches();
    });
    wrap.appendChild(b);
  });
  document.getElementById("accent-picker").value = state.accent || themeAccent(state.theme);
}

function themeAccent(id) {
  for (var i = 0; i < THEMES.length; i++) if (THEMES[i].id === id) return THEMES[i].accent;
  return "#3b82f6";
}

/* ---------------- 显示 ---------------- */
function renderCards() {
  var wrap = document.getElementById("card-toggles");
  wrap.textContent = "";
  Object.keys(CARD_LABELS).forEach(function (k) {
    var row = document.createElement("label");
    row.className = "toggle-row";
    var span = document.createElement("span");
    span.textContent = CARD_LABELS[k];
    var cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = !!state.cards[k];
    cb.addEventListener("change", function () { state.cards[k] = cb.checked; });
    row.appendChild(span);
    row.appendChild(cb);
    wrap.appendChild(row);
  });
}

function renderSeg() {
  document.querySelectorAll("#seg-rotate button").forEach(function (b) {
    b.classList.toggle("active", parseInt(b.dataset.v, 10) === state.fb_rotate);
  });
}

/* ---------------- 显示器 ---------------- */
function renderFbInfo(info) {
  var el = document.getElementById("fb-info");
  if (!info || !info.exists) {
    el.innerHTML = "未检测到 <b>/dev/fb0</b>（当前环境无帧缓冲输出设备）。";
    return;
  }
  var lines = [];
  lines.push("分辨率 <b>" + info.w + " × " + info.h + "</b> @ " + info.bpp + "bpp");
  lines.push("渲染进程：" + (info.renderer_running
    ? '<span class="ok">运行中</span>'
    : '<span class="bad">未运行</span>（保存设置后会自动拉起；若仍不显示请检查日志）'));
  el.innerHTML = lines.join("<br>");
}

function renderFbModeState(st, fromTick) {
  if (st) fbModeStatus = st;
  st = fbModeStatus || {};
  var pending = st.pending || null;
  var sel = document.getElementById("set-fb-mode");
  var btnTest = document.getElementById("fb-mode-test");
  var btnOk = document.getElementById("fb-mode-confirm");
  var btnCancel = document.getElementById("fb-mode-cancel");
  if (!sel || !btnTest) return;
  sel.disabled = fbModeBusy || !!pending || !fbModeOptions.length;
  btnTest.disabled = fbModeBusy || !!pending || !fbModeOptions.length;
  btnOk.disabled = fbModeBusy || !pending || !!pending.rolling_back;
  btnCancel.disabled = fbModeBusy || !pending;
  var msg = document.getElementById("fb-mode-status");
  if (pending && pending.rolling_back) {
    msg.textContent = "正在恢复原分辨率（后台重试中），恢复完成前不能确认。";
  } else if (pending) {
    var left = Math.max(0, Math.ceil(Number(pending.remaining) || 0));
    msg.textContent = "正在测试 " + pending.label + "，剩余约 " + left +
      " 秒未确认将自动恢复。确认后才会写入设置。";
  } else if (!fromTick) {
    if (st.error) msg.textContent = st.error;
    else if (st.notice) msg.textContent = st.notice;
    else msg.textContent = "只使用显示器当前报告的原生模式；测试 15 秒，确认后才会保存。";
  }
}

function loadFbModes(preferToken) {
  return api("GET", "api/fb/modes").then(function (r) {
    fbModeOptions = r.modes || [];
    var sel = document.getElementById("set-fb-mode");
    var old = preferToken || sel.value;
    sel.innerHTML = "";
    fbModeOptions.forEach(function (m) {
      var opt = document.createElement("option");
      opt.value = m.token;
      var prefix = (!m.system && m.connector) ? (m.connector + " · ") : "";
      opt.disabled = m.supported === false;
      opt.textContent = prefix + m.label + (m.preferred ? "（显示器首选）" : "") +
        (m.current ? "（当前）" : "") + (m.supported === false ? "（超出渲染上限）" : "");
      sel.appendChild(opt);
    });
    var tokens = fbModeOptions.map(function (m) { return m.token; });
    var current = r.status && r.status.current_token;
    if (old && tokens.indexOf(old) >= 0) sel.value = old;
    else if (current && tokens.indexOf(current) >= 0) sel.value = current;
    else if (r.preferred_token) sel.value = r.preferred_token;
    renderFbModeState(r.status || {});
  }).catch(function (e) {
    fbModeOptions = [];
    var msg = document.getElementById("fb-mode-status");
    msg.textContent = e.message || "无法读取原生分辨率列表（请先启用显示器输出并保存）";
    renderFbModeState({ error: msg.textContent });
  });
}

function testSelectedFbMode() {
  var token = document.getElementById("set-fb-mode").value;
  if (!token || fbModeBusy) return;
  fbModeBusy = true;
  renderFbModeState();
  api("POST", "api/fb/mode/test", { token: token }).then(function (r) {
    fbModeBusy = false;
    renderFbModeState(r.status);
    toast("分辨率测试已开始，请查看物理屏幕", true);
  }).catch(function (e) {
    fbModeBusy = false;
    renderFbModeState({ error: e.message });
    toast(e.message, false);
  });
}

function confirmTestedFbMode() {
  if (fbModeBusy) return;
  fbModeBusy = true;
  renderFbModeState();
  api("POST", "api/fb/mode/confirm", {}).then(function (r) {
    fbModeBusy = false;
    renderFbModeState(r.status);
    toast("已保留屏幕分辨率", true);
    loadFbModes();
    api("GET", "api/fb/info").then(function (d) { fbInfo = d.fb; renderFbInfo(fbInfo); });
  }).catch(function (e) {
    fbModeBusy = false;
    renderFbModeState({ error: e.message });
    toast(e.message, false);
  });
}

function cancelTestedFbMode() {
  if (fbModeBusy) return;
  fbModeBusy = true;
  renderFbModeState();
  api("POST", "api/fb/mode/cancel", {}).then(function (r) {
    fbModeBusy = false;
    renderFbModeState(r.status);
    toast("已恢复原分辨率", true);
    loadFbModes();
  }).catch(function (e) {
    fbModeBusy = false;
    renderFbModeState({ error: e.message });
    toast(e.message, false);
  });
}

/* ---------------- 模组 ---------------- */
function bindBuiltinMods() {
  document.getElementById("mod-calendar").checked = !!state.modules.calendar;
  document.getElementById("mod-weather").checked = !!state.modules.weather;
  document.getElementById("set-city").value = state.weather_city;
  document.getElementById("set-wprovider").value = state.weather_provider || "open-meteo";
  document.getElementById("set-qhost").value = state.qweather_host || "devapi.qweather.com";
  document.getElementById("set-qkey").value = state.qweather_key ? QWEATHER_MASK : "";
  document.getElementById("set-wloc").value = state.weather_location;
  renderQweatherFields();
  renderIndexCheckboxes();
}

function renderQweatherFields() {
  var box = document.getElementById("qweather-fields");
  if (!box) return;
  box.classList.toggle("hidden", (state.weather_provider || "open-meteo") !== "qweather");
}

function renderIndexCheckboxes() {
  var wrap = document.getElementById("idx-checkboxes");
  if (!wrap) return;
  wrap.textContent = "";
  var enabled = (state.qweather_indices || "7,9").split(",").filter(Boolean);
  QWEATHER_INDICES.forEach(function (idx) {
    var lab = document.createElement("label");
    var cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = enabled.indexOf(idx.id) >= 0;
    cb.addEventListener("change", function () {
      var set = new Set((state.qweather_indices || "").split(",").filter(Boolean));
      if (cb.checked) {
        if (set.size >= QWEATHER_INDICES_MAX) {
          cb.checked = false;
          toast("生活指数最多选择 " + QWEATHER_INDICES_MAX + " 个", false);
          return;
        }
        set.add(idx.id);
      } else {
        set.delete(idx.id);
      }
      state.qweather_indices = Array.from(set).join(",") || "7,9";
    });
    var span = document.createElement("span");
    span.textContent = idx.name;
    lab.appendChild(cb);
    lab.appendChild(span);
    wrap.appendChild(lab);
  });
}

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) {
    return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
  });
}

var kernelPollTimer;
function renderKernelBoot() {
  clearTimeout(kernelPollTimer);
  var el = document.getElementById("kernel-boot");
  api("GET", "api/fb/boot").then(function (d) {
    var line;
    var st = d.state || (d.boot && d.boot.state) || "";
    if (st === "error") {
      line = "失败：" + (d.boot && d.boot.error ? esc(d.boot.error) : "未知原因")
        + "（正在自动重试）";
    } else if (st === "ready" && d.renderer) {
      line = "渲染内核就绪，显示器运行中"
        + (d.frame_age != null ? "（最近出帧 " + Number(d.frame_age).toFixed(0) + "s 前）" : "");
      if (d.boot && d.boot.pages) line += " · 第 " + Number(d.boot.index) + " / " + Number(d.boot.pages) + " 页";
    } else if (st === "idle") {
      line = "显示器未启用";
    } else if (st === "unsupported") {
      line = "不可用：" + (d.boot && d.boot.error ? esc(d.boot.error) : "内置渲染内核不可用")
        + "（请安装与设备架构匹配的安装包）";
    } else if (st === "starting" || st === "stopped") {
      line = d.renderer ? "渲染管线启动中…" : "渲染进程未运行";
    } else if (d.renderer) {
      line = "渲染进程运行中";
    } else {
      line = "正在准备渲染内核…";
    }
    el.innerHTML = line;
    clearTimeout(kernelPollTimer);
    if (d.renderer || st === "starting")
      kernelPollTimer = setTimeout(renderKernelBoot, st === "ready" ? 3000 : 1500);
  }).catch(function () { el.innerHTML = "状态读取失败。"; });
}

function renderPhoto() {
  var img = document.getElementById("photo-preview");
  api("GET", "api/photos/info").then(function (d) {
    if (d.exists) {
      img.src = "api/photos/current?t=" + Date.now();
      img.classList.remove("hidden");
    } else {
      img.classList.add("hidden");
    }
  }).catch(function () { img.classList.add("hidden"); });
}

function renderExtModules() {
  var wrap = document.getElementById("ext-list");
  wrap.textContent = "";
  api("GET", "api/ext/modules").then(function (data) {
    var list = data.modules || [];
    if (!list.length) {
      var empty = document.createElement("p");
      empty.className = "hint";
      empty.textContent = "尚未安装扩展模组。点击「安装示例模组」体验，或参阅 MODULE_SPEC.md 自行开发。";
      wrap.appendChild(empty);
      return;
    }
    list.forEach(function (m) {
      var item = document.createElement("div");
      item.className = "ext-item";

      var head = document.createElement("div");
      head.className = "ext-head";
      var name = document.createElement("span");
      name.className = "ext-name";
      name.textContent = m.name + "（" + m.id + " v" + m.version + "）";
      var meta = document.createElement("div");
      meta.className = "ext-meta";
      meta.textContent = (m.author ? "作者 " + m.author + " · " : "")
        + (m.desc || "");
      head.appendChild(name);
      var v = m.verify || {};
      var badge = VERIFY_BADGE[v.status] || ["unsigned", "未签名"];
      var badgeEl = document.createElement("span");
      badgeEl.className = "badge " + badge[0];
      badgeEl.title = v.signer_id ? "签名者 " + v.signer_id + "（" + (v.key_id || "") + "）" : "";
      badgeEl.textContent = badge[1];
      head.appendChild(badgeEl);
      item.appendChild(head);
      item.appendChild(meta);

      var cfgBox = document.createElement("div");
      cfgBox.className = "ext-config";
      var toggleRow = document.createElement("label");
      toggleRow.className = "toggle-row";
      var tSpan = document.createElement("span");
      tSpan.textContent = "启用（加入轮换）";
      var tCb = document.createElement("input");
      tCb.type = "checkbox";
      tCb.checked = !!m.enabled;
      tCb.addEventListener("change", function () {
        // 单项接口：不触发整页 save()，不提交其他未保存修改；仍带上本模组已输入配置
        var prev = state.ext_modules[m.id] || {};
        var conf = (prev.config && Object.keys(prev.config).length)
          ? prev.config : (m.config || {});
        function doToggle(on) {
          api("POST", "api/ext/enable", { id: m.id, enabled: on, config: conf })
            .then(function (r) {
              applyToggleResult(m.id, on, conf, r);
              m.enabled = on;
              toast((on ? "已启用 " : "已停用 ") + m.id, true);
            }).catch(function (e) {
              tCb.checked = !on;
              toast("切换失败：" + e.message, false);
            });
        }
        if (!tCb.checked) { doToggle(false); return; }
        riskConfirm().then(function (yes) {
          if (!yes) { tCb.checked = false; return; }
          doToggle(true);
        });
      });
      toggleRow.appendChild(tSpan);
      toggleRow.appendChild(tCb);
      cfgBox.appendChild(toggleRow);

      (m.config_schema || []).forEach(function (f) {
        if (!f.field) return;
        var row = document.createElement("label");
        row.className = "field";
        var lab = document.createElement("span");
        lab.textContent = f.label || f.field;
        var input;
        if (f.type === "select" && Array.isArray(f.options)) {
          input = document.createElement("select");
          input.className = "text-input";
          f.options.forEach(function (op) {
            var opt = document.createElement("option");
            opt.value = op.value;
            opt.textContent = op.label || op.value;
            input.appendChild(opt);
          });
        } else {
          input = document.createElement("input");
          input.className = "text-input";
          input.type = f.type === "password" ? "password"
            : f.type === "number" ? "number" : "text";
        }
        var cur = (m.config || {})[f.field];
        input.value = cur === undefined ? (f.default == null ? "" : f.default) : cur;
        input.addEventListener("change", function () {
          var conf = (state.ext_modules[m.id] || (state.ext_modules[m.id] = {
            enabled: !!m.enabled, config: {}
          })).config;
          conf[f.field] = f.type === "number"
            ? (parseFloat(input.value) || 0) : input.value;
        });
        row.appendChild(lab);
        row.appendChild(input);
        cfgBox.appendChild(row);
      });

      var del = document.createElement("button");
      del.className = "btn-mini danger-mini";
      del.textContent = "卸载";
      del.addEventListener("click", function () {
        if (!confirm("卸载模组 " + m.id + "？")) return;
        api("POST", "api/ext/uninstall", { id: m.id }).then(function (r) {
          // 只移除该模组条目并更新服务端快照；不覆盖其他未保存草稿
          mergeServerState(r);
          if (!state.ext_modules) state.ext_modules = {};
          delete state.ext_modules[m.id];
          toast("已卸载 " + m.id, true);
          renderExtModules();
        }).catch(function (e) { toast("卸载失败：" + e.message, false); });
      });
      cfgBox.appendChild(del);
      item.appendChild(cfgBox);
      wrap.appendChild(item);
    });
  }).catch(function (e) {
    var err = document.createElement("p");
    err.className = "hint";
    err.textContent = "模组列表加载失败：" + e.message;
    wrap.appendChild(err);
  });
}

function installExt(bytes, filename) {
  return riskConfirm().then(function (yes) {
    if (!yes) return null;
    return api("POST", "api/ext/install?filename=" + encodeURIComponent(filename),
               bytes, true)
      .then(function (r) {
        var v = (r.manifest || {})._verify || {};
        mergeServerState(r);
        var srvCfg = r.config || {};
        if (r.module && r.module.id) {
          if (!state) state = deepCopy(srvCfg);
          if (!state.ext_modules) state.ext_modules = {};
          var mid = r.module.id;
          var srvAll = (srvCfg.ext_modules || {})[mid] || r.module;
          if (!(mid in state.ext_modules)) {
            state.ext_modules[mid] = deepCopy(srvAll);
          } else {
            var conf = state.ext_modules[mid].config || {};
            Object.keys(r.module.config || {}).forEach(function (k) {
              if (!(k in conf)) conf[k] = r.module.config[k];
            });
            state.ext_modules[mid].config = conf;
          }
        }
        toast("安装成功（" + (VERIFY_BADGE[v.status] || ["", v.status || "未签名"])[1] + "）", true);
        renderExtModules();
      });
  });
}

function renderKeys() {
  var wrap = document.getElementById("key-list");
  wrap.textContent = "";
  api("GET", "api/ext/keys").then(function (data) {
    var keys = data.keys || [];
    if (!keys.length) {
      var p = document.createElement("p");
      p.className = "hint";
      p.textContent = "尚未添加信任密钥。签名者的公钥加入后，其模组将显示「✓ 已验证」。";
      wrap.appendChild(p);
      return;
    }
    keys.forEach(function (k) {
      var item = document.createElement("div");
      item.className = "key-item";
      var name = document.createElement("b");
      name.textContent = k.name || "未命名";
      var code = document.createElement("code");
      code.textContent = k.key_id;
      item.appendChild(name);
      item.appendChild(code);
      if (k.builtin) {
        var tag = document.createElement("code");
        tag.textContent = "内置";
        tag.title = "随应用内置的信任密钥，不可移除";
        item.appendChild(tag);
      } else {
        var del = document.createElement("button");
        del.className = "btn-mini";
        del.textContent = "移除";
        del.addEventListener("click", function () {
          api("DELETE", "api/ext/keys", { key_id: k.key_id })
            .then(renderKeys)
            .catch(function (e) { toast("移除失败：" + e.message, false); });
        });
        item.appendChild(del);
      }
      wrap.appendChild(item);
    });
  });
}

/* ---------------- 保存 ---------------- */
function save() {
  if (!stateLoaded || !state) return;
  var btn = document.getElementById("btn-save");
  var st = document.getElementById("save-state");
  btn.disabled = true;
  st.className = "";
  st.textContent = "保存中…";
  var sent = deepCopy({
    theme: state.theme,
    accent: state.accent,
    refresh: state.refresh,
    temp_unit: state.temp_unit,
    cards: state.cards,
    fb_enabled: state.fb_enabled,
    rotate_seconds: state.rotate_seconds,
    screen_inches: state.screen_inches,
    fb_rotate: state.fb_rotate,
    modules: state.modules,
    weather_city: state.weather_city,
    weather_provider: state.weather_provider,
    qweather_host: state.qweather_host,
    qweather_key: state.qweather_key,
    weather_location: state.weather_location,
    qweather_indices: state.qweather_indices,
    ext_modules: state.ext_modules,
    album_mode: state.album_mode || "filler"
  });
  api("POST", "api/settings", sent).then(function (r) {
    // 仅同步保存后未再被编辑的字段；期间继续编辑的内容保留为草稿
    if (r && r.config) {
      mergeServerState(r);
      mergeAfterSave(r.config, sent);
      document.getElementById("set-qkey").value = state.qweather_key ? QWEATHER_MASK : "";
      bindBuiltinMods();
      renderExtModules();
    }
    st.className = "ok";
    st.textContent = "已保存，约 2 秒内同步到显示屏";
    toast("已同步到显示屏", true);
    renderKernelBoot();
    refreshPreview();
  }).catch(function (e) {
    st.className = "err";
    st.textContent = "保存失败：" + e.message;
  }).finally(function () {
    btn.disabled = false;
    setTimeout(function () { st.textContent = ""; }, 4000);
  });
}

/* ---------------- 预览 ---------------- */
function previewEnabled() {
  return document.visibilityState !== "hidden" && fbInfo && fbInfo.exists
    && document.getElementById("preview-auto").checked;
}
function refreshPreview() {
  if (!fbInfo || !fbInfo.exists) {
    document.getElementById("fb-preview").classList.add("hidden");
    document.getElementById("preview-placeholder").classList.remove("hidden");
    return;
  }
  var img = document.getElementById("fb-preview");
  var ph = document.getElementById("preview-placeholder");
  img.src = "api/fb/dump.png?t=" + Date.now();
  img.onload = function () { ph.classList.add("hidden"); img.classList.remove("hidden"); };
  img.onerror = function () { img.classList.add("hidden"); ph.classList.remove("hidden"); };
}

function restartPreviewTimer() {
  clearInterval(previewTimer);
  previewTimer = null;
  if (previewEnabled()) {
    previewTimer = setInterval(function () {
      if (previewEnabled()) refreshPreview();
    }, 3000);
  }
}

/* ---------------- 初始化 ---------------- */
function bindUI() {
  document.querySelectorAll("#tabs button").forEach(function (b) {
    b.addEventListener("click", function () {
      document.querySelectorAll("#tabs button").forEach(function (x) { x.classList.remove("active"); });
      document.querySelectorAll(".tab").forEach(function (x) { x.classList.remove("active"); });
      b.classList.add("active");
      document.getElementById("tab-" + b.dataset.tab).classList.add("active");
    });
  });

  document.getElementById("accent-picker").addEventListener("input", function () {
    state.accent = this.value;
    renderThemes();
    renderSwatches();
  });
  document.getElementById("accent-reset").addEventListener("click", function () {
    state.accent = "";
    renderThemes();
    renderSwatches();
  });
  document.getElementById("set-temp-unit").addEventListener("change", function () {
    state.temp_unit = this.value;
  });
  document.getElementById("set-refresh").addEventListener("change", function () {
    state.refresh = parseInt(this.value, 10) || 2;
  });
  document.getElementById("set-rotate").addEventListener("change", function () {
    state.rotate_seconds = parseInt(this.value, 10) || 15;
  });
  document.querySelectorAll("#seg-rotate button").forEach(function (b) {
    b.addEventListener("click", function () {
      state.fb_rotate = parseInt(b.dataset.v, 10);
      renderSeg();
    });
  });
  document.getElementById("set-fb").addEventListener("change", function () {
    state.fb_enabled = this.checked;
  });
  document.getElementById("set-inches").addEventListener("change", function () {
    state.screen_inches = parseFloat(this.value) || 0;
  });
  document.getElementById("fb-mode-test").addEventListener("click", testSelectedFbMode);
  document.getElementById("fb-mode-confirm").addEventListener("click", confirmTestedFbMode);
  document.getElementById("fb-mode-cancel").addEventListener("click", cancelTestedFbMode);
  setInterval(function () {
    if (fbModeStatus && fbModeStatus.pending) renderFbModeState(null, true);
  }, 500);
  setInterval(function () {
    if (fbModeBusy || !fbModeStatus || !fbModeStatus.pending) return;
    api("GET", "api/fb/mode/status").then(function (r) {
      if (r.ok) renderFbModeState(r.status);
    }).catch(function () {});
  }, 1500);
  document.getElementById("mod-calendar").addEventListener("change", function () {
    state.modules.calendar = this.checked;
  });
  document.getElementById("mod-weather").addEventListener("change", function () {
    state.modules.weather = this.checked;
  });
  document.getElementById("set-wprovider").addEventListener("change", function () {
    state.weather_provider = this.value;
    renderQweatherFields();
  });
  [["set-city", function (v) { state.weather_city = v; }],
   ["set-qhost", function (v) { state.qweather_host = v; }],
   ["set-qkey", function (v) { state.qweather_key = v; }],
   ["set-wloc", function (v) { state.weather_location = v; }]
  ].forEach(function (pair) {
    document.getElementById(pair[0]).addEventListener("change", function () {
      pair[1](this.value.trim());
    });
  });

  document.getElementById("file-ext").addEventListener("change", function () {
    var f = this.files[0];
    this.value = "";
    if (!f) return;
    if (f.size > 64 * 1024 * 1024) {
      toast("安装失败：模组包超过 64MB 上限", false);
      return;
    }
    f.arrayBuffer().then(function (buf) {
      return installExt(new Uint8Array(buf), f.name);
    }).then(function (installed) {
      if (installed === false || installed === null) return;
    }).catch(function (e) { toast("安装失败：" + e.message, false); });
  });

  document.getElementById("btn-key-add").addEventListener("click", function () {
    var name = document.getElementById("key-name").value.trim();
    var pub = document.getElementById("key-public").value.trim();
    if (!pub) { toast("请粘贴公钥", false); return; }
    api("POST", "api/ext/keys", { name: name, public_key: pub })
      .then(function () {
        toast("信任密钥已添加", true);
        document.getElementById("key-name").value = "";
        document.getElementById("key-public").value = "";
        renderKeys();
      }).catch(function (e) { toast("添加失败：" + e.message, false); });
  });

  document.getElementById("file-photo").addEventListener("change", function () {
    var f = this.files[0];
    this.value = "";
    if (!f) return;
    var ext = (f.name.split(".").pop() || "").toLowerCase();
    if (ext !== "jpg" && ext !== "jpeg") {
      toast("上传失败：仅支持 JPG 格式图片", false);
      return;
    }
    if (f.size > 2 * 1024 * 1024) {
      toast("上传失败：图片超过 2MB 上限", false);
      return;
    }
    f.arrayBuffer().then(function (buf) {
      return api("POST", "api/photos/upload?ext=" + encodeURIComponent(ext),
                 new Uint8Array(buf), true);
    }).then(function () {
      toast("相册图片已上传", true);
      renderPhoto();
    }).catch(function (e) { toast("上传失败：" + e.message, false); });
  });
  document.getElementById("btn-photo-del").addEventListener("click", function () {
    api("DELETE", "api/photos/current", {}).then(function () {
      toast("已删除相册图片", true);
      renderPhoto();
    }).catch(function (e) { toast("删除失败：" + e.message, false); });
  });
  document.getElementById("set-album-mode").addEventListener("change", function () {
    state.album_mode = this.value;
  });

  document.getElementById("btn-save").addEventListener("click", save);
  document.getElementById("preview-refresh").addEventListener("click", refreshPreview);
  document.getElementById("preview-auto").addEventListener("change", restartPreviewTimer);
}

function boot() {
  document.getElementById("btn-save").disabled = true;
  api("GET", "api/settings").then(function (data) {
    serverState = deepCopy(data.config);
    state = deepCopy(data.config);
    stateLoaded = true;
    document.getElementById("btn-save").disabled = false;
    renderThemes();
    renderSwatches();
    renderCards();
    document.getElementById("set-refresh").value = String(state.refresh);
    document.getElementById("set-rotate").value = String(state.rotate_seconds);
    document.getElementById("set-temp-unit").value = state.temp_unit;
    document.getElementById("set-fb").checked = !!state.fb_enabled;
    document.getElementById("set-inches").value = String(state.screen_inches);
    renderSeg();
    bindBuiltinMods();
    document.getElementById("set-album-mode").value = state.album_mode || "filler";
    renderPhoto();
    renderKernelBoot();
    renderExtModules();
    renderKeys();
  }).catch(function (e) {
    toast("配置加载失败：" + e.message, false);
  });

  api("GET", "api/fb/info").then(function (data) {
    fbInfo = data.fb;
    renderFbInfo(fbInfo);
    restartPreviewTimer();
    if (data.fb && data.fb.display) renderFbModeState(data.fb.display);
  }).catch(function () { fbInfo = null; });
  loadFbModes();

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden") {
      clearInterval(previewTimer);
      previewTimer = null;
    } else {
      restartPreviewTimer();
      if (previewEnabled()) refreshPreview();
    }
  });

  bindUI();
  if (previewEnabled()) refreshPreview();
}

boot();
