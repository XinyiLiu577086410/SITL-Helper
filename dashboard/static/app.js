/* hid-as-rx dashboard frontend */
"use strict";

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const CHANNEL_LABELS = {
  1: "Roll 横滚",
  2: "Pitch 俯仰",
  3: "Throttle 油门",
  4: "Yaw 偏航",
  5: "旋钮三档指示",
  6: "SWC → NAV WP",
  7: "SWB → ARM 解锁",
  8: "六段模式",
  9: "NAV LAUNCH（常高）",
};
const MODE_NAMES = ["ANGLE", "HORIZON", "MANUAL", "NAV CRUISE", "NAV POSHOLD", "NAV RTH"];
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
  nav_wp: 6, arm: 7,
  mode_1: 8, mode_2: 8, mode_3: 8,
  mode_4: 8, mode_5: 8, mode_6: 8,
};

/* ---------------- toast ---------------- */
let toastTimer = null;
function toast(text, isErr = false, sticky = false) {
  const el = $("#toast");
  el.textContent = text;
  el.classList.toggle("err", isErr);
  el.classList.remove("hidden");
  clearTimeout(toastTimer);
  if (!sticky) toastTimer = setTimeout(() => el.classList.add("hidden"), 6000);
}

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

  // diagram nodes
  setNode("node-sitl", sitl.running ? "on" : "off");
  setNode("node-bridge", bridge.running ? (bridge.connected ? "on" : "warn") : "off");
  setNode("node-hid", bridge.running ? "on" : "off");
  setNode("node-xplane", xplane.running ? "on" : "off");
  setNode("node-hitl", hitl.connected ? "on" : hitl.installed ? "off" : "warn");
  setNode("node-configurator", (links["5760"] || {}).established > 0 ? "on" : "off");
  setNode("node-osd", sitl.running ? "on" : "off");

  // diagram edges
  setEdge("edge-hid", bridge.running);
  setEdge("edge-5762", (links["5762"] || {}).established > 0, bridge.running);
  setEdge("edge-5760", (links["5760"] || {}).established > 0, sitl.running);
  setEdge("edge-5761", (links["5761"] || {}).established > 0 || hitl.connected, sitl.running);
  setEdge("edge-xplane", xplane.running && hitl.connected, xplane.running);
  setEdge("edge-5763", false, sitl.running);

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
  $("#hid-source").textContent = input.active
    ? `当前输入：${srcNames[input.active] || input.active}${input.device ? ` · ${input.device}` : ""}`
    : "当前输入：—";
  $$("[data-input]").forEach((chip) => {
    const v = chip.dataset.input;
    chip.classList.toggle("active", v === (input.configured || "auto"));
    chip.classList.toggle("live", v === input.active);
  });
}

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
      tbody.innerHTML = `<tr><td colspan="5" class="hint">config/hid2msp_inav.json 不存在，先运行 hidctl setup</td></tr>`;
    } else {
      for (const row of cfg.channels || []) {
        const tr = document.createElement("tr");
        const label = row.label || CHANNEL_LABELS[row.channel] || "";
        const src = (row.sources || []).map((x) => x.detail).join("；");
        tr.innerHTML =
          `<td class="mono">CH${row.channel}</td><td></td><td class="mono"></td><td></td>` +
          `<td class="pwm-cell"><div class="pwm" data-ch="${row.channel}">` +
          `<div class="pwm-bar"><i></i></div><span class="pwm-val mono">—</span></div></td>`;
        tr.children[1].textContent = label;
        tr.children[2].textContent = src;
        tr.children[3].innerHTML = kbByChannel[row.channel] || "—";
        tbody.appendChild(tr);
      }
    }

    // mode table: prefer doc field, else derive from CH8 multi axis
    const modes = deriveModes(cfg);
    const mtbody = $("#mode-table tbody");
    mtbody.innerHTML = "";
    modes.forEach((m, i) => {
      const tr = document.createElement("tr");
      const key = (kb.keys || {})[`mode_${i + 1}`];
      tr.innerHTML = `<td>${i + 1}</td><td class="mono">${m.pwm}</td><td></td><td></td>`;
      tr.children[2].textContent = m.name;
      tr.children[3].innerHTML = key ? `<kbd class="key"></kbd>` : "—";
      if (key) tr.children[3].firstChild.textContent = key;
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
    grouped[ch].push(
      `<span class="kbd-item">${KEY_ACTION_LABELS[action] || action} <kbd class="key"></kbd></span>`
    );
  }
  // fill key names safely (no HTML injection from config)
  const result = {};
  for (const [ch, items] of Object.entries(grouped)) {
    const div = document.createElement("div");
    div.innerHTML = items.join(" ");
    const kbdEls = div.querySelectorAll("kbd");
    // assign in the same order as entries were pushed
    const actionKeys = Object.entries(keys)
      .filter(([a]) => ACTION_TO_CHANNEL[a] === Number(ch))
      .map(([, k]) => k);
    kbdEls.forEach((el, i) => { el.textContent = actionKeys[i] ?? ""; });
    result[ch] = div.innerHTML;
  }
  return result;
}

function deriveModes(cfg) {
  const doc = cfg.mode_table;
  if (doc && typeof doc === "object" && Object.keys(doc).length) {
    return Object.entries(doc).map(([pwm, name]) => ({ pwm, name }));
  }
  const ch8 = (cfg.channels || []).find((c) => c.channel === 8);
  // fall back to the standard six-mode table used by this project
  const pwms = [1000, 1200, 1400, 1600, 1800, 2000];
  return pwms.map((pwm, i) => ({ pwm, name: MODE_NAMES[i] || `MODE ${i + 1}` }));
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

$$(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    $$(".tab").forEach((t) => t.classList.toggle("active", t === tab));
    for (const pane of ["logs", "settings", "doctor", "backups"]) {
      $(`#pane-${pane}`).classList.toggle("hidden", pane !== tab.dataset.tab);
    }
    if (tab.dataset.tab === "logs") refreshLogs();
    if (tab.dataset.tab === "backups") refreshBackups();
    if (tab.dataset.tab === "settings") refreshSettings();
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
    $("#hid-source").textContent = data.source
      ? `当前输入：${srcNames[data.source] || data.source}${data.device ? ` · ${data.device}` : ""}`
      : "当前输入：—";
    $$("[data-input]").forEach((c) =>
      c.classList.toggle("live", c.dataset.input === data.source));
  }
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
setInterval(refreshStatus, 2500);
setInterval(refreshChannels, 500);
setInterval(() => {
  if ($("#log-follow").checked && !$("#pane-logs").classList.contains("hidden")) refreshLogs();
}, 2000);
