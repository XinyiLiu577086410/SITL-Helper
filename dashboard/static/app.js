/* SITL Helper dashboard frontend */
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
      tbody.innerHTML = `<tr><td colspan="5" class="hint">config/hid2msp_inav.json 不存在，先运行 sitlctl setup</td></tr>`;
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

/* ==================== profiles (config schemes) ==================== */
async function refreshProfiles() {
  try {
    const data = await api("/api/profiles");
    $("#profiles-dir").textContent = data.dir ? `目录：${data.dir}` : "";
    const tbody = $("#profiles-table tbody");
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
      tr.children[3].innerHTML = p.valid
        ? `<span class="badge-ok">有效</span>`
        : `<span class="badge-bad" title="">JSON 错误</span>`;
      if (!p.valid) tr.children[3].firstChild.title = p.error || "";
      tr.querySelectorAll("button").forEach((btn) => {
        btn.addEventListener("click", () => onProfileOp(btn.dataset.op, p.name));
      });
      tbody.appendChild(tr);
    }
  } catch (err) {
    console.warn(err);
  }
}

async function onProfileOp(op, name) {
  let payload = { op, name };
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
  refreshProfiles();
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

$("#profile-save-as").addEventListener("click", async () => {
  const name = $("#profile-name").value.trim();
  if (!name) { toast("先输入方案名", true); return; }
  let result = await postJson("/api/profiles", { op: "save_as", name });
  if (result && result.rc === 3) {
    if (!confirm(`方案「${name}」已存在，覆盖？`)) return;
    result = await postJson("/api/profiles", { op: "save_as", name, overwrite: true });
  }
  if (result) toast(result.output || "", result.rc !== 0);
  if (result && result.rc === 0) $("#profile-name").value = "";
  refreshProfiles();
});
$("#profiles-refresh").addEventListener("click", refreshProfiles);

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
      ["a", numInput(item.a ?? 5, 1, 16)],
      ["b", numInput(item.b ?? 6, 1, 16)],
      ["a_levels", numInput(item.a_levels ?? 3, 2, 6)],
      ["b_levels", numInput(item.b_levels ?? 2, 2, 6)],
    ];
    fields.forEach(([, input]) => tr.appendChild(td(input)));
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
    };
    window.addEventListener("keydown", onKey, true);
  });

  const keyCell = document.createElement("div");
  keyCell.style.display = "flex";
  keyCell.style.gap = "6px";
  keyCell.appendChild(keyInput);
  keyCell.appendChild(cap);

  tr.appendChild(td(actionInput));
  tr.appendChild(td(keyCell));
  tr.appendChild(td(delButton(() => tr.remove())));
  tbody.appendChild(tr);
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

  $("#ed-host").value = editorDraft.host || "127.0.0.1";
  $("#ed-port").value = editorDraft.port || 5762;
  $("#ed-rate").value = editorDraft.rate_hz || 50;

  renderAxes();
  renderButtons();
  renderButtons3();
  renderCombine();
  renderConstants();
  renderKeys();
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
    }
  });
});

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
refreshProfiles();
setInterval(refreshStatus, 2500);
setInterval(refreshChannels, 500);
setInterval(() => {
  if ($("#log-follow").checked && !$("#pane-logs").classList.contains("hidden")) refreshLogs();
}, 2000);
