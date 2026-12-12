#!/usr/bin/env python3
"""SITL Helper dashboard server.

A small standard-library HTTP server that wraps ``sitlctl.py`` and serves the
web dashboard. It owns no state of its own: every piece of information comes
from ``sitlctl status --json``, the log files, the HID mapping JSON and
``netstat`` link probing.

Run:
    python server.py [--host 127.0.0.1] [--port 7100]
or via npm:
    npm run dev -- --port 7100
"""

from __future__ import annotations

import argparse
import json
import os
import re
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import wizard

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
STATIC = HERE / "static"
SITLCTL = ROOT / "sitlctl.py"
LOGS = ROOT / "logs"
HID_CONFIG = ROOT / "config" / "hid2msp_inav.json"
BACKUPS = ROOT / "config" / "runtime" / "backups"

PORTS = (5760, 5761, 5762, 5763)
PORT_ROLES = {
    5760: "UART1 · Configurator (MSP)",
    5761: "UART2 · HITL 插件 (MSP_SIMULATOR)",
    5762: "UART3 · 手柄桥 (MSP_SET_RAW_RC)",
    5763: "UART4 · MSP DisplayPort / OSD",
}

ACTIONS = {"start", "stop", "restart"}
COMPONENTS = {"all", "sitl", "bridge"}

# Keep every helper process windowless: the server may run without a
# console, and each console-subprocess would otherwise pop a window.
CREATE_NO_WINDOW = 0x08000000

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


