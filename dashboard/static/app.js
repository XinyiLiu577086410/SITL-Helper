/* SITL Helper dashboard frontend */
"use strict";

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const CHANNEL_LABELS = {
  1: "Roll 横滚",
  2: "Pitch 俯仰",
  3: "Throttle 油门",
  4: "Yaw 偏航",
  5: "ARM 解锁",
  8: "六段模式",
};
const KEY_ACTION_LABELS = {
  roll_left: "Roll 左", roll_right: "Roll 右",
  pitch_up: "Pitch 上", pitch_down: "Pitch 下",
  yaw_left: "Yaw 左", yaw_right: "Yaw 右",
  throttle_up: "油门 +", throttle_down: "油门 −",
  arm: "解锁/上锁", nav_wp: "NAV WP",
  mode_1: "模式1", mode_2: "模式2", mode_3: "模式3",
  mode_4: "模式4", mode_5: "模式5", mode_6: "模式6",
};
// keyboard action -> RC channel it drives (for the unified table)
const ACTION_TO_CHANNEL = {
  roll_left: 1, roll_right: 1,
  pitch_up: 2, pitch_down: 2,
  throttle_up: 3, throttle_down: 3,
  yaw_left: 4, yaw_right: 4,
  arm: 5, nav_wp: 6,
  mode_1: 8, mode_2: 8, mode_3: 8,
  mode_4: 8, mode_5: 8, mode_6: 8,
};

/* ---------------- toast ---------------- */
let toastTimer = null;
function toast(text, isErr = false, sticky = false) {
  const el = $("#toast");
  $("#toast-text").textContent = text;
  const copy = $("#toast-copy");
  copy.classList.remove("copied");
  copy.textContent = "⧉ 复制";
  el.classList.toggle("err", isErr);
  el.classList.remove("hidden");
  clearTimeout(toastTimer);
  // errors stay up longer so the copy button is actually reachable
  if (!sticky) toastTimer = setTimeout(() => el.classList.add("hidden"), isErr ? 20000 : 6000);
}

$("#toast-copy").addEventListener("click", async () => {
  const btn = $("#toast-copy");
  try {
    await navigator.clipboard.writeText($("#toast-text").textContent);
    btn.textContent = "✓ 已复制";
    btn.classList.add("copied");
  } catch {
    // clipboard API needs a secure context; fall back to selection
    const range = document.createRange();
    range.selectNodeContents($("#toast-text"));
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    btn.textContent = "已全选";
  }
});

/* ---------------- API ---------------- */
async function api(path, options) {
  const resp = await fetch(path, options);
  if (!resp.ok) throw new Error(`${path} → HTTP ${resp.status}`);
  return resp.json();
}

/* ---------------- diagram state ---------------- */
function setNode(id, state) { // on | off | warn
  const g = document.getElementById(id);
  if (!g) return;
  g.classList.remove("node-on", "node-off", "node-warn");
  g.classList.add(`node-${state}`);
}
function setEdge(id, active, listen = false) {
  const e = document.getElementById(id);
  if (!e) return;
  e.classList.toggle("active", !!active);
  e.classList.toggle("listen", !active && !!listen);
}
function setUart(port, info) {
  const g = document.getElementById(`uart-${port}`);
  if (!g) return;
  const live = info && info.established > 0;
  const listen = info && info.listening;
  g.classList.toggle("uart-live", !!live);
  g.classList.toggle("uart-listen", !!listen && !live);
  g.querySelector(".uart-badge").textContent =
    live ? `EST×${info.established}` : listen ? "LISTEN" : "—";
}

/* ---------------- render status ---------------- */
function renderStatus(s) {
  if (s.error) {
    $("#global-pill").textContent = "status 读取失败";
    $("#global-pill").className = "pill pill-warn";
    return;
  }
  const sitl = s.sitl || {};
  const bridge = s.bridge || {};
  const xplane = s.xplane || {};
  const hitl = s.hitl || {};
  const links = s.links || {};

  // global pill
  const pill = $("#global-pill");
  if (sitl.running && bridge.connected) {
    pill.textContent = "● 全部就绪";
    pill.className = "pill pill-on";
  } else if (sitl.running || bridge.running) {
    pill.textContent = "◐ 部分运行";
    pill.className = "pill pill-warn";
  } else {
    pill.textContent = "○ 已停止";
    pill.className = "pill pill-off";
  }

  // stray processes: block startup, offer one-click cleanup
  const stray = s.stray || {};
  const straySitl = stray.sitl || [];
  const strayBridge = stray.bridge || [];
  const banner = $("#stray-banner");
  if (straySitl.length || strayBridge.length) {
    const parts = straySitl.map((x) => `inav_SITL.exe (pid ${x.pid})`)
      .concat(strayBridge.map((x) => `桥进程 ${x.name || "?"} (pid ${x.pid})`));
    $("#stray-text").textContent =
      `检测到未托管的残留进程：${parts.join("、")} — 占用 5760-5763 端口，启动会被拒绝`;
    banner.classList.remove("hidden");
  } else {
    banner.classList.add("hidden");
  }

  // diagram nodes
  const inputSrc = (s.input || {}).active || null;
  setNode("node-sitl", sitl.running ? "on" : "off");
  setNode("node-bridge", bridge.running ? (bridge.connected ? "on" : "warn") : "off");
  // green only with a live input source; bridge up but no peripheral = yellow
  setNode("node-hid", !bridge.running ? "off" : inputSrc ? "on" : "warn");
  setNode("node-xplane", xplane.running ? "on" : "off");
  setNode("node-hitl", hitl.connected ? "on" : hitl.installed ? "off" : "warn");
  setNode("node-configurator", (links["5760"] || {}).established > 0 ? "on" : "off");
  // The OSD canvas lives inside the HITL plugin; it only exists while the
  // plugin is running (i.e. connected to 5761), not merely when SITL is up.
  setNode("node-osd", hitl.connected ? "on" : "off");

  // diagram edges
  setEdge("edge-hid", bridge.running);
  setEdge("edge-5762", (links["5762"] || {}).established > 0, bridge.running);
  setEdge("edge-5760", (links["5760"] || {}).established > 0, sitl.running);
  setEdge("edge-5761", (links["5761"] || {}).established > 0 || hitl.connected, sitl.running);
  setEdge("edge-xplane", xplane.running && hitl.connected, xplane.running);
  setEdge("edge-5763", (links["5763"] || {}).established > 0, sitl.running);

  // uart rows
  for (const port of ["5760", "5761", "5762", "5763"]) {
    setUart(port, links[port]);
  }

  // diagram texts
  $("#sitl-state").textContent = sitl.running ? `运行中 · pid ${sitl.pid}` : "已停止";
  $("#sitl-sub").textContent = sitl.binary
    ? sitl.binary.split(/[\\/]/).pop()
    : "飞控逻辑 · 接收机→混控→PID";
  $("#bridge-state").textContent = bridge.running
    ? `pid ${bridge.pid} · ${bridge.connected ? "已连接" : bridge.connected === false ? "等待连接…" : "状态未知"}`
    : "已停止";
  $("#bridge-target").textContent = bridge.target || "127.0.0.1:5762";
  $("#conf-state").textContent =
    (links["5760"] || {}).established > 0 ? "已连接 5760" : "未连接";
  $("#hitl-sub").textContent = hitl.version ? `v${hitl.version} · win.xpl` : "win.xpl · 传感器+控制+OSD";
  $("#hitl-state").textContent = hitl.connected ? "已连接 5761" : "未连接 5761";
  $("#xplane-state").textContent = xplane.running
    ? `运行中 ${xplane.version || ""} · pid ${xplane.pid}`
    : xplane.version ? `已安装 ${xplane.version} · 未运行` : "未检测到";

  // stat cards
  card("#card-sitl", "#stat-sitl", sitl.running ? "on" : "off", sitl.running
    ? `<b>运行中</b> · pid <span class="mono">${sitl.pid}</span><br>` +
      `端口 <span class="mono">${Object.entries(sitl.ports || {}).filter(([, v]) => v).map(([k]) => k).join(", ") || "—"}</span>`
    : sitl.binary ? "未运行" : "未运行<br>未找到 SITL 二进制",
    [sitl.binary]);

  const bridgeState = bridge.running ? (bridge.connected ? "on" : "warn") : "off";
  card("#card-bridge", "#stat-bridge", bridgeState, bridge.running
    ? `<b>运行中</b> · pid <span class="mono">${bridge.pid}</span><br>` +
      `目标 <span class="mono">${bridge.target}</span><br>` +
      (bridge.connected ? "<b>已连接 5762</b>" : "等待连接 / 重连中…")
    : `未运行<br>目标 <span class="mono">${bridge.target || "127.0.0.1:5762"}</span>`);

  card("#card-xplane", "#stat-xplane", xplane.running ? "on" : "off", xplane.version
    ? (xplane.running
        ? `<b>运行中</b> ${xplane.version} · pid <span class="mono">${xplane.pid}</span>`
        : `已安装 ${xplane.version} · 未运行`)
    : "未检测到 X-Plane",
    [xplane.path]);

  card("#card-hitl", "#stat-hitl", hitl.connected ? "on" : "off", hitl.installed
    ? `已安装 <b>v${hitl.version || "?"}</b><br>` +
      (hitl.connected ? "<b>已连接 5761</b>" : "未连接 5761")
    : "未找到插件（win.xpl）",
    [hitl.path]);

  const e = s.eeprom || {};
  card("#card-eeprom", "#stat-eeprom", e.exists ? "on" : "bad", e.exists
    ? `<span class="mono">${(e.size / 1024).toFixed(0)} KB</span> · ${e.mtime || ""}`
    : "plane.bin 不存在<br>SITL 首次启动会生成默认配置",
    [e.path]);

  // input source: diagram node + switcher chips
  const input = s.input || {};
  const srcNames = { joystick: "手柄", keyboard: "键盘", auto: "自动" };
  setHidSource(input.active
    ? `当前输入：${srcNames[input.active] || input.active}${input.device ? ` · ${input.device}` : ""}`
    : "当前输入：—");
  $$("[data-input]").forEach((chip) => {
    const v = chip.dataset.input;
    chip.classList.toggle("active", v === (input.configured || "auto"));
    chip.classList.toggle("live", v === input.active);
  });
  updateInputLamps(bridge.running, input.active, true, input.configured);
}

