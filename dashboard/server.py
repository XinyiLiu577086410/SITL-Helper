#!/usr/bin/env python3
"""hid-as-rx dashboard server.

A small standard-library HTTP server that wraps ``hidctl.py`` and serves the
web dashboard. It owns no state of its own: every piece of information comes
from ``hidctl status --json``, the log files, the HID mapping JSON and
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
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
STATIC = HERE / "static"
HIDCTL = ROOT / "hidctl.py"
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
# hidctl wrappers
# ---------------------------------------------------------------------------
def run_hidctl(*args: str, timeout: float = 90.0) -> tuple[int, str]:
    """Run hidctl.py and return (exit code, combined output)."""
    try:
        proc = subprocess.run(
            [sys.executable, str(HIDCTL), *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, f"hidctl {' '.join(args)} timed out after {timeout:.0f}s"
    except OSError as exc:
        return 1, str(exc)


class StatusCache:
    """``hidctl status --json`` takes ~1-2 s; cache it briefly."""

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
        rc, out = run_hidctl("status", "--json", timeout=30)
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


def api_channels() -> dict:
    """Live RC channel values published by hid2msp.py (--state-file)."""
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
    for item in cfg.get("buttons", []):
        ch = int(item.get("channel", 0))
        detail = (
            f"button {item.get('button')} · "
            f"{item.get('low', 1000)}/{item.get('high', 2000)}"
        )
        if item.get("toggle"):
            detail += " · toggle"
        put(ch, "button", detail)
    for key, value in (cfg.get("constants") or {}).items():
        put(int(key), "const", f"常量 {value}")

    doc = cfg.get("channel_map") or {}
    mode_table = cfg.get("mode_table") or {}
    rows = []
    for ch in sorted(channels):
        row = channels[ch]
        row["label"] = doc.get(str(ch), "")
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
    rc, out = run_hidctl("doctor", timeout=60)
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
    rc, out = run_hidctl(*argv, timeout=120)
    STATUS.invalidate()
    return {"rc": rc, "output": out.strip()}


def api_invert(channel: int) -> dict:
    """Toggle reverse on one RC channel and restart the bridge."""
    if not 1 <= channel <= 16:
        return {"rc": 2, "output": "channel must be 1-16"}
    rc, out = run_hidctl("invert", str(channel), "--restart", timeout=60)
    STATUS.invalidate()
    return {"rc": rc, "output": out.strip()}


def api_config_op(op: str) -> dict:
    if op not in {"check", "load"}:
        return {"rc": 2, "output": "op must be check or load"}
    rc, out = run_hidctl("config", op, timeout=90)
    STATUS.invalidate()
    return {"rc": rc, "output": out.strip()}


def api_backup(label: str) -> dict:
    argv = ["backup", "eeprom"]
    if label:
        argv += ["--name", label]
    rc, out = run_hidctl(*argv, timeout=30)
    return {"rc": rc, "output": out.strip()}


def api_input(source: str) -> dict:
    """Hot-switch the bridge input source via its command file (no restart)."""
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
    rc, out = run_hidctl("restore", "eeprom", str(target), "--yes", timeout=120)
    STATUS.invalidate()
    return {"rc": rc, "output": out.strip()}


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "hid-as-rx-dashboard/1.0"

    def log_message(self, fmt: str, *args) -> None:  # quieter logs
        sys.stderr.write(
            "[%s] %s\n" % (datetime.now().strftime("%H:%M:%S"), fmt % args)
        )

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
            if source not in {"sitl", "bridge", "hidctl"}:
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
        if route == "/api/backups":
            self.send_json(api_backups())
            return
        if route == "/api/doctor":
            self.send_json(api_doctor())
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
        if route not in {"/api/action", "/api/invert", "/api/config", "/api/backup", "/api/restore", "/api/input"}:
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
        if route == "/api/invert":
            try:
                channel = int(payload.get("channel", 0))
            except (TypeError, ValueError):
                channel = 0
            self.send_json(api_invert(channel))
            return
        if route == "/api/config":
            self.send_json(api_config_op(str(payload.get("op", ""))))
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


def main() -> int:
    parser = argparse.ArgumentParser(description="hid-as-rx dashboard server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7100)
    args = parser.parse_args()

    if not HIDCTL.is_file():
        print(f"error: hidctl.py not found at {HIDCTL}", file=sys.stderr)
        return 1

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{server.server_address[1]}/"
    print(f"hid-as-rx dashboard listening on {url}")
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