# ---------------------------------------------------------------------------
# sitlctl wrappers
# ---------------------------------------------------------------------------
def run_sitlctl(*args: str, timeout: float = 90.0) -> tuple[int, str]:
    """Run sitlctl.py and return (exit code, combined output)."""
    try:
        proc = subprocess.run(
            [sys.executable, str(SITLCTL), *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, f"sitlctl {' '.join(args)} timed out after {timeout:.0f}s"
    except OSError as exc:
        return 1, str(exc)


class StatusCache:
    """``sitlctl status --json`` takes ~1-2 s; cache it briefly."""

    TTL = 1.5

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stamp = 0.0
        self._data: dict | None = None

    def invalidate(self) -> None:
        with self._lock:
            self._stamp = 0.0

    def get(self) -> dict:
        with self._lock:
            if self._data is not None and time.monotonic() - self._stamp < self.TTL:
                return self._data
        rc, out = run_sitlctl("status", "--json", timeout=30)
        data: dict
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            data = {"error": out.strip() or f"status exited {rc}"}
        with self._lock:
            self._data = data
            self._stamp = time.monotonic()
        return data


STATUS = StatusCache()


def probe_links() -> dict[str, dict]:
    """netstat probe: listening / established counts per SITL TCP port.

    SITL binds dual-stack ([::]:port) and some clients (Configurator) connect
    via ::1, which only shows up under -p tcpv6, so both families are read.
    """
    links = {
        str(port): {"listening": False, "established": 0} for port in PORTS
    }
    output = ""
    for family in ("tcp", "tcpv6"):
        try:
            proc = subprocess.run(
                ["netstat", "-ano", "-p", family],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=CREATE_NO_WINDOW,
            )
            output += proc.stdout
        except (OSError, subprocess.TimeoutExpired):
            pass
    if not output:
        return links
    wanted = {f":{port}" for port in PORTS}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[0].upper() not in ("TCP", "TCPV6"):
            continue
        local, remote, state = parts[1], parts[2], parts[3].upper()
        local_port = local.rsplit(":", 1)[-1]
        remote_port = remote.rsplit(":", 1)[-1]
        if f":{local_port}" in wanted and state == "LISTENING":
            entry = links.get(local_port)
            if entry is not None:
                entry["listening"] = True
        # Count only the client side of a session (foreign = SITL port) so one
        # connection is not double-counted via the listener-side row.
        if state == "ESTABLISHED" and f":{remote_port}" in wanted:
            entry = links.get(remote_port)
            if entry is not None:
                entry["established"] += 1
    return links


INPUT_MODE_FILE = ROOT / "run" / "input-mode.json"


def bridge_input_state() -> dict:
    """Selected input mode plus the live source reported by the bridge."""
    configured = None
    # A runtime selection (dashboard / command file) wins over the config.
    if INPUT_MODE_FILE.is_file():
        try:
            configured = json.loads(INPUT_MODE_FILE.read_text(encoding="utf-8")).get("input")
        except (OSError, ValueError, AttributeError):
            configured = None
    if configured is None and HID_CONFIG.is_file():
        try:
            cfg = json.loads(HID_CONFIG.read_text(encoding="utf-8"))
            configured = (cfg.get("keyboard") or {}).get("source")
        except (OSError, json.JSONDecodeError):
            pass
    if configured == "hid":
        configured = "joystick"

    active = None
    device = None
    # Prefer the live state file over log archaeology.
    live = api_channels()
    if live.get("exists") and live.get("age_ms", 1e9) < 5000:
        return {
            "configured": configured,
            "active": live.get("source"),
            "device": live.get("device"),
        }
    # Scan the recent bridge log backwards; the latest marker wins.
    for line in reversed(tail_lines(LOGS / "bridge.log", 300)):
        if "gamepad reconnected" in line:
            active = "joystick"
            break
        if "gamepad disconnected" in line:
            active = "keyboard"
            break
        if "gamepad:" in line:
            active = "joystick"
            match = re.search(r"gamepad:\s*(.+?)\s+axes=", line)
            if match:
                device = match.group(1)
            break
        if "keyboard: enabled" in line:
            active = "keyboard"
            break
    return {"configured": configured, "active": active, "device": device}


def api_status() -> dict:
    data = dict(STATUS.get())
    data["links"] = probe_links()
    data["ports"] = {str(p): role for p, role in PORT_ROLES.items()}
    data["input"] = bridge_input_state()
    data["server_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return data


CHANNELS_FILE = ROOT / "run" / "channels.json"

from bridge_shm import read_shared_channels  # noqa: E402


_config_cache: dict = {"mtime": None, "data": None}


def hid_config_cached() -> dict:
    """HID mapping config, re-read only when the file changes."""
    try:
        mtime = HID_CONFIG.stat().st_mtime
    except OSError:
        return {}
    if _config_cache["mtime"] != mtime:
        try:
            _config_cache["data"] = json.loads(HID_CONFIG.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            _config_cache["data"] = {}
        _config_cache["mtime"] = mtime
    return _config_cache["data"] or {}


def ch8_source(cfg: dict) -> dict | None:
    """Describe what drives CH8 so the UI can render a raw-input mode view."""
    default_values = [1000, 1200, 1400, 1600, 1800, 2000]
    for item in cfg.get("axes", []):
        if int(item.get("channel", 0)) == 8 and item.get("kind") == "multi":
            return {
                "kind": "knob",
                "axis": item.get("axis"),
                "reverse": bool(item.get("reverse")),
                "levels": int(item.get("levels", 6)),
                "values": item.get("values") or default_values,
            }
    for item in cfg.get("combine", []):
        if int(item.get("channel", 0)) != 8:
            continue
        a_axis = item.get("a_axis")
        a_reverse = bool(item.get("a_reverse", False))
        b_button = item.get("b_button")
        b_inverted = bool(item.get("b_inverted", False))
        if a_axis is None and item.get("a") is not None:
            # Legacy profiles: a/b reference intermediate channels carrying
            # the mix legs; resolve them back to the raw axis/button.
            leg = next(
                (x for x in cfg.get("axes", [])
                 if int(x.get("channel", 0)) == int(item["a"])),
                None,
            )
            if leg is not None:
                a_axis = leg.get("axis")
                a_reverse = bool(leg.get("reverse", False))
        if b_button is None and item.get("b") is not None:
            leg = next(
                (x for x in cfg.get("buttons", [])
                 if int(x.get("channel", 0)) == int(item["b"])),
                None,
            )
            if leg is not None:
                b_button = leg.get("button")
                b_inverted = int(leg.get("low", 1000)) > int(leg.get("high", 2000))
        if a_axis is not None and b_button is not None:
            return {
                "kind": "mix",
                "swa_axis": a_axis,
                "swa_reverse": a_reverse,
                "mix_button": b_button,
                "mix_inverted": b_inverted,
                "a_levels": int(item.get("a_levels", 3)),
                "b_levels": int(item.get("b_levels", 2)),
                "values": item.get("values") or default_values,
            }
    return None


def api_channels() -> dict:
    """Live RC channel values published by hid2msp.py.

    Fast path: the bridge's named shared memory (written every frame).
    Fallback: the throttled JSON state file (older bridges, debugging).
    """
    ch8 = ch8_source(hid_config_cached())
    fast = read_shared_channels()
    if fast is not None:
        age_ms = max(0, int(time.time() * 1000 - fast["ts"] * 1000))
        if age_ms < 1500:
            return {
                "exists": True,
                "age_ms": age_ms,
                "ts": int(fast["ts"] * 1000),
                "sending": fast["sending"],
                "source": fast["source"],
                "device": fast["device"],
                "input_mode": fast["input_mode"],
                "rate_hz": fast["rate_hz"],
                "channels": fast["channels"],
                "raw_axes": fast.get("raw_axes"),
                "raw_buttons": fast.get("raw_buttons"),
                "ch8": ch8,
                "via": "shm",
            }
    if not CHANNELS_FILE.is_file():
        return {"exists": False}
    try:
        data = json.loads(CHANNELS_FILE.read_text(encoding="utf-8"))
        ts_ms = int(float(data.get("ts", 0)) * 1000)
        age_ms = max(0, int(time.time() * 1000) - ts_ms)
    except (OSError, ValueError, TypeError):
        return {"exists": False}
    return {
        "exists": True,
        "age_ms": age_ms,
        "ts": ts_ms,
        "sending": bool(data.get("sending")),
        "source": data.get("source"),
        "device": data.get("device"),
        "input_mode": data.get("input_mode"),
        "rate_hz": data.get("rate_hz"),
        "channels": data.get("channels"),
        "ch8": ch8,
    }


def tail_lines(path: Path, count: int) -> list[str]:
    if not path.is_file():
        return []
    data = path.read_bytes()
    lines = data.decode("utf-8", errors="replace").splitlines()
    return lines[-count:]


def api_logs(source: str, count: int) -> dict:
    count = max(1, min(count, 2000))
    path = LOGS / f"{source}.log"
    return {
        "source": source,
        "path": str(path.relative_to(ROOT)) if path.is_file() else None,
        "lines": tail_lines(path, count),
    }


def channel_summary(cfg: dict) -> list[dict]:
    """Flatten the HID mapping into a per-channel view for the UI."""
    channels: dict[int, dict] = {}
    names: dict[int, str] = {}

    def put(ch: int, kind: str, detail: str) -> None:
        channels.setdefault(ch, {"channel": ch, "sources": []})
        channels[ch]["sources"].append({"kind": kind, "detail": detail})

    for item in cfg.get("axes", []):
        ch = int(item.get("channel", 0))
        kind = item.get("kind", "bipolar")
        detail = f"axis {item.get('axis')} · {kind}"
        if item.get("reverse"):
            detail += " · reverse"
        if kind == "multi":
            detail += f" · {item.get('levels')} 档"
        put(ch, "axis", detail)
        if item.get("name"):
            names.setdefault(ch, str(item["name"]))
    for item in cfg.get("buttons", []):
        ch = int(item.get("channel", 0))
        detail = (
            f"button {item.get('button')} · "
            f"{item.get('low', 1000)}/{item.get('high', 2000)}"
        )
        if item.get("toggle"):
            detail += " · toggle"
        put(ch, "button", detail)
        if item.get("name"):
            names.setdefault(ch, str(item["name"]))
    for item in cfg.get("combine", []):
        ch = int(item.get("channel", 0))
        a_levels = item.get("a_levels", 3)
        b_levels = item.get("b_levels", 2)
        if item.get("a_axis") is not None:
            a_src = f"axis {item.get('a_axis')}"
        else:
            a_src = f"CH{item.get('a')}"
        if item.get("b_button") is not None:
            b_src = f"button {item.get('b_button')}"
        else:
            b_src = f"CH{item.get('b')}"
        put(ch, "combine", f"{a_src} × {b_src} · {a_levels}×{b_levels} 档")
    for key, value in (cfg.get("constants") or {}).items():
        put(int(key), "const", f"常量 {value}")
    for item in cfg.get("extras", []):
        ch = int(item.get("channel", 0))
        detail = (
            f"{item.get('key')} · "
            f"{item.get('low', 1000)}/{item.get('high', 2000)}"
        )
        if item.get("toggle", True):
            detail += " · toggle"
        put(ch, "extra", detail)
        if item.get("name"):
            names[ch] = str(item["name"])

    doc = cfg.get("channel_map") or {}
    mode_table = cfg.get("mode_table") or {}
    rows = []
    for ch in sorted(channels):
        row = channels[ch]
        row["label"] = names.get(ch) or doc.get(str(ch), "")
        rows.append(row)
    return rows, mode_table


def api_config() -> dict:
    if not HID_CONFIG.is_file():
        return {"exists": False, "path": str(HID_CONFIG)}
    try:
        cfg = json.loads(HID_CONFIG.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"exists": True, "error": str(exc), "path": str(HID_CONFIG)}
    rows, mode_table = channel_summary(cfg)
    return {
        "exists": True,
        "path": str(HID_CONFIG.relative_to(ROOT)),
        "path_abs": str(HID_CONFIG),
        "host": cfg.get("host"),
        "port": cfg.get("port"),
        "rate_hz": cfg.get("rate_hz"),
        "keyboard": cfg.get("keyboard") or {},
        "channels": rows,
        "mode_table": mode_table,
        "ch8": ch8_source(cfg),
    }


def api_backups() -> dict:
    items = []
    if BACKUPS.is_dir():
        files = sorted(
            (p for p in BACKUPS.glob("plane-*.bin") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for path in files[:50]:
            items.append(
                {
                    "name": path.name,
                    "size": path.stat().st_size,
                    "mtime": datetime.fromtimestamp(path.stat().st_mtime).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                }
            )
    return {"backups": items}


DOCTOR_RE = re.compile(r"^(PASS|FAIL|WARN)\s+(.*)$")


def api_doctor() -> dict:
    rc, out = run_sitlctl("doctor", timeout=60)
    checks = []
    notes = []
    for line in out.splitlines():
        line = line.rstrip()
        match = DOCTOR_RE.match(line.strip())
        if match:
            checks.append({"level": match.group(1).lower(), "text": match.group(2)})
        elif line.strip().startswith("-"):
            notes.append(line.strip().lstrip("- ").strip())
    return {"rc": rc, "checks": checks, "notes": notes}


def api_action(action: str, component: str) -> dict:
    argv = [action]
    if component != "all":
        argv.append(component)
    rc, out = run_sitlctl(*argv, timeout=120)
    STATUS.invalidate()
    return {"rc": rc, "output": out.strip()}


def api_strays_op(op: str) -> dict:
    if op != "kill":
        return {"rc": 2, "output": "op must be kill"}
    rc, out = run_sitlctl("kill-strays", timeout=30)
    STATUS.invalidate()
    return {"rc": rc, "output": out.strip()}


def api_invert(channel: int) -> dict:
    """Toggle reverse on one RC channel and restart the bridge."""
    if not 1 <= channel <= 16:
        return {"rc": 2, "output": "channel must be 1-16"}
    rc, out = run_sitlctl("invert", str(channel), "--restart", timeout=60)
    STATUS.invalidate()
    return {"rc": rc, "output": out.strip()}


def api_config_op(op: str) -> dict:
    if op not in {"check", "load"}:
        return {"rc": 2, "output": "op must be check or load"}
    rc, out = run_sitlctl("config", op, timeout=90)
    STATUS.invalidate()
    return {"rc": rc, "output": out.strip()}


# ---------------------------------------------------------------------------
# HID mapping config: raw access, validation, profiles
# ---------------------------------------------------------------------------
PROFILES = ROOT / "config" / "profiles"
SCRIPTS = ROOT / "scripts"
CONFIG_BACKUPS = ROOT / "config" / "runtime" / "hid2msp-backups"
PROFILE_NAME = re.compile(r"^[0-9A-Za-z_\-一-鿿][0-9A-Za-z_\- 一-鿿]{0,39}$")


AXIS_KINDS = {"bipolar", "unipolar", "tri", "binary", "multi"}
# Single source of truth lives in scripts/keyboard_input.py (wizard.py's
# import of sitlctl has already put scripts/ on sys.path).
from keyboard_input import REQUIRED_KEYBOARD_ACTIONS  # noqa: E402


def validate_config_text(text: str) -> tuple[bool, str]:
    """Syntax-check, semantic spot-checks, then hid2msp.load_config."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return False, f"JSON 语法错误：第 {exc.lineno} 行 {exc.msg}"
    if not isinstance(data, dict):
        return False, "配置必须是 JSON 对象"
    # load_config accepts any axis kind string; the runtime would silently
    # misbehave, so reject unknown kinds here.
    for i, item in enumerate(data.get("axes") or []):
        kind = str(item.get("kind", "bipolar"))
        if kind not in AXIS_KINDS:
            return False, f"axes[{i}]：未知类型 kind={kind}（可选 {'/'.join(sorted(AXIS_KINDS))}）"
        if item.get("kind") == "multi" and not item.get("values"):
            return False, f"axes[{i}]：multi 类型必须给出 values（各档 PWM）"
    keyboard = data.get("keyboard") or {}
    keys = keyboard.get("keys") or {}
    if keyboard.get("enabled") and str(keyboard.get("source", "auto")) in ("auto", "keyboard"):
        missing = [a for a in REQUIRED_KEYBOARD_ACTIONS if a not in keys]
        if missing:
            return False, "keyboard.keys 缺少动作：" + "、".join(missing)
    bad_key = next((a for a, k in keys.items() if not str(k).strip()), None)
    if bad_key is not None:
        return False, f"keyboard.keys.{bad_key} 的按键不能为空"
    for i, item in enumerate(data.get("extras") or []):
        if not str(item.get("name", "")).strip():
            return False, f"extras[{i}]：名称不能为空"
        if not str(item.get("key", "")).strip():
            return False, f"extras[{i}]（{item.get('name') or '?'}）：按键不能为空"
        ch = item.get("channel")
        if not isinstance(ch, int) or not 1 <= ch <= 16:
            return False, f"extras[{i}]（{item.get('name') or '?'}）：通道必须是 1-16"
    RUN_DIR = ROOT / "run"
    tmp = RUN_DIR / ".validate-config.json"
    try:
        RUN_DIR.mkdir(exist_ok=True)
        tmp.write_text(text, encoding="utf-8")
        proc = subprocess.run(
            [
                sys.executable, "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "import hid2msp, keyboard_input; "
                "c = hid2msp.load_config(sys.argv[2]); "
                "[keyboard_input.resolve_combo(e.key) for e in c.extras]",
                str(SCRIPTS), str(tmp),
            ],
            cwd=ROOT, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=20,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"校验进程执行失败：{exc}"
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    if proc.returncode != 0:
        detail = ((proc.stderr or "") + (proc.stdout or "")).strip()
        last = detail.splitlines()[-1] if detail else f"exit {proc.returncode}"
        return False, f"配置无效：{last}"
    return True, ""


def backup_current_config() -> str:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    CONFIG_BACKUPS.mkdir(parents=True, exist_ok=True)
    target = CONFIG_BACKUPS / f"hid2msp_inav-{ts}.json"
    if HID_CONFIG.is_file():
        target.write_bytes(HID_CONFIG.read_bytes())
    return str(target.relative_to(ROOT))


def restart_bridge_note() -> str:
    bridge = (STATUS.get() or {}).get("bridge") or {}
    if bridge.get("pid"):
        rc, out = run_sitlctl("restart", "bridge", timeout=90)
        STATUS.invalidate()
        tail = out.strip().splitlines()
        return f"bridge 已重启（rc={rc}）" + (f"：{tail[-1]}" if tail else "")
    return "bridge 未运行，下次启动时生效"


def api_config_raw() -> dict:
    if not HID_CONFIG.is_file():
        return {"exists": False, "path": str(HID_CONFIG)}
    return {
        "exists": True,
        "path": str(HID_CONFIG.relative_to(ROOT)),
        "text": HID_CONFIG.read_text(encoding="utf-8"),
    }


def api_config_save(text: str) -> dict:
    ok, err = validate_config_text(text)
    if not ok:
        return {"rc": 2, "output": err}
    backup = backup_current_config()
    try:
        HID_CONFIG.write_text(text, encoding="utf-8")
    except OSError as exc:
        return {"rc": 1, "output": f"写入失败：{exc}"}
    note = restart_bridge_note()
    STATUS.invalidate()
    return {"rc": 0, "output": f"已保存并校验通过（旧配置备份于 {backup}）；{note}"}


def profile_path(name: str) -> Path | None:
    if not PROFILE_NAME.fullmatch(name or ""):
        return None
    path = (PROFILES / f"{name}.json").resolve()
    if path.parent != PROFILES.resolve():
        return None
    return path


def api_profiles() -> dict:
    items = []
    current_data = None
    if HID_CONFIG.is_file():
        try:
            current_data = json.loads(HID_CONFIG.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            current_data = None
    if PROFILES.is_dir():
        for path in sorted(PROFILES.glob("*.json"),
                           key=lambda p: p.stat().st_mtime, reverse=True):
            stat = path.stat()
            ok, err = True, ""
            is_current = False
            try:
                pdata = json.loads(path.read_text(encoding="utf-8"))
                is_current = current_data is not None and pdata == current_data
            except (OSError, json.JSONDecodeError) as exc:
                ok, err = False, str(exc)
            items.append({
                "name": path.stem,
                "file": path.name,
                "size": stat.st_size,
                "mtime": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                "valid": ok,
                "current": is_current,
                "error": err,
            })
    return {
        "dir": str(PROFILES.relative_to(ROOT)),
        "current": HID_CONFIG.name,
        "profiles": items,
    }


def api_profiles_op(payload: dict) -> dict:
    op = str(payload.get("op", ""))
    name = str(payload.get("name", "")).strip()
    path = profile_path(name)
    if op != "list" and path is None:
        return {"rc": 2, "output": "方案名无效（仅限中英文、数字、_ - 空格，≤40 字）"}

    if op == "save_as":
        if not HID_CONFIG.is_file():
            return {"rc": 2, "output": "当前配置不存在，无法另存"}
        if path.exists() and payload.get("overwrite") is not True:
            return {"rc": 3, "output": f"方案 {name} 已存在", "exists": True}
        PROFILES.mkdir(parents=True, exist_ok=True)
        path.write_bytes(HID_CONFIG.read_bytes())
        return {"rc": 0, "output": f"已另存为方案「{name}」"}

    if op == "apply":
        if not path.is_file():
            return {"rc": 2, "output": f"方案不存在：{name}"}
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            return {"rc": 1, "output": f"读取失败：{exc}"}
        ok, err = validate_config_text(text)
        if not ok:
            return {"rc": 2, "output": f"方案校验未通过，未应用。{err}"}
        backup = backup_current_config()
        HID_CONFIG.write_text(text, encoding="utf-8")
        note = restart_bridge_note()
        STATUS.invalidate()
        return {"rc": 0, "output": f"已应用方案「{name}」（原配置备份于 {backup}）；{note}"}

    if op == "rename":
        new_name = str(payload.get("new_name", "")).strip()
        new_path = profile_path(new_name)
        if new_path is None:
            return {"rc": 2, "output": "新方案名无效"}
        if not path.is_file():
            return {"rc": 2, "output": f"方案不存在：{name}"}
        if new_path.exists():
            return {"rc": 2, "output": f"方案 {new_name} 已存在"}
        path.rename(new_path)
        return {"rc": 0, "output": f"已重命名为「{new_name}」"}

    if op == "delete":
        if not path.is_file():
            return {"rc": 2, "output": f"方案不存在：{name}"}
        path.unlink()
        return {"rc": 0, "output": f"已删除方案「{name}」"}

    return {"rc": 2, "output": f"unknown op: {op}"}


def api_backup(label: str) -> dict:
    argv = ["backup", "eeprom"]
    if label:
        argv += ["--name", label]
    rc, out = run_sitlctl(*argv, timeout=30)
    return {"rc": rc, "output": out.strip()}


def api_input(source: str) -> dict:
    """Hot-switch the bridge input source via its command file (no restart)."""
    if source == "swap_2pos":
        # One-shot lane swap for the SM001's interleaved 2-pos switches.
        # The timestamp token lets the bridge apply each request once.
        try:
            INPUT_MODE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = INPUT_MODE_FILE.with_name(INPUT_MODE_FILE.name + ".tmp")
            tmp.write_text(
                json.dumps({"swap_2pos": datetime.now().isoformat(timespec="milliseconds")}),
                encoding="utf-8",
            )
            os.replace(tmp, INPUT_MODE_FILE)
        except OSError as exc:
            return {"rc": 1, "output": f"cannot write {INPUT_MODE_FILE}: {exc}"}
        return {"rc": 0, "output": "已请求对调 SWB/SWC，桥在 0.5 秒内生效（无需重启）"}
    if source not in {"auto", "joystick", "keyboard"}:
        return {"rc": 2, "output": "source must be auto, joystick or keyboard"}
    try:
        INPUT_MODE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = INPUT_MODE_FILE.with_name(INPUT_MODE_FILE.name + ".tmp")
        tmp.write_text(json.dumps({"input": source}), encoding="utf-8")
        os.replace(tmp, INPUT_MODE_FILE)
    except OSError as exc:
        return {"rc": 1, "output": f"cannot write {INPUT_MODE_FILE}: {exc}"}
    live = api_channels()
    if live.get("exists") and live.get("age_ms", 1e9) < 5000:
        note = "已切换，桥在 0.5 秒内生效（无需重启）"
    else:
        note = "已保存，桥启动后自动采用该输入源"
    STATUS.invalidate()
    return {"rc": 0, "output": note}


def api_restore(name: str) -> dict:
    """Restore an eeprom backup by file name (stays inside backups dir)."""
    target = (BACKUPS / name).resolve()
    if BACKUPS.resolve() not in target.parents or not target.is_file():
        return {"rc": 2, "output": f"backup not found: {name}"}
    rc, out = run_sitlctl("restore", "eeprom", str(target), "--yes", timeout=120)
    STATUS.invalidate()
    return {"rc": rc, "output": out.strip()}


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "sitl-helper-dashboard/1.0"

    def log_message(self, fmt: str, *args) -> None:
        # Per-request lines are pure noise at dashboard polling rates
        # (20 Hz); they filled 16 MB of stderr in a few hours once.
        pass

    # -- helpers ---------------------------------------------------------
    def send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path: Path) -> None:
        ctype = CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")
        try:
            body = path.read_bytes()
        except OSError:
            self.send_error(404, "not found")
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # -- routes ----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        if route == "/api/status":
            self.send_json(api_status())
            return
        if route == "/api/channels":
            self.send_json(api_channels())
            return
        if route == "/api/logs":
            source = query.get("src", ["bridge"])[0]
            if source not in {"sitl", "bridge", "sitlctl"}:
                self.send_json({"error": "unknown log source"}, 400)
                return
            try:
                count = int(query.get("n", ["200"])[0])
            except ValueError:
                count = 200
            self.send_json(api_logs(source, count))
            return
        if route == "/api/config":
            self.send_json(api_config())
            return
        if route == "/api/config/raw":
            self.send_json(api_config_raw())
            return
        if route == "/api/profiles":
            self.send_json(api_profiles())
            return
        if route == "/api/backups":
            self.send_json(api_backups())
            return
        if route == "/api/doctor":
            self.send_json(api_doctor())
            return
        if route == "/api/wizard":
            self.send_json(wizard.state())
            return

        if route == "/":
            self.send_file(STATIC / "index.html")
            return
        # static files, no traversal
        candidate = (STATIC / route.lstrip("/")).resolve()
        if candidate.is_file() and STATIC.resolve() in candidate.parents:
            self.send_file(candidate)
            return
        self.send_error(404, "not found")

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/")
        if route not in {"/api/action", "/api/invert", "/api/config", "/api/backup", "/api/restore", "/api/input", "/api/profiles", "/api/wizard", "/api/strays", "/api/server"}:
            self.send_error(404, "not found")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self.send_json({"error": "invalid JSON body"}, 400)
            return

        if route == "/api/action":
            action = str(payload.get("action", ""))
            component = str(payload.get("component", "all"))
            if action not in ACTIONS or component not in COMPONENTS:
                self.send_json({"error": "unknown action/component"}, 400)
                return
            self.send_json(api_action(action, component))
            return
        if route == "/api/strays":
            self.send_json(api_strays_op(str(payload.get("op", ""))))
            return
        if route == "/api/server":
            if str(payload.get("op", "")) != "shutdown":
                self.send_json({"error": "unknown op"}, 400)
                return
            self.send_json({"rc": 0, "output": "dashboard server shutting down"})
            # shutdown() must run outside the serve_forever thread; the small
            # delay lets this response reach the client first.
            threading.Timer(0.4, self.server.shutdown).start()
            return
        if route == "/api/invert":
            try:
                channel = int(payload.get("channel", 0))
            except (TypeError, ValueError):
                channel = 0
            self.send_json(api_invert(channel))
            return
        if route == "/api/config":
            op = str(payload.get("op", ""))
            if op == "save":
                self.send_json(api_config_save(str(payload.get("text", ""))))
            else:
                self.send_json(api_config_op(op))
            return
        if route == "/api/profiles":
            self.send_json(api_profiles_op(payload))
            return
        if route == "/api/backup":
            label = re.sub(r"[^A-Za-z0-9._-]+", "-", str(payload.get("label", "")))[:40]
            self.send_json(api_backup(label))
            return
        if route == "/api/input":
            self.send_json(api_input(str(payload.get("source", ""))))
            return
        if route == "/api/restore":
            if payload.get("confirm") is not True:
                self.send_json({"error": "restore requires confirm:true"}, 400)
                return
            name = Path(str(payload.get("name", ""))).name  # strip any dirs
            self.send_json(api_restore(name))
            return
        if route == "/api/wizard":
            op = str(payload.get("op", ""))
            if op == "start":
                ok, msg = wizard.start(
                    str(payload.get("kind", "")),
                    str(payload.get("ch8_mode", "knob")),
                )
                self.send_json({"rc": 0 if ok else 2, "output": msg})
                return
            if op == "save":
                try:
                    text = wizard.build_text()
                except RuntimeError as exc:
                    self.send_json({"rc": 2, "output": str(exc)})
                    return
                result = api_config_save(text)
                if result.get("rc") == 0:
                    wizard.cancel()
                self.send_json(result)
                return
            if op == "cancel":
                wizard.cancel()
                self.send_json({"rc": 0, "output": ""})
                return
            ok, msg = wizard.op(payload)
            self.send_json({"rc": 0 if ok else 2, "output": msg})
            return


def main() -> int:
    parser = argparse.ArgumentParser(description="SITL Helper dashboard server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7100)
    args = parser.parse_args()

    if not SITLCTL.is_file():
        print(f"error: sitlctl.py not found at {SITLCTL}", file=sys.stderr)
        return 1

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{server.server_address[1]}/"
    print(f"SITL Helper dashboard listening on {url}")
    print(f"project root: {ROOT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