/* per-device presence lamps: green = live source with signal,
   yellow = live but not sending, red = wanted but device missing,
   gray = not wanted / bridge down. */
function updateInputLamps(bridgeLive, source, sending, mode) {
  const joy = $("#lamp-joystick"), kbd = $("#lamp-keyboard");
  if (!joy || !kbd) return;
  mode = { joystick: "hid" }[mode] || mode || "auto";
  const set = (el, st) => { el.className = "dev-lamp" + (st ? ` ${st}` : ""); };
  if (!bridgeLive) { set(joy); set(kbd); return; }
  const joyActive = source === "joystick";
  const kbdActive = source === "keyboard";
  const joyWanted = mode === "hid" || mode === "auto";
  const kbdWanted = mode === "keyboard" || (mode === "auto" && !joyActive);
  set(joy, joyActive ? (sending ? "on" : "warn") : joyWanted ? "bad" : "");
  set(kbd, kbdActive ? (sending ? "on" : "warn") : kbdWanted ? "bad" : "");
}

/* diagram hid-source line: clamp long device names, click to expand */
let hidSourceExpanded = false;
const HID_SOURCE_LIMIT = 22;

function setHidSource(full) {
  const el = $("#hid-source");
  if (!el) return;
  el.dataset.full = full;
  if (!hidSourceExpanded && full.length > HID_SOURCE_LIMIT) {
    el.textContent = full.slice(0, HID_SOURCE_LIMIT) + "…";
    el.classList.add("clamped");
  } else {
    el.textContent = full;
    el.classList.remove("clamped");
  }
}

$("#hid-source").addEventListener("click", () => {
  const el = $("#hid-source");
  if (!el || (el.dataset.full || "").length <= HID_SOURCE_LIMIT) return;
  hidSourceExpanded = !hidSourceExpanded;
  setHidSource(el.dataset.full);
});

function card(cardSel, bodySel, state, html, paths = []) {
  const dot = $(cardSel)?.querySelector(".dot");
  if (dot) dot.className = `dot dot-${state}`;
  const body = $(bodySel);
  if (!body) return;
  body.innerHTML = html;
  for (const p of paths) {
    if (p) body.appendChild(pathRow(p));
  }
}

/* ---------- expandable, copyable paths ---------- */
const expandedPaths = new Set();

function pathRow(full) {
  const row = document.createElement("div");
  row.className = "path-row" + (expandedPaths.has(full) ? " expanded" : "");
  const span = document.createElement("span");
  span.className = "path";
  span.textContent = expandedPaths.has(full) ? full : shortPath(full);
  span.title = "点击展开/收起完整路径";
  span.addEventListener("click", () => {
    if (expandedPaths.has(full)) expandedPaths.delete(full);
    else expandedPaths.add(full);
    row.classList.toggle("expanded", expandedPaths.has(full));
    span.textContent = expandedPaths.has(full) ? full : shortPath(full);
  });
  const btn = document.createElement("button");
  btn.className = "copy-btn";
  btn.title = "复制完整路径";
  btn.textContent = "⧉";
  btn.addEventListener("click", async (ev) => {
    ev.stopPropagation();
    if (await copyText(full)) {
      btn.textContent = "✓";
      setTimeout(() => { btn.textContent = "⧉"; }, 1200);
    }
  });
  row.append(span, btn);
  return row;
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch { /* ignore */ }
    ta.remove();
    return ok;
  }
}

function shortPath(p) {
  if (!p) return "";
  const parts = String(p).split(/[\\/]/);
  return parts.length > 3 ? "…/" + parts.slice(-3).join("/") : p;
}

/* ---------------- polling ---------------- */
async function refreshStatus() {
  try {
    renderStatus(await api("/api/status"));
  } catch (err) {
    console.warn(err);
  }
}

/* ---------------- actions ---------------- */
async function runAction(action, component, btn) {
  const label = { start: "启动", stop: "停止", restart: "重启" }[action] || action;
  const target = { all: "全部", sitl: "SITL", bridge: "手柄桥" }[component] || component;
  btn.disabled = true;
  toast(`${label} ${target} 中…`, false, true);
  try {
    const result = await api("/api/action", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, component }),
    });
    const ok = result.rc === 0;
    toast(`${label} ${target} ${ok ? "完成" : `失败 (rc=${result.rc})`}\n${result.output || ""}`, !ok);
  } catch (err) {
    toast(`${label} ${target} 出错：${err.message}`, true);
  } finally {
    btn.disabled = false;
    setTimeout(refreshStatus, 1200);
  }
}

/* ---------------- config / channels ---------------- */
async function loadConfig() {
  try {
    const cfg = await api("/api/config");
    const cfgPath = $("#config-path");
    cfgPath.innerHTML = "";
    if (cfg.path_abs) cfgPath.appendChild(pathRow(cfg.path_abs));
    else cfgPath.textContent = cfg.path || "";
    const tbody = $("#channel-table tbody");
    tbody.innerHTML = "";
    const kb = cfg.keyboard || {};
    const kbByChannel = keysByChannel(kb.keys || {});
    if (!cfg.exists) {
      tbody.innerHTML = `<tr><td colspan="5" class="hint">config/hid2msp_inav.json 不存在，先运行 sitlctl setup</td></tr>`;
    } else {
      for (const row of cfg.channels || []) {
        const tr = document.createElement("tr");
        const label = row.label || CHANNEL_LABELS[row.channel] || "";
        const extra = (row.sources || []).find((x) => x.kind === "extra");
        const src = (row.sources || []).filter((x) => x.kind !== "extra")
          .map((x) => x.detail).join("；");
        tr.innerHTML =
          `<td class="mono">CH${row.channel}</td><td></td><td class="mono"></td><td></td>` +
          `<td class="pwm-cell"><div class="pwm" data-ch="${row.channel}">` +
          `<div class="pwm-bar"><i></i></div><span class="pwm-val mono">—</span></div></td>`;
        tr.children[1].textContent = label;
        if (extra) {
          // Named extra key binding: joystick column stays empty, the key
          // combo goes to the keyboard column.
          tr.children[2].textContent = src || "—";
          tr.children[3].textContent = extra.detail;
        } else {
          tr.children[2].textContent = src;
          tr.children[3].innerHTML = kbByChannel[row.channel] || "—";
        }
        tbody.appendChild(tr);
      }
    }

    // mode table: detent PWMs + keyboard keys; names live on the INAV side
    const modes = deriveModes(cfg);
    const mtbody = $("#mode-table tbody");
    mtbody.innerHTML = "";
    modes.forEach((m, i) => {
      const tr = document.createElement("tr");
      tr.dataset.modeIdx = String(i + 1);
      const key = (kb.keys || {})[`mode_${i + 1}`];
      tr.innerHTML = `<td>模式 ${i + 1}</td><td class="mono">${m.pwm}</td><td></td>`;
      tr.children[2].innerHTML = key ? `<kbd class="key"></kbd>` : "—";
      if (key) tr.children[2].firstChild.textContent = key;
      mtbody.appendChild(tr);
    });

    // keyboard meta line under the unified table
    const meta = $("#kbd-meta");
    if (!cfg.exists) {
      meta.textContent = "";
    } else if (kb.enabled) {
      meta.innerHTML =
        `键盘：输入源 <kbd class="key"></kbd>` +
        (kb.foreground_only ? ` · 仅 <kbd class="key"></kbd> 前台生效` : " · 全局生效") +
        ` · 轴/油门速率 ${kb.axis_rate ?? "—"}/${kb.throttle_rate ?? "—"} PWM/s`;
      const kbdEls = meta.querySelectorAll("kbd");
      kbdEls[0].textContent = kb.source || "auto";
      if (kb.foreground_only && kbdEls[1]) kbdEls[1].textContent = kb.window_process || "X-Plane.exe";
    } else {
      meta.textContent = "键盘控制未启用";
    }
  } catch (err) {
    console.warn(err);
  }
}

// Group keyboard bindings by the RC channel they drive, as HTML snippets.
function keysByChannel(keys) {
  const grouped = {};
  for (const [action, key] of Object.entries(keys)) {
    const ch = ACTION_TO_CHANNEL[action];
    if (!ch) continue;
    grouped[ch] = grouped[ch] || [];
    if (action.startsWith("mode_")) {
      // mode keys render as a capsule; the numeric key is kept in the tooltip
      const idx = Number(action.slice(5));
      grouped[ch].push(
        `<kbd class="key mode-cap" data-mode-idx="${idx}">${KEY_ACTION_LABELS[action] || action}</kbd>`
      );
    } else if (action === "arm" || action === "nav_wp") {
      // toggle switches render as red/green state capsules
      grouped[ch].push(
        `<kbd class="key sw-cap" data-sw-action="${action}" data-sw-channel="${ch}">${KEY_ACTION_LABELS[action] || action}</kbd>`
      );
    } else {
      grouped[ch].push(
        `<span class="kbd-item">${KEY_ACTION_LABELS[action] || action} <kbd class="key"></kbd></span>`
      );
    }
  }
  // fill key names safely (no HTML injection from config)
  const result = {};
  for (const [ch, items] of Object.entries(grouped)) {
    const div = document.createElement("div");
    div.innerHTML = items.join(" ");
    const kbdEls = div.querySelectorAll("kbd:not(.mode-cap):not(.sw-cap)");
    // assign in the same order as entries were pushed
    const actionKeys = Object.entries(keys)
      .filter(([a]) => ACTION_TO_CHANNEL[a] === Number(ch) && !a.startsWith("mode_"))
      .map(([, k]) => k);
    kbdEls.forEach((el, i) => { el.textContent = actionKeys[i] ?? ""; });
    div.querySelectorAll(".mode-cap").forEach((el) => {
      const key = (keys || {})[`mode_${el.dataset.modeIdx}`];
      if (key) el.title = `按键：${key}`;
    });
    div.querySelectorAll(".sw-cap").forEach((el) => {
      const key = (keys || {})[el.dataset.swAction];
      if (key) el.title = `按键：${key}`;
    });
    result[ch] = div.innerHTML;
  }
  return result;
}

function deriveModes(cfg) {
  // CH8 PWMs come from the configured knob/combine values; mode meaning is
  // defined on the INAV side, so the table shows no preset names.
  const pwms = (cfg.ch8 && cfg.ch8.values) || [1000, 1200, 1400, 1600, 1800, 2000];
  return pwms.map((pwm) => ({ pwm }));
}

/* ---------------- logs ---------------- */
let logSource = "bridge";
async function refreshLogs() {
  try {
    const data = await api(`/api/logs?src=${logSource}&n=300`);
    const view = $("#log-view");
    const stick = view.scrollTop + view.clientHeight >= view.scrollHeight - 30;
    view.textContent = data.lines.length ? data.lines.join("\n") : `（${logSource}.log 暂无内容）`;
    if (stick) view.scrollTop = view.scrollHeight;
  } catch (err) {
    console.warn(err);
  }
}

/* ---------------- doctor ---------------- */
async function runDoctor() {
  const list = $("#doctor-list");
  list.innerHTML = '<li class="hint">自检运行中（约需几秒钟）…</li>';
  try {
    const data = await api("/api/doctor");
    list.innerHTML = "";
    for (const chk of data.checks || []) {
      const li = document.createElement("li");
      li.innerHTML = `<span class="tag tag-${chk.level}">${chk.level.toUpperCase()}</span><span></span>`;
      li.children[1].textContent = chk.text;
      list.appendChild(li);
    }
    for (const note of data.notes || []) {
      const li = document.createElement("li");
      li.className = "note";
      li.textContent = `└ ${note}`;
      list.appendChild(li);
    }
    if (!data.checks?.length) list.innerHTML = '<li class="hint">无输出</li>';
  } catch (err) {
    list.innerHTML = `<li class="note">自检失败：${err.message}</li>`;
  }
}

/* ---------------- backups ---------------- */
async function refreshBackups() {
  try {
    const data = await api("/api/backups");
    const tbody = $("#backup-table tbody");
    tbody.innerHTML = "";
    if (!data.backups?.length) {
      tbody.innerHTML = `<tr><td colspan="3" class="hint">暂无备份</td></tr>`;
      return;
    }
    for (const b of data.backups) {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td class="mono">${b.mtime}</td><td class="mono">${(b.size / 1024).toFixed(0)} KB</td><td class="mono"></td>`;
      tr.children[2].textContent = b.name;
      tbody.appendChild(tr);
    }
  } catch (err) {
    console.warn(err);
  }
}

/* ---------------- wiring ---------------- */
$$("[data-action]").forEach((btn) => {
  btn.addEventListener("click", () => runAction(btn.dataset.action, btn.dataset.component, btn));
});

$("#stray-kill").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  if (!confirm("结束所有未托管的 inav_SITL.exe / 桥残留进程？\n（不影响 sitlctl 正在管理的组件）")) return;
  btn.disabled = true;
  try {
    const result = await api("/api/strays", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ op: "kill" }),
    });
    toast(`清理残留进程 ${result.rc === 0 ? "完成" : `失败 (rc=${result.rc})`}\n${result.output || ""}`, result.rc !== 0);
  } catch (err) {
    toast(`清理残留进程出错：${err.message}`, true);
  } finally {
    btn.disabled = false;
    setTimeout(refreshStatus, 1200);
  }
});

$$(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    $$(".tab").forEach((t) => t.classList.toggle("active", t === tab));
    for (const pane of ["logs", "settings", "doctor", "backups", "profiles"]) {
      $(`#pane-${pane}`).classList.toggle("hidden", pane !== tab.dataset.tab);
    }
    if (tab.dataset.tab === "logs") refreshLogs();
    if (tab.dataset.tab === "backups") refreshBackups();
    if (tab.dataset.tab === "settings") refreshSettings();
    if (tab.dataset.tab === "profiles") refreshProfiles();
  });
});

/* ---------------- settings ---------------- */
function settingsOut(text) {
  $("#settings-out").textContent = text || "（无输出）";
}

async function postOp(path, body, busyLabel) {
  settingsOut(`${busyLabel}…`);
  try {
    const result = await api(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    settingsOut(`${result.rc === 0 ? "✔ 完成" : `✘ 失败 (rc=${result.rc})`}\n\n${result.output || result.error || ""}`);
    setTimeout(refreshStatus, 1200);
    return result;
  } catch (err) {
    settingsOut(`✘ 请求失败：${err.message}`);
    return null;
  }
}

async function refreshSettings() {
  // invert channel choices from the live HID mapping
  try {
    const cfg = await api("/api/config");
    const sel = $("#invert-channel");
    sel.innerHTML = "";
    for (const row of cfg.channels || []) {
      const opt = document.createElement("option");
      opt.value = row.channel;
      opt.textContent = `CH${row.channel} · ${CHANNEL_LABELS[row.channel] || row.label || ""}`;
      sel.appendChild(opt);
    }
    if (!sel.children.length) {
      sel.innerHTML = "<option value=''>（无通道配置）</option>";
    }
  } catch (err) {
    console.warn(err);
  }
  // restore choices from backups
  try {
    const data = await api("/api/backups");
    const sel = $("#restore-select");
    sel.innerHTML = "";
    for (const b of data.backups || []) {
      const opt = document.createElement("option");
      opt.value = b.name;
      opt.textContent = `${b.mtime} · ${b.name}`;
      sel.appendChild(opt);
    }
    if (!sel.children.length) {
      sel.innerHTML = "<option value=''>（暂无备份）</option>";
    }
  } catch (err) {
    console.warn(err);
  }
}

$("#invert-run").addEventListener("click", async () => {
  const ch = $("#invert-channel").value;
  if (!ch) return;
  if (!confirm(`确定翻转 CH${ch} 的 reverse 并重启 bridge？`)) return;
  await postOp("/api/invert", { channel: Number(ch) }, `翻转 CH${ch} 并重启 bridge`);
  loadConfig();
});

$("#config-check").addEventListener("click", () =>
  postOp("/api/config", { op: "check" }, "校验配置"));

let serverStopped = false;
$("#server-shutdown").addEventListener("click", async () => {
  if (!confirm("停止控制台后台服务？\n\n本页面会随之断开；SITL 与手柄桥不受影响，下次打开控制台会自动识别并继续托管它们。\n\n重新打开：双击桌面「SITL Helper 看板」快捷方式。")) return;
  try {
    await api("/api/server", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ op: "shutdown" }),
    });
  } catch (err) {
    // the server may die before the response arrives; that is fine
  }
  serverStopped = true;
  settingsOut("✔ 控制台服务已停止，可以直接关闭本页。\nSITL 与手柄桥仍在运行，下次打开控制台会自动识别并继续托管它们。\n重新打开：双击桌面「SITL Helper 看板」快捷方式。");
});

$("#config-load").addEventListener("click", async () => {
  if (!confirm("加载 CLI 配置会写入 eeprom 并重启 SITL，端口会短暂断开。继续？")) return;
  await postOp("/api/config", { op: "load" }, "加载 CLI 配置到 eeprom");
});

$("#backup-run").addEventListener("click", async () => {
  const label = $("#backup-label").value.trim();
  const result = await postOp("/api/backup", { label }, "备份 eeprom");
  if (result && result.rc === 0) refreshSettings();
});

$("#restore-run").addEventListener("click", async () => {
  const name = $("#restore-select").value;
  if (!name) return;
  if (!confirm(`恢复备份 ${name}？\n\n这会停止 SITL/bridge、覆盖 plane.bin 并重新启动。`)) return;
  if (!confirm("再次确认：当前 eeprom 会被覆盖（恢复前会自动再备份一份）。继续？")) return;
  await postOp("/api/restore", { name, confirm: true }, `恢复备份 ${name}`);
});

$$(".chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    $$(".chip").forEach((c) => c.classList.toggle("active", c === chip));
    logSource = chip.dataset.src;
    refreshLogs();
  });
});

$("#log-refresh").addEventListener("click", refreshLogs);

/* ---------------- input source switcher (hot, no bridge restart) -------- */
$$("[data-input]").forEach((chip) => {
  chip.addEventListener("click", async () => {
    const source = chip.dataset.input;
    const names = { auto: "自动", joystick: "手柄", keyboard: "键盘" };
    chip.disabled = true;
    try {
      const result = await api("/api/input", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source }),
      });
      const ok = result.rc === 0;
      toast(`输入源 →「${names[source]}」${ok ? "" : ` 失败 (rc=${result.rc})`}\n${result.output || ""}`, !ok);
      if (ok) {
        $$("[data-input]").forEach((c) => c.classList.toggle("active", c === chip));
      }
    } catch (err) {
      toast(`切换输入源出错：${err.message}`, true);
    } finally {
      chip.disabled = false;
      setTimeout(refreshStatus, 800);
    }
  });
});
$("#doctor-run").addEventListener("click", runDoctor);
$("#backups-refresh").addEventListener("click", refreshBackups);

/* SM001 2-pos lane swap (runtime, no bridge restart) */
$("#swap-2pos").addEventListener("click", async () => {
  const btn = $("#swap-2pos");
  btn.disabled = true;
  try {
    const result = await api("/api/input", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source: "swap_2pos" }),
    });
    toast(result.output || "", result.rc !== 0);
  } catch (err) {
    toast(`对调请求出错：${err.message}`, true);
  } finally {
    btn.disabled = false;
  }
});

// Only SM001's PhoenixRC-native backend has the interleaved lanes to swap.
function updateSwapButton(device) {
  $("#swap-2pos").classList.toggle("hidden", !(device || "").includes("SM001"));
}

/* ==================== profiles (config schemes) ==================== */
const PROFILE_UI = {
  full: {
    dir: "#profiles-dir", table: "#profiles-table tbody",
    name: "#profile-name", save: "#profile-save-as", refresh: "#profiles-refresh",
  },
};

async function refreshProfiles(kind = "full") {
  const ui = PROFILE_UI[kind];
  try {
    const data = await api("/api/profiles");
    $(ui.dir).textContent = data.dir ? `目录：${data.dir}` : "";
    const tbody = $(ui.table);
    tbody.innerHTML = "";
    if (!data.profiles || !data.profiles.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="hint">还没有方案，用上面的输入框把当前配置另存一份</td></tr>`;
      return;
    }
    for (const p of data.profiles) {
      const tr = document.createElement("tr");
      tr.innerHTML =
        `<td></td><td class="mono"></td><td class="mono"></td><td></td>` +
        `<td class="profile-ops">` +
        `<button class="btn btn-sm" data-op="apply">设为当前</button>` +
        `<button class="btn btn-sm" data-op="rename">重命名</button>` +
        `<button class="btn btn-sm btn-danger" data-op="delete">删除</button></td>`;
      tr.children[0].textContent = p.name;
      tr.children[1].textContent = p.mtime;
      tr.children[2].textContent = `${(p.size / 1024).toFixed(1)} KB`;
      tr.children[3].innerHTML = p.current
        ? `<span class="badge-current">当前生效</span>`
        : p.valid
          ? `<span class="badge-ok">完好</span>`
          : `<span class="badge-bad" title="">JSON 错误</span>`;
      if (!p.valid) tr.children[3].firstChild.title = p.error || "";
      tr.querySelectorAll("button").forEach((btn) => {
        btn.addEventListener("click", () => onProfileOp(btn.dataset.op, p.name, kind));
      });
      tbody.appendChild(tr);
    }
  } catch (err) {
    console.warn(err);
  }
}

async function onProfileOp(op, name, kind = "full") {
  let payload = { op, name, kind };
  if (op === "apply") {
    if (!confirm(`把方案「${name}」设为当前配置？\n\n当前配置会先自动备份，bridge 运行中将重启生效（RC 短暂中断）。`)) return;
  } else if (op === "rename") {
    const newName = prompt(`重命名方案「${name}」为：`, name);
    if (!newName || newName.trim() === name) return;
    payload.new_name = newName.trim();
  } else if (op === "delete") {
    if (!confirm(`删除方案「${name}」？此操作不可撤销。`)) return;
  }
  const result = await postJson("/api/profiles", payload);
  if (result) toast(result.output || "", result.rc !== 0);
  refreshProfiles(kind);
}

async function postJson(path, payload) {
  try {
    return await api(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  } catch (err) {
    toast(`请求失败：${err.message}`, true);
    return null;
  }
}

Object.entries(PROFILE_UI).forEach(([kind, ui]) => {
  $(ui.save).addEventListener("click", async () => {
    const input = $(ui.name);
    const name = input.value.trim();
    if (!name) { toast("先输入方案名", true); return; }
    let result = await postJson("/api/profiles", { op: "save_as", name, kind });
    if (result && result.rc === 3) {
      if (!confirm(`方案「${name}」已存在，覆盖？`)) return;
      result = await postJson("/api/profiles", { op: "save_as", name, kind, overwrite: true });
    }
    if (result) toast(result.output || "", result.rc !== 0);
    if (result && result.rc === 0) input.value = "";
    refreshProfiles(kind);
  });
  $(ui.refresh).addEventListener("click", () => refreshProfiles(kind));
});

/* ==================== mapping editor ==================== */
let editorDraft = null;
const AXIS_KINDS = ["bipolar", "unipolar", "tri", "binary", "multi"];
const KB_ACTIONS = Object.keys(KEY_ACTION_LABELS);

function num(v, fallback = 0) {
  const n = Number(v);
  return Number.isFinite(n) ? n : fallback;
}

function td(el) {
  const cell = document.createElement("td");
  cell.appendChild(el);
  return cell;
}

function numInput(value, min, max, step = 1) {
  const i = document.createElement("input");
  i.type = "number";
  if (min !== undefined) i.min = min;
  if (max !== undefined) i.max = max;
  i.step = step;
  i.value = value;
  return i;
}

function checkInput(value) {
  const i = document.createElement("input");
  i.type = "checkbox";
  i.checked = !!value;
  return i;
}

function delButton(onDel) {
  const b = document.createElement("button");
  b.className = "btn btn-sm btn-danger row-del";
  b.textContent = "删";
  b.addEventListener("click", onDel);
  return b;
}

function renderAxes() {
  const tbody = $("#ed-axes tbody");
  tbody.innerHTML = "";
  editorDraft.axes.forEach((item, idx) => {
    const tr = document.createElement("tr");
    const kind = document.createElement("select");
    AXIS_KINDS.forEach((k) => {
      const o = document.createElement("option");
      o.value = o.textContent = k;
      kind.appendChild(o);
    });
    kind.value = item.kind || "bipolar";
    kind.addEventListener("change", () => { item.kind = kind.value; });

    const fields = [
      ["channel", numInput(item.channel ?? 1, 1, 16)],
      ["axis", numInput(item.axis ?? 0, 0, 63)],
      ["trim", numInput(item.trim ?? 1500, 800, 2200)],
      ["deadband", numInput(item.deadband ?? 0.06, 0, 0.5, 0.01)],
      ["expo", numInput(item.expo ?? 0, 0, 1, 0.05)],
      ["levels", numInput(item.levels ?? 6, 2, 12)],
    ];
    tr.appendChild(td(fields[0][1]));
    tr.appendChild(td(fields[1][1]));
    tr.appendChild(td(kind));
    const rev = checkInput(item.reverse);
    rev.addEventListener("change", () => { item.reverse = rev.checked; });
    tr.appendChild(td(rev));
    tr.appendChild(td(fields[2][1]));
    tr.appendChild(td(fields[3][1]));
    tr.appendChild(td(fields[4][1]));
    tr.appendChild(td(fields[5][1]));
    fields.forEach(([key, input]) => {
      input.addEventListener("input", () => { item[key] = num(input.value, item[key]); });
    });
    const values = document.createElement("input");
    values.type = "text";
    values.placeholder = "1000,1200,…";
    values.value = (item.values || []).join(",");
    values.addEventListener("input", () => {
      item.values = values.value.split(",").map((s) => num(s.trim(), NaN))
        .filter((n) => Number.isFinite(n));
    });
    tr.appendChild(td(values));
    tr.appendChild(td(delButton(() => { editorDraft.axes.splice(idx, 1); renderAxes(); })));
    tbody.appendChild(tr);
  });
}

function renderButtons() {
  const tbody = $("#ed-buttons tbody");
  tbody.innerHTML = "";
  editorDraft.buttons.forEach((item, idx) => {
    const tr = document.createElement("tr");
    const fields = [
      ["channel", numInput(item.channel ?? 5, 1, 16)],
      ["button", numInput(item.button ?? 0, 0, 63)],
      ["low", numInput(item.low ?? 1000, 800, 2200)],
      ["high", numInput(item.high ?? 2000, 800, 2200)],
    ];
    fields.forEach(([, input]) => tr.appendChild(td(input)));
    fields.forEach(([key, input]) => {
      input.addEventListener("input", () => { item[key] = num(input.value, item[key]); });
    });
    const toggle = checkInput(item.toggle);
    toggle.addEventListener("change", () => { item.toggle = toggle.checked; });
    tr.appendChild(td(toggle));
    tr.appendChild(td(delButton(() => { editorDraft.buttons.splice(idx, 1); renderButtons(); })));
    tbody.appendChild(tr);
  });
}

function renderButtons3() {
  const tbody = $("#ed-buttons3 tbody");
  tbody.innerHTML = "";
  editorDraft.buttons3.forEach((item, idx) => {
    const tr = document.createElement("tr");
    const fields = [
      ["channel", numInput(item.channel ?? 5, 1, 16)],
      ["up", numInput(item.up ?? -1, -1, 63)],
      ["down", numInput(item.down ?? -1, -1, 63)],
      ["low", numInput(item.low ?? 1000, 800, 2200)],
      ["mid", numInput(item.mid ?? 1500, 800, 2200)],
      ["high", numInput(item.high ?? 2000, 800, 2200)],
    ];
    fields.forEach(([, input]) => tr.appendChild(td(input)));
    fields.forEach(([key, input]) => {
      input.addEventListener("input", () => { item[key] = num(input.value, item[key]); });
    });
    tr.appendChild(td(delButton(() => { editorDraft.buttons3.splice(idx, 1); renderButtons3(); })));
    tbody.appendChild(tr);
  });
}

function renderCombine() {
  const tbody = $("#ed-combine tbody");
  tbody.innerHTML = "";
  editorDraft.combine.forEach((item, idx) => {
    const tr = document.createElement("tr");
    const fields = [
      ["channel", numInput(item.channel ?? 8, 1, 16)],
      ["a_levels", numInput(item.a_levels ?? 3, 2, 6)],
      ["b_levels", numInput(item.b_levels ?? 2, 2, 6)],
    ];
    tr.appendChild(td(fields[0][1]));
    // Direct-source combine (a_axis/b_button) shows its raw source as static
    // text; the intermediate-channel form stays editable.
    const aCell = document.createElement("td");
    aCell.className = "mono";
    if (item.a_axis != null) {
      aCell.textContent = `axis ${item.a_axis}${item.a_reverse ? " · rev" : ""}`;
    } else {
      const aInput = numInput(item.a ?? 5, 1, 16);
      aInput.addEventListener("input", () => { item.a = num(aInput.value, item.a); });
      aCell.appendChild(aInput);
    }
    tr.appendChild(aCell);
    const bCell = document.createElement("td");
    bCell.className = "mono";
    if (item.b_button != null) {
      bCell.textContent = `button ${item.b_button}${item.b_inverted ? " · inv" : ""}`;
    } else {
      const bInput = numInput(item.b ?? 6, 1, 16);
      bInput.addEventListener("input", () => { item.b = num(bInput.value, item.b); });
      bCell.appendChild(bInput);
    }
    tr.appendChild(bCell);
    tr.appendChild(td(fields[1][1]));
    tr.appendChild(td(fields[2][1]));
    fields.forEach(([key, input]) => {
      input.addEventListener("input", () => { item[key] = num(input.value, item[key]); });
    });
    const values = document.createElement("input");
    values.type = "text";
    values.placeholder = "1000,1200,1400,1600,1800,2000";
    values.value = (item.values || []).join(",");
    values.addEventListener("input", () => {
      item.values = values.value.split(",").map((s) => num(s.trim(), NaN))
        .filter((n) => Number.isFinite(n));
    });
    tr.appendChild(td(values));
    tr.appendChild(td(delButton(() => { editorDraft.combine.splice(idx, 1); renderCombine(); })));
    tbody.appendChild(tr);
  });
}

// constants and keyboard keys are rebuilt from the DOM at save time,
// because their JSON form is an object keyed by channel / action.
function renderConstants() {
  const tbody = $("#ed-constants tbody");
  tbody.innerHTML = "";
  Object.entries(editorDraft.constants || {}).forEach(([ch, pwm]) => {
    addConstantRow(Number(ch), Number(pwm));
  });
}

function addConstantRow(ch = 9, pwm = 2000) {
  const tbody = $("#ed-constants tbody");
  const tr = document.createElement("tr");
  tr.appendChild(td(numInput(ch, 1, 16)));
  tr.appendChild(td(numInput(pwm, 800, 2200)));
  tr.appendChild(td(delButton(() => tr.remove())));
  tbody.appendChild(tr);
}

function renderKeys() {
  const tbody = $("#ed-keys tbody");
  tbody.innerHTML = "";
  Object.entries((editorDraft.keyboard || {}).keys || {}).forEach(([action, key]) => {
    addKeyRow(action, key);
  });
}

function addKeyRow(action = "roll_left", key = "") {
  const tbody = $("#ed-keys tbody");
  const tr = document.createElement("tr");

  const actionInput = document.createElement("input");
  actionInput.type = "text";
  actionInput.setAttribute("list", "kb-actions");
  actionInput.value = action;
  let datalist = $("#kb-actions");
  if (!datalist) {
    datalist = document.createElement("datalist");
    datalist.id = "kb-actions";
    KB_ACTIONS.forEach((a) => {
      const o = document.createElement("option");
      o.value = a;
      o.textContent = KEY_ACTION_LABELS[a] || a;
      datalist.appendChild(o);
    });
    document.body.appendChild(datalist);
  }

  const keyInput = document.createElement("input");
  keyInput.type = "text";
  keyInput.value = key;
  keyInput.placeholder = "如 left / ctrl+a / shift";

  tr.appendChild(td(actionInput));
  tr.appendChild(td(makeKeyCell(keyInput)));
  tr.appendChild(td(delButton(() => tr.remove())));
  tbody.appendChild(tr);
}

// Text input + 「录」capture button for a key combo (shared by keys/extras).
function makeKeyCell(keyInput) {
  const cap = document.createElement("button");
  cap.className = "btn btn-sm key-capture";
  cap.textContent = "录";
  cap.title = "点击后按下要绑定的键（可带 Ctrl/Shift/Alt）";
  cap.addEventListener("click", () => {
    cap.classList.add("capturing");
    cap.textContent = "按键…";
    const onKey = (e) => {
      e.preventDefault();
      e.stopPropagation();
      window.removeEventListener("keydown", onKey, true);
      cap.classList.remove("capturing");
      cap.textContent = "录";
      if (e.key === "Escape") return;
      keyInput.value = eventToCombo(e);
      keyInput.dispatchEvent(new Event("input"));
    };
    window.addEventListener("keydown", onKey, true);
  });

  const keyCell = document.createElement("div");
  keyCell.style.display = "flex";
  keyCell.style.gap = "6px";
  keyCell.appendChild(keyInput);
  keyCell.appendChild(cap);
  return keyCell;
}

function renderExtras() {
  const tbody = $("#ed-extras tbody");
  tbody.innerHTML = "";
  editorDraft.extras.forEach((item, idx) => {
    const tr = document.createElement("tr");
    const name = document.createElement("input");
    name.type = "text";
    name.value = item.name || "";
    name.placeholder = "如 WP 模式";
    name.addEventListener("input", () => { item.name = name.value.trim(); });
    const keyInput = document.createElement("input");
    keyInput.type = "text";
    keyInput.value = item.key || "";
    keyInput.placeholder = "如 p / ctrl+p";
    keyInput.addEventListener("input", () => { item.key = keyInput.value.trim(); });
    const fields = [
      ["channel", numInput(item.channel ?? 6, 1, 16)],
      ["low", numInput(item.low ?? 1000, 800, 2200)],
      ["high", numInput(item.high ?? 2000, 800, 2200)],
    ];
    fields.forEach(([key, input]) => {
      input.addEventListener("input", () => { item[key] = num(input.value, item[key]); });
    });
    const toggle = checkInput(item.toggle !== false);
    toggle.addEventListener("change", () => { item.toggle = toggle.checked; });
    tr.appendChild(td(name));
    tr.appendChild(td(makeKeyCell(keyInput)));
    fields.forEach(([, input]) => tr.appendChild(td(input)));
    tr.appendChild(td(toggle));
    tr.appendChild(td(delButton(() => { editorDraft.extras.splice(idx, 1); renderExtras(); })));
    tbody.appendChild(tr);
  });
}

const JSKEY_MAP = {
  ArrowLeft: "left", ArrowRight: "right", ArrowUp: "up", ArrowDown: "down",
  PageUp: "page_up", PageDown: "page_down", Home: "home", End: "end",
  Delete: "delete", Insert: "insert", Backspace: "backspace", Tab: "tab",
  Enter: "enter", " ": "space", CapsLock: "caps_lock",
  Control: "ctrl", Shift: "shift", Alt: "alt", Meta: "win",
};

function eventToCombo(e) {
  const parts = [];
  if (e.ctrlKey) parts.push("ctrl");
  if (e.shiftKey) parts.push("shift");
  if (e.altKey) parts.push("alt");
  if (e.metaKey) parts.push("win");
  let key = JSKEY_MAP[e.key] || e.key.toLowerCase();
  if (["ctrl", "shift", "alt", "win"].includes(key)) {
    return parts.length ? parts.join("+") : key;
  }
  parts.push(key);
  return parts.join("+");
}

function renderKbGlobals() {
  const kb = editorDraft.keyboard || {};
  $("#ed-kb-enabled").checked = kb.enabled !== false;
  $("#ed-kb-source").value = kb.source || "auto";
  $("#ed-kb-axis-rate").value = kb.axis_rate ?? 600;
  $("#ed-kb-throttle-rate").value = kb.throttle_rate ?? 600;
  $("#ed-kb-foreground").checked = !!kb.foreground_only;
  $("#ed-kb-window").value = kb.window_process || "";
}

async function openEditor() {
  try {
    const raw = await api("/api/config/raw");
    if (!raw.exists) { toast("配置文件不存在，先运行 sitlctl setup", true); return; }
    editorDraft = JSON.parse(raw.text);
    $("#editor-path").textContent = raw.path || "";
  } catch (err) {
    toast(`读取配置失败：${err.message}`, true);
    return;
  }
  editorDraft.axes = editorDraft.axes || [];
  editorDraft.buttons = editorDraft.buttons || [];
  editorDraft.buttons3 = editorDraft.buttons3 || [];
  editorDraft.combine = editorDraft.combine || [];
  editorDraft.constants = editorDraft.constants || {};
  editorDraft.keyboard = editorDraft.keyboard || {};
  editorDraft.extras = editorDraft.extras || [];

  $("#ed-host").value = editorDraft.host || "127.0.0.1";
  $("#ed-port").value = editorDraft.port || 5762;
  $("#ed-rate").value = editorDraft.rate_hz || 50;

  renderAxes();
  renderButtons();
  renderButtons3();
  renderCombine();
  renderConstants();
  renderKeys();
  renderExtras();
  renderKbGlobals();
  $("#editor-overlay").classList.remove("hidden");
}

function collectEditorDraft() {
  editorDraft.host = $("#ed-host").value.trim() || "127.0.0.1";
  editorDraft.port = num($("#ed-port").value, 5762);
  editorDraft.rate_hz = num($("#ed-rate").value, 50);

  const constants = {};
  $$("#ed-constants tbody tr").forEach((tr) => {
    const inputs = tr.querySelectorAll("input");
    const ch = num(inputs[0].value, NaN);
    const pwm = num(inputs[1].value, NaN);
    if (Number.isFinite(ch) && Number.isFinite(pwm)) constants[String(ch)] = pwm;
  });
  editorDraft.constants = constants;

  const keys = {};
  $$("#ed-keys tbody tr").forEach((tr) => {
    const action = tr.querySelector("input").value.trim();
    const key = tr.querySelectorAll("input")[1].value.trim();
    if (action && key) keys[action] = key;
  });
  editorDraft.keyboard.enabled = $("#ed-kb-enabled").checked;
  editorDraft.keyboard.source = $("#ed-kb-source").value;
  editorDraft.keyboard.axis_rate = num($("#ed-kb-axis-rate").value, 600);
  editorDraft.keyboard.throttle_rate = num($("#ed-kb-throttle-rate").value, 600);
  editorDraft.keyboard.foreground_only = $("#ed-kb-foreground").checked;
  const win = $("#ed-kb-window").value.trim();
  if (win) editorDraft.keyboard.window_process = win;
  else delete editorDraft.keyboard.window_process;
  editorDraft.keyboard.keys = keys;
  return editorDraft;
}

$("#edit-mapping").addEventListener("click", openEditor);
$("#editor-cancel").addEventListener("click", () => {
  $("#editor-overlay").classList.add("hidden");
  editorDraft = null;
});
$("#editor-save").addEventListener("click", async () => {
  const draft = collectEditorDraft();
  const text = JSON.stringify(draft, null, 2);
  const btn = $("#editor-save");
  btn.disabled = true;
  toast("校验并保存中…", false, true);
  const result = await postJson("/api/config", { op: "save", text });
  btn.disabled = false;
  if (!result) return;
  toast(result.output || "", result.rc !== 0, result.rc !== 0);
  if (result.rc === 0) {
    $("#editor-overlay").classList.add("hidden");
    editorDraft = null;
    loadConfig();
    refreshStatus();
  }
});

$$("#editor-overlay [data-add]").forEach((btn) => {
  btn.addEventListener("click", () => {
    const what = btn.dataset.add;
    if (what === "axes") {
      editorDraft.axes.push({ axis: 0, channel: 5, kind: "bipolar", reverse: false, trim: 1500, deadband: 0.06, expo: 0, threshold: 0, levels: 6, values: [] });
      renderAxes();
    } else if (what === "buttons") {
      editorDraft.buttons.push({ button: 0, channel: 5, low: 1000, high: 2000, toggle: false });
      renderButtons();
    } else if (what === "buttons3") {
      editorDraft.buttons3.push({ channel: 5, up: -1, down: -1, low: 1000, mid: 1500, high: 2000 });
      renderButtons3();
    } else if (what === "combine") {
      editorDraft.combine.push({ channel: 8, a: 5, b: 6, a_levels: 3, b_levels: 2, values: [1000, 1200, 1400, 1600, 1800, 2000] });
      renderCombine();
    } else if (what === "constants") {
      addConstantRow();
    } else if (what === "keys") {
      addKeyRow();
    } else if (what === "extras") {
      editorDraft.extras.push({ name: "", key: "", channel: 6, low: 1000, high: 2000, toggle: true });
      renderExtras();
    }
  });
});

/* ---------------- gimbal (stick) view ---------------- */
// Mode 2 layout: left gimbal = yaw (CH4) + throttle (CH3),
// right gimbal = roll (CH1) + pitch (CH2).  The dot tracks the physical
// stick: pull back (nose-up, low CH2) = dot down, push forward = dot up.
const GIMBAL_DEFS = [
  { label: "偏航 / 油门", xCh: 3, yCh: 2, yInvert: false },
  { label: "横滚 / 俯仰", xCh: 0, yCh: 1, yInvert: false },
];

function buildGimbals(container) {
  container.innerHTML = "";
  container._dots = [];
  for (const def of GIMBAL_DEFS) {
    const wrap = document.createElement("div");
    wrap.className = "gimbal";
    const box = document.createElement("div");
    box.className = "gimbal-box";
    box.innerHTML = '<i class="cross-h"></i><i class="cross-v"></i><b class="gimbal-dot"></b>';
    const label = document.createElement("span");
    label.className = "gimbal-label";
    label.textContent = def.label;
    const vals = document.createElement("span");
    vals.className = "gimbal-vals";
    vals.textContent = "—";
    wrap.append(box, label, vals);
    container.appendChild(wrap);
    container._dots.push({ dot: box.querySelector(".gimbal-dot"), vals, def });
  }
}

function updateGimbals(channels) {
  // .wiz-joy is driven by the wizard's own raw-axis telemetry instead
  $$(".gimbals:not(.wiz-joy)").forEach((container) => {
    if (!container._dots) buildGimbals(container);
    container.classList.toggle("stale", !channels);
    for (const { dot, vals, def } of container._dots) {
      const live = channels && typeof channels[def.xCh] === "number" && typeof channels[def.yCh] === "number";
      const xPwm = live ? channels[def.xCh] : 1500;
      const yPwm = live ? channels[def.yCh] : 1500;
      const xPct = Math.max(0, Math.min(100, (xPwm - 1000) / 10));
      let yPct = Math.max(0, Math.min(100, (yPwm - 1000) / 10));
      if (def.yInvert) yPct = 100 - yPct;
      dot.style.left = xPct + "%";
      dot.style.top = 100 - yPct + "%";
      vals.textContent = live ? `${xPwm} · ${yPwm}` : "—";
    }
  });
}

/* active flight mode (CH8 detent) → green capsule / table row */
function updateModeHighlight(channels) {
  let idx = null;
  if (channels && typeof channels[7] === "number") {
    const d = Math.round((channels[7] - 1000) / 200) + 1;
    if (d >= 1 && d <= 6) idx = d;
  }
  $$(".mode-cap").forEach((el) =>
    el.classList.toggle("active", Number(el.dataset.modeIdx) === idx));
  $$("#mode-table tr[data-mode-idx]").forEach((tr) =>
    tr.classList.toggle("mode-active", Number(tr.dataset.modeIdx) === idx));
  // ARM / NAV WP switches → red/green state capsules
  $$(".sw-cap").forEach((el) => {
    const ch = Number(el.dataset.swChannel);
    const on = !!(channels && typeof channels[ch - 1] === "number" && channels[ch - 1] >= 1500);
    el.classList.toggle("on", !!(channels && channels[ch - 1] !== undefined) && on);
    el.classList.toggle("off", !channels || channels[ch - 1] === undefined ? false : !on);
  });
}

/* ---------------- CH8 mode visualizer ----------------
   knob: dot slides along a segmented track with the raw knob value;
   mix:  dot glides over an a_levels x b_levels matrix (2-pos switch = rows,
   SWA = columns). Raw inputs come from the bridge SHM; when they are
   unavailable (keyboard input), fall back to the CH8 PWM detent. */
let modeVizSig = null;

function buildModeViz(ch8) {
  const box = $("#mode-viz");
  const sig = ch8 ? JSON.stringify(ch8) : "none";
  if (sig === modeVizSig) return;
  modeVizSig = sig;
  box.innerHTML = "";
  box._viz = null;
  if (!ch8) return;
  if (ch8.kind === "knob") {
    const levels = ch8.levels || 6;
    const el = document.createElement("div");
    el.className = "viz-knob";
    const track = document.createElement("div");
    track.className = "viz-track";
    for (let i = 0; i < levels; i++) {
      const seg = document.createElement("div");
      seg.className = "viz-seg";
      seg.textContent = `模式 ${i + 1}`;
      track.appendChild(seg);
    }
    el.appendChild(track);
    box.appendChild(el);
    box._viz = { kind: "knob", levels, segs: Array.from(track.querySelectorAll(".viz-seg")) };
  } else if (ch8.kind === "mix") {
    const a = ch8.a_levels || 3;
    const b = ch8.b_levels || 2;
    const el = document.createElement("div");
    el.className = "viz-mix";
    el.style.gridTemplateColumns = `repeat(${a}, 1fr)`;
    const cells = [];
    for (let row = 0; row < b; row++) {
      for (let col = 0; col < a; col++) {
        const cell = document.createElement("div");
        cell.className = "viz-cell";
        cell.textContent = `模式 ${row * a + col + 1}`;
        el.appendChild(cell);
        cells.push(cell);
      }
    }
    box.appendChild(el);
    box._viz = { kind: "mix", a, b, cells };
  }
}

function pwmToModeIdx(channels, values) {
  if (!channels || typeof channels[7] !== "number") return null;
  let best = null, bestDist = Infinity;
  (values || [1000, 1200, 1400, 1600, 1800, 2000]).forEach((v, i) => {
    const d = Math.abs(channels[7] - v);
    if (d < bestDist) { bestDist = d; best = i; }
  });
  return bestDist <= 120 ? best : null;
}

function updateModeViz(data) {
  const box = $("#mode-viz");
  if (!box) return;
  const ch8 = data.ch8 || null;
  buildModeViz(ch8);
  const viz = box._viz;
  if (!viz) return;
  const live = !!(data.exists && data.age_ms < 1500 && data.sending);
  box.classList.toggle("stale", !live);
  const rawAxes = data.raw_axes || [];
  const rawButtons = data.raw_buttons || [];
  if (viz.kind === "knob") {
    let v = null;
    if (live && data.source !== "keyboard" &&
        Number.isInteger(ch8.axis) && ch8.axis < rawAxes.length) {
      v = rawAxes[ch8.axis];
      if (ch8.reverse) v = -v;
    }
    let idx;
    if (v !== null) {
      const frac = Math.max(0, Math.min(1, (v + 1) / 2));
      idx = Math.min(viz.levels - 1, Math.floor(frac * viz.levels));
    } else {
      idx = live ? pwmToModeIdx(data.channels, ch8.values) : null;
    }
    viz.segs.forEach((s, i) => s.classList.toggle("active", i === idx));
  } else {
    let aLevel = null, bLevel = null;
    if (live && data.source !== "keyboard" &&
        Number.isInteger(ch8.swa_axis) && ch8.swa_axis < rawAxes.length &&
        Number.isInteger(ch8.mix_button) && ch8.mix_button < rawButtons.length) {
      let v = rawAxes[ch8.swa_axis];
      if (ch8.swa_reverse) v = -v;
      aLevel = Math.min(viz.a - 1, Math.max(0, Math.floor(((v + 1) / 2) * viz.a)));
      bLevel = (!!rawButtons[ch8.mix_button]) !== !!ch8.mix_inverted ? 1 : 0;
    } else {
      const idx = live ? pwmToModeIdx(data.channels, ch8.values) : null;
      if (idx !== null) {
        aLevel = idx % viz.a;
        bLevel = Math.floor(idx / viz.a);
      }
    }
    const idx = aLevel === null ? null : bLevel * viz.a + aLevel;
    viz.cells.forEach((c, i) => c.classList.toggle("active", i === idx));
  }
}

/* ---------------- live channel values ---------------- */
// Poll the state file published by hid2msp.py (--state-file) and update the
// "实时值" column in the unified channel table. No UART involved.
async function refreshChannels() {
  let data;
  try {
    data = await api("/api/channels");
  } catch {
    return;
  }
  const cells = $$(".pwm[data-ch]");
  const live = data.exists && data.sending && Array.isArray(data.channels) && data.age_ms < 1500;
  // reflect the live input source faster than the 2.5 s status poll
  if (data.exists && data.age_ms < 1500) {
    const srcNames = { joystick: "手柄", keyboard: "键盘" };
    setHidSource(data.source
      ? `当前输入：${srcNames[data.source] || data.source}${data.device ? ` · ${data.device}` : ""}`
      : "当前输入：—");
    $$("[data-input]").forEach((c) =>
      c.classList.toggle("live", c.dataset.input === data.source));
    updateInputLamps(true, data.source, data.sending, data.input_mode);
    updateSwapButton(data.device);
  } else {
    updateInputLamps(false);
    updateSwapButton(null);
  }
  updateGimbals(live ? data.channels : null);
  updateModeHighlight(live ? data.channels : null);
  updateModeViz(data);
  if (!cells.length) return;
  for (const el of cells) {
    const ch = Number(el.dataset.ch);
    const val = live ? data.channels[ch - 1] : null;
    const bar = el.querySelector(".pwm-bar i");
    const label = el.querySelector(".pwm-val");
    if (typeof val === "number") {
      const pct = Math.max(0, Math.min(100, (val - 1000) / 10));
      bar.style.left = pct + "%";
      label.textContent = String(val);
      el.classList.remove("stale");
    } else {
      bar.style.left = "50%";
      label.textContent = "—";
      el.classList.add("stale");
    }
  }
}

refreshStatus();
loadConfig();
refreshLogs();
refreshChannels();
refreshProfiles();
setInterval(() => { if (!serverStopped) refreshStatus(); }, 2500);
setInterval(() => { if (!serverStopped) refreshChannels(); }, 50);
setInterval(() => {
  if (!serverStopped && $("#log-follow").checked && !$("#pane-logs").classList.contains("hidden")) refreshLogs();
}, 2000);

/* ---------------- setup wizard ---------------- */
let wizardTab = "joystick";
let wizardTimer = null;

async function wizardOp(payload) {
  try {
    return await api("/api/wizard", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  } catch (exc) {
    return { rc: 1, output: String(exc) };
  }
}

function wizardShow(el, visible) { el.classList.toggle("hidden", !visible); }

async function wizardStart(kind) {
  const ch8 = document.querySelector('input[name="wizard-ch8-mode"]:checked');
  const r = await wizardOp({ op: "start", kind, ch8_mode: ch8 ? ch8.value : "knob" });
  if (r.rc !== 0) {
    toast(`向导启动失败：${r.output}`, true);
    $("#wizard-prompt").textContent = `启动失败：${r.output}`;
  }
}

async function openWizard() {
  $("#wizard-overlay").classList.remove("hidden");
  switchWizardTab(wizardTab, true);
  if (wizardTimer === null) {
    wizardTimer = setInterval(refreshWizard, 100);
    refreshWizard();
  }
}

async function closeWizard(cancel = true) {
  if (cancel) await wizardOp({ op: "cancel" });
  $("#wizard-overlay").classList.add("hidden");
  if (wizardTimer !== null) {
    clearInterval(wizardTimer);
    wizardTimer = null;
  }
}

function switchWizardTab(tab, forceStart = false) {
  wizardTab = tab;
  $$(".wizard-tab").forEach((c) => c.classList.toggle("active", c.dataset.wtab === tab));
  wizardShow($("#wizard-joy"), tab === "joystick");
  wizardShow($("#wizard-kbd"), tab === "keyboard");
  if (forceStart) wizardStart(tab);
}

async function refreshWizard() {
  let st;
  try {
    st = await api("/api/wizard");
  } catch {
    return;
  }
  if (!st.active) {
    $("#wizard-prompt").textContent =
      wizardTab === "joystick"
        ? "插好手柄后点击「开始向导」"
        : "点击「开始向导」";
    wizardShow($("#wizard-start"), true);
    wizardShow($("#wizard-ready"), false);
    wizardShow($("#wizard-retry"), false);
    wizardShow($("#wizard-restart"), false);
    wizardShow($("#wizard-save"), false);
    wizardShow($("#wizard-skip"), false);
    wizardShow($("#wizard-ch8"), wizardTab === "joystick");
    return;
  }
  if (st.kind === "joystick") renderJoyWizard(st);
  else renderKbdWizard(st);
}

function renderJoyWizard(st) {
  const sm001 = st.device && st.device.includes("SM001");
  $("#wizard-device").textContent = st.device
    ? `设备：${st.device}${sm001 ? "（SM001 特别适配：SWA 三档可用）" : ""}`
    : "";
  wizardShow($("#wizard-ch8-sm001-hint"), !!sm001);
  renderWizGimbals(st);
  const steps = $("#wizard-steps");
  if (!steps._bound) {
    steps._bound = true;
    steps.addEventListener("click", (e) => {
      const li = e.target.closest("li[data-step]");
      if (li) wizardOp({ op: "goto", action: li.dataset.step });
    });
  }
  // Rebuilding the list every poll would swallow clicks; only re-render on change.
  const sig = st.steps.map((s) => `${s.id}:${s.status}`).join();
  if (steps._sig !== sig) {
    steps._sig = sig;
    steps.innerHTML = "";
    for (const s of st.steps) {
      const li = document.createElement("li");
      li.className = s.status;
      li.dataset.step = s.id;
      li.title = "点击从此步重做（该步及之后的结果作废）";
      const dot = document.createElement("span");
      dot.className = "step-dot";
      const text = document.createElement("span");
      text.textContent = s.title;
      li.append(dot, text);
      steps.appendChild(li);
    }
  }
  $("#wizard-prompt").textContent = st.prompt || "";
  const t = st.telemetry || {};
  const delta = typeof t.delta === "number" ? t.delta : 0;
  $("#wizard-meter-label").textContent =
    t.axis === null || t.axis === undefined
      ? "最强轴：—"
      : `最强轴：axis ${t.axis}（${delta >= 0 ? "+" : ""}${delta.toFixed(2)}）`;
  const fill = $("#wizard-meter-fill");
  const pct = Math.max(-100, Math.min(100, delta * 100));
  if (pct >= 0) {
    fill.style.left = "50%";
    fill.style.width = pct / 2 + "%";
  } else {
    fill.style.left = 50 + pct / 2 + "%";
    fill.style.width = -pct / 2 + "%";
  }
  $("#wizard-warn").textContent = st.warn || "";
  $("#wizard-results").textContent = (st.results || []).join("\n");
  $("#wizard-status").textContent =
    st.phase === "failed" ? "本步失败，可重试" :
    st.phase === "done" ? "采集完成" :
    st.attempts > 0 ? `第 ${st.attempts + 1} 次尝试` : "";
  const extrasStep = st.step === "extras" && st.phase === "extras";
  const readyBtn = $("#wizard-ready");
  readyBtn.textContent = extrasStep ? "下一步" : "准备好了";
  wizardShow($("#wizard-start"), false);
  wizardShow(readyBtn, st.phase === "prepare" || extrasStep);
  wizardShow($("#wizard-retry"), st.phase === "failed");
  wizardShow($("#wizard-restart"), true);
  wizardShow($("#wizard-save"), !!st.can_save);
  wizardShow($("#wizard-ch8"), true);
  const ch8 = document.querySelector(`input[name="wizard-ch8-mode"][value="${st.ch8_mode}"]`);
  if (ch8) ch8.checked = true;
  wizardShow($("#wizard-skip"), false);
  renderWizExtras(st);
}

/* extras step: named custom bindings (keyboard key or joystick switch) on
   free channels. */
function renderWizExtras(st) {
  const panel = $("#wizard-extras");
  const active = st.step === "extras" && st.phase === "extras";
  wizardShow(panel, active);
  if (!active) return;
  const cap = st.extras_capturing || null;
  const rows = st.extras || [];
  const tbody = $("#wizard-extras-tbl tbody");
  const sig =
    rows.map((e) => `${e.kind}:${e.name}:${e.channel}:${e.key ?? e.button}`).join()
    + `|${cap ? `${cap.kind}:${cap.name}` : ""}`;
  if (tbody._sig !== sig) {
    tbody._sig = sig;
    tbody.innerHTML = "";
    rows.forEach((e, idx) => {
      const tr = document.createElement("tr");
      const tdName = document.createElement("td");
      tdName.textContent = e.name;
      const tdKind = document.createElement("td");
      tdKind.textContent = e.kind === "key" ? "键盘按键" : "手柄开关";
      const tdBind = document.createElement("td");
      tdBind.textContent = e.kind === "key" ? e.key : `button ${e.button}`;
      const tdCh = document.createElement("td");
      tdCh.textContent = `CH${e.channel}`;
      const tdOps = document.createElement("td");
      tdOps.appendChild(delButton(() => wizardOp({ op: "extra_remove", index: idx })));
      tr.append(tdName, tdKind, tdBind, tdCh, tdOps);
      tbody.appendChild(tr);
    });
  }
  const addBtn = $("#we-add");
  addBtn.disabled = !!cap;
  addBtn.textContent = cap
    ? (cap.kind === "key" ? "请按键…（30 秒内）" : "请拨动开关…（30 秒内）")
    : "采集并添加";
  $("#we-error").textContent = st.extra_error || "";
}

/* wizard joystick gimbals: driven by the wizard's own raw axis telemetry,
   mapped through the axes detected so far (undetected = dimmed). */
const WIZ_GIMBAL_DEFS = [
  { label: "偏航 / 油门", xKey: "yaw", yKey: "throttle", yInvert: false },
  { label: "横滚 / 俯仰", xKey: "roll", yKey: "pitch", yInvert: false },
];

function renderWizGimbals(st) {
  const container = $("#gimbals-wiz-joy");
  if (!container) return;
  if (!container._items) {
    container.innerHTML = "";
    container._items = WIZ_GIMBAL_DEFS.map((def) => {
      const wrap = document.createElement("div");
      wrap.className = "gimbal stale";
      const box = document.createElement("div");
      box.className = "gimbal-box";
      box.innerHTML = '<i class="cross-h"></i><i class="cross-v"></i><b class="gimbal-dot"></b>';
      const label = document.createElement("span");
      label.className = "gimbal-label";
      label.textContent = def.label;
      const vals = document.createElement("span");
      vals.className = "gimbal-vals";
      vals.textContent = "待采集";
      wrap.append(box, label, vals);
      container.appendChild(wrap);
      return { wrap, dot: box.querySelector(".gimbal-dot"), vals, def };
    });
  }
  const axes = (st.telemetry && st.telemetry.axes) || [];
  const am = st.axis_map || {};
  const pos = (key, invert, unipolar) => {
    const m = am[key];
    if (!m || typeof axes[m.axis] !== "number") return null;
    // Same piecewise lo/center/hi rescale as the bridge's axis_to_pwm, so
    // the wizard gimbals track the full physical throw.
    const lo = typeof m.lo === "number" ? m.lo : -1;
    const hi = typeof m.hi === "number" ? m.hi : 1;
    const c = (typeof m.center === "number" && m.center) ? m.center : (lo + hi) / 2;
    const raw = axes[m.axis];
    const span = raw >= c ? hi - c : c - lo;
    let v = (raw - c) / Math.max(0.05, span);
    v = Math.max(-1, Math.min(1, v));
    if (m.reverse) v = -v;
    let pct = unipolar ? ((v + 1) / 2) * 100 : 50 + v * 50;
    pct = Math.max(0, Math.min(100, pct));
    return invert ? 100 - pct : pct;
  };
  for (const { wrap, dot, vals, def } of container._items) {
    const xm = am[def.xKey], ym = am[def.yKey];
    const xPct = pos(def.xKey, false, xm && xm.unipolar);
    const yPct = pos(def.yKey, def.yInvert, ym && ym.unipolar);
    wrap.classList.toggle("stale", xPct === null || yPct === null);
    dot.style.left = (xPct === null ? 50 : xPct) + "%";
    dot.style.top = (yPct === null ? 50 : 100 - yPct) + "%";
    vals.textContent = (xm && ym && typeof axes[xm.axis] === "number" && typeof axes[ym.axis] === "number")
      ? `${axes[xm.axis].toFixed(2)} · ${axes[ym.axis].toFixed(2)}`
      : "待采集";
  }
}

function renderKbdWizard(st) {
  $("#wizard-device").textContent = "";
  const tbody = $("#wizard-keys tbody");
  // Skip the rebuild when nothing changed so button clicks are not swallowed.
  const sig = st.rows.map((r) => `${r.action}:${r.key}:${r.error}:${r.capturing}:${!!st.capturing}`).join();
  if (tbody._sig !== sig) {
    tbody._sig = sig;
    tbody.innerHTML = "";
    for (const row of st.rows) {
      const tr = document.createElement("tr");
      const label = document.createElement("td");
      label.textContent = row.label;
      const key = document.createElement("td");
      key.textContent = row.key || "—";
      const status = document.createElement("td");
      if (row.capturing) {
        status.innerHTML = '<span class="wizard-capture">请按键…（30 秒内）</span>';
      } else if (row.error) {
        status.innerHTML = `<span class="err-text"></span>`;
        status.firstChild.textContent = row.error;
      } else if (row.key) {
        status.innerHTML = '<span class="badge-ok">✓</span>';
      }
      const ops = document.createElement("td");
      const btn = document.createElement("button");
      btn.className = "btn btn-sm";
      btn.textContent = row.capturing ? "采集中…" : "采集";
      btn.disabled = !!st.capturing;
      btn.addEventListener("click", () => wizardOp({ op: "capture", action: row.action }));
      ops.appendChild(btn);
      tr.append(label, key, status, ops);
      tbody.appendChild(tr);
    }
  }
  $("#wizard-prompt").textContent = "";
  $("#wizard-status").textContent = `已录 ${st.done_count}/${st.total}`;
  wizardShow($("#wizard-start"), false);
  wizardShow($("#wizard-ready"), false);
  wizardShow($("#wizard-retry"), false);
  wizardShow($("#wizard-restart"), true);
  wizardShow($("#wizard-save"), !!st.can_save);
  wizardShow($("#wizard-skip"), false);
  wizardShow($("#wizard-ch8"), false);
}

$("#open-wizard").addEventListener("click", openWizard);
$("#wizard-cancel").addEventListener("click", () => closeWizard(true));
$("#wizard-ready").addEventListener("click", () => wizardOp({ op: "ready" }));
$("#wizard-retry").addEventListener("click", () => wizardOp({ op: "retry" }));
$("#wizard-restart").addEventListener("click", () => wizardOp({ op: "restart" }));
$("#wizard-skip").addEventListener("click", () => wizardOp({ op: "skip" }));
$("#we-add").addEventListener("click", async () => {
  const r = await wizardOp({
    op: "extra_capture",
    name: $("#we-name").value.trim(),
    channel: parseInt($("#we-channel").value, 10),
    kind: $("#we-kind").value,
  });
  if (r.rc !== 0) $("#we-error").textContent = r.output;
});
$$('input[name="wizard-ch8-mode"]').forEach((radio) => {
  radio.addEventListener("change", () => wizardStart("joystick"));
});
$("#wizard-start").addEventListener("click", () => wizardStart(wizardTab));
$("#wizard-save").addEventListener("click", async () => {
  const btn = $("#wizard-save");
  btn.disabled = true;
  btn.textContent = "保存中…（桥重启需几秒）";
  toast("校验并保存中…", false, true);
  const result = await wizardOp({ op: "save" });
  btn.disabled = false;
  btn.textContent = "校验并保存";
  if (result.rc === 0) {
    toast(result.output || "已保存");
    await closeWizard(false);
    loadConfig();
    refreshStatus();
  } else {
    toast(`保存失败：${result.output}`, true, true);
  }
});
$$(".wizard-tab").forEach((chip) => {
  chip.addEventListener("click", () => switchWizardTab(chip.dataset.wtab, true));
});
