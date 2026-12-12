#!/usr/bin/env python3
"""sitlctl - manage INAV SITL and the HID-to-MSP bridge.

X-Plane and INAV Configurator are external tools: this script never launches
or stops them, it only inspects them (read-only) for ``status``/``doctor``.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

if sys.platform != "win32":
    sys.exit("sitlctl.py is the Windows implementation; use the macos branch on macOS.")

VERSION = "2.0.0"

ROOT = Path(__file__).resolve().parent
RUN = ROOT / "run"
LOGS = ROOT / "logs"
CONFIG = ROOT / "config"
RUNTIME = CONFIG / "runtime"
BACKUPS = RUNTIME / "backups"
EEPROM = RUNTIME / "plane.bin"
HID_CONFIG = CONFIG / "hid2msp_inav.json"
BRIDGE = ROOT / "scripts" / "hid2msp.py"
LOGPUMP = ROOT / "scripts" / "logpump.py"
MSP_TAP = ROOT / "scripts" / "msp_tap.py"
HIDCTL_LOG = LOGS / "sitlctl.log"

PORTS = (5760, 5761, 5762, 5763)
COMPONENTS = ("sitl", "bridge")
PWM_MIN, PWM_MAX = 1000, 2000
KINDS = {"bipolar", "unipolar", "tri", "binary", "multi"}

sys.path.insert(0, str(ROOT / "scripts"))
if (ROOT / ".deps").is_dir():
    sys.path.insert(0, str(ROOT / ".deps"))
from keyboard_input import (  # noqa: E402
    KEYBOARD_ACTIONS,
    REQUIRED_KEYBOARD_ACTIONS,
    capture_combo,
    input_available,
    normalize_combo,
    resolve_combo,
)

# ---------------------------------------------------------------------------
# Win32 helpers
# ---------------------------------------------------------------------------
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001
SYNCHRONIZE = 0x00100000
STILL_ACTIVE = 259
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CTRL_BREAK_EVENT = 1

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetExitCodeProcess.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.GenerateConsoleCtrlEvent.argtypes = [wintypes.DWORD, wintypes.DWORD]
kernel32.GenerateConsoleCtrlEvent.restype = wintypes.BOOL
kernel32.GetConsoleWindow.argtypes = []
kernel32.GetConsoleWindow.restype = wintypes.HWND
kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.TerminateProcess.restype = wintypes.BOOL


def _open_process(pid: int, access: int) -> int | None:
    handle = kernel32.OpenProcess(access, False, pid)
    return handle or None


def pid_exists(pid: int) -> bool:
    """True if the PID is alive.  Never uses os.kill (which terminates on Windows)."""
    if pid <= 0:
        return False
    handle = _open_process(pid, PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE)
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def process_name(pid: int) -> str:
    handle = _open_process(pid, PROCESS_QUERY_LIMITED_INFORMATION)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(4096)
        buffer = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return Path(buffer.value).name
        return ""
    finally:
        kernel32.CloseHandle(handle)


def process_path(pid: int) -> Path | None:
    handle = _open_process(pid, PROCESS_QUERY_LIMITED_INFORMATION)
    if not handle:
        return None
    try:
        size = wintypes.DWORD(4096)
        buffer = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return Path(buffer.value)
        return None
    finally:
        kernel32.CloseHandle(handle)


class FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


kernel32.GetProcessTimes.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(FILETIME),
    ctypes.POINTER(FILETIME),
    ctypes.POINTER(FILETIME),
    ctypes.POINTER(FILETIME),
]
kernel32.GetProcessTimes.restype = wintypes.BOOL


def process_creation_time(pid: int) -> float | None:
    """Process start time as a Unix timestamp (to detect PID reuse)."""
    handle = _open_process(pid, PROCESS_QUERY_LIMITED_INFORMATION)
    if not handle:
        return None
    try:
        creation = FILETIME()
        exit_time = FILETIME()
        kernel = FILETIME()
        user = FILETIME()
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            return None
        ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        return ticks / 10_000_000 - 11_644_473_600
    finally:
        kernel32.CloseHandle(handle)


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32FirstW.restype = wintypes.BOOL
kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32NextW.restype = wintypes.BOOL


def process_parents() -> dict[int, int]:
    """pid -> parent pid for all processes (empty dict if the snapshot fails)."""
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID_HANDLE_VALUE:
        return {}
    parents: dict[int, int] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return parents


def process_family(pid: int) -> set[int]:
    """The pid itself plus all descendant pids (e.g. venv-shim children)."""
    if pid <= 0:
        return set()
    children: dict[int, list[int]] = {}
    for child, parent in process_parents().items():
        children.setdefault(parent, []).append(child)
    family = {pid}
    stack = [pid]
    while stack:
        for kid in children.pop(stack.pop(), []):
            if kid not in family:
                family.add(kid)
                stack.append(kid)
    return family


def pid_is_component(component: str, pid: int) -> bool:
    if not pid_exists(pid):
        return False
    created = read_pid_created(component)
    if created:
        actual = process_creation_time(pid)
        if actual is None or abs(actual - created) > 3.0:
            return False  # PID was reused by another process
    name = process_name(pid).lower()
    if not name:
        # Cannot inspect the process; trust our PID file.
        return True
    if component == "sitl":
        return name == "inav_sitl.exe"
    if component == "bridge":
        return name.startswith("python")
    return False


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def err(message: str) -> None:
    print(f"sitlctl: {message}", file=sys.stderr)
    audit(f"ERROR {message}")


def audit(message: str) -> None:
    """Append one timestamped line to logs\\sitlctl.log (never raises)."""
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        with HIDCTL_LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{now()} [{os.getpid()}] {message}\n")
    except OSError:
        pass


def display_path(path: Path) -> str:
    """Prefer .\\relative when the path is inside the current directory."""
    try:
        rel = os.path.relpath(path, Path.cwd())
        if rel.startswith(".."):
            return str(path)
        return rel if rel.startswith(".") else f".{os.sep}{rel}"
    except (OSError, ValueError):
        return str(path)


def ensure_dirs() -> None:
    for path in (RUN, LOGS, RUNTIME):
        path.mkdir(parents=True, exist_ok=True)


def pid_file(component: str) -> Path:
    return RUN / f"{component}.pid"


def log_file(component: str) -> Path:
    return LOGS / f"{component}.log"


def append_log_header(component: str, action: str) -> None:
    ensure_dirs()
    with log_file(component).open("ab") as fh:
        fh.write(f"\n===== {now()} {action} {component} =====\n".encode())


def append_log_line(component: str, line: str) -> None:
    ensure_dirs()
    with log_file(component).open("ab") as fh:
        fh.write(f"{now()} {line.rstrip(chr(10))}\n".encode())


def log_size(component: str) -> int:
    try:
        return log_file(component).stat().st_size
    except OSError:
        return 0


def read_new_log(component: str, offset: int) -> str:
    path = log_file(component)
    try:
        with path.open("rb") as fh:
            fh.seek(offset)
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def read_pid(component: str) -> int | None:
    path = pid_file(component)
    try:
        first = path.read_text().splitlines()[0]
        return int(first.strip())
    except (FileNotFoundError, ValueError, OSError, IndexError):
        return None


def read_pid_created(component: str) -> float:
    """Process creation time stored next to the PID (0 if unknown)."""
    try:
        lines = pid_file(component).read_text().splitlines()
        return float(lines[1]) if len(lines) > 1 else 0.0
    except (FileNotFoundError, ValueError, OSError):
        return 0.0


def write_pid(component: str, pid: int) -> None:
    ensure_dirs()
    created = process_creation_time(pid) or 0.0
    pid_file(component).write_text(f"{pid}\n{created:.3f}\n")


def remove_pid(component: str) -> None:
    try:
        pid_file(component).unlink()
    except FileNotFoundError:
        pass


def component_running(component: str) -> tuple[bool, int | None]:
    pid = read_pid(component)
    if pid is None:
        return False, None
    if pid_is_component(component, pid):
        return True, pid
    remove_pid(component)
    return False, None


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.2) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def wait_ports(ports: tuple[int, ...], timeout: float, pid: int | None = None) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if all(port_open(port) for port in ports):
            return True
        if pid is not None and not pid_exists(pid):
            return False
        time.sleep(0.2)
    return False


def _hidden_run(cmd: list[str], timeout: float = 8.0) -> str:
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        return result.stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def netstat_rows() -> list[tuple[str, str, str, int]] | None:
    """Return (local, foreign, state, pid) rows, or None if netstat failed.

    SITL binds dual-stack ([::]:port) and clients may connect via ::1, which
    only shows under -p tcpv6, so both address families are collected.
    """
    output = _hidden_run(["netstat", "-ano", "-p", "tcp"])
    output += _hidden_run(["netstat", "-ano", "-p", "tcpv6"])
    if not output:
        return None
    rows: list[tuple[str, str, str, int]] = []
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() not in ("TCP", "TCPV6"):
            continue
        try:
            rows.append((parts[1], parts[2], parts[3].upper(), int(parts[4])))
        except (ValueError, IndexError):
            continue
    return rows


def port_has_established(port: int) -> bool:
    rows = netstat_rows()
    if rows is None:
        return False
    suffix = f":{port}"
    return any(
        state == "ESTABLISHED" and (local.endswith(suffix) or foreign.endswith(suffix))
        for local, foreign, state, _pid in rows
    )


def listening_ports(pid: int | None = None) -> set[int]:
    """Ports in LISTENING state, optionally restricted to one owner pid.

    This is connect-free, unlike port_open: safe to poll while SITL is armed.
    """
    rows = netstat_rows() or []
    ports: set[int] = set()
    for local, _foreign, state, row_pid in rows:
        if state != "LISTENING":
            continue
        if pid is not None and row_pid != pid:
            continue
        try:
            ports.add(int(local.rsplit(":", 1)[-1]))
        except (ValueError, IndexError):
            continue
    return ports


def bridge_connected(pid: int) -> bool | None:
    rows = netstat_rows()
    if rows is None:
        return None
    # The bridge may be a child of the tracked pid when the Python launcher
    # re-execs (uv/venv shims spawn the real interpreter as a subprocess).
    family = process_family(pid)
    return any(
        state == "ESTABLISHED" and row_pid in family and foreign.endswith(":5762")
        for _local, foreign, state, row_pid in rows
    )


def _running_pids(image_name: str) -> list[int]:
    output = _hidden_run(
        ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/FO", "CSV", "/NH"],
        timeout=6.0,
    )
    pids: list[int] = []
    for line in output.splitlines():
        line = line.strip()
        if not line.startswith('"'):
            continue
        parts = [item.strip('"') for item in line.split('","')]
        if len(parts) >= 2 and parts[0].lower() == image_name.lower():
            try:
                pids.append(int(parts[1]))
            except ValueError:
                pass
    return pids


def untracked_sitl(our_pid: int | None) -> list[int]:
    """inav_SITL.exe processes that are not the one in run\\sitl.pid."""
    return [pid for pid in _running_pids("inav_SITL.exe") if pid != our_pid]


def untracked_bridge(our_pid: int | None) -> list[int]:
    """Python processes connected to 5762 that are not in run\\bridge.pid."""
    rows = netstat_rows() or []
    ours = process_family(our_pid) if our_pid else set()
    pids = {
        row_pid
        for _local, foreign, state, row_pid in rows
        if state == "ESTABLISHED" and foreign.endswith(":5762") and row_pid not in ours
    }
    return sorted(
        pid for pid in pids if process_name(pid).lower().startswith("python")
    )


# ---------------------------------------------------------------------------
# SITL discovery
# ---------------------------------------------------------------------------
def _sitl_candidates() -> list[Path]:
    found: list[Path] = []

    def add(path: Path) -> None:
        try:
            if path.is_file() and path not in found:
                found.append(path)
        except OSError:
            pass

    env = os.environ.get("HIDCTL_SITL")
    if env:
        add(Path(env).expanduser())

    roots: list[Path] = []
    for variable in ("ProgramFiles", "ProgramFiles(x86)"):
        value = os.environ.get(variable)
        if value:
            roots.append(Path(value))
    if not roots:
        # Some launchers strip ProgramFiles*; fall back to the standard locations.
        # SystemDrive is "C:" (no backslash); Path("C:") / "x" is drive-relative.
        drive = os.environ.get("SystemDrive", "C:").rstrip("\\/") + "\\"
        roots.append(Path(drive) / "Program Files")
        roots.append(Path(drive) / "Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots.append(Path(local) / "Programs")

    for root in roots:
        try:
            entries = [d for d in root.iterdir() if d.is_dir() and d.name.upper().startswith("INAV")]
        except OSError:
            continue
        for entry in entries:
            add(entry / "resources" / "sitl" / "windows" / "inav_SITL.exe")
            add(entry / "resources" / "app" / "resources" / "sitl" / "windows" / "inav_SITL.exe")
            for app_dir in entry.glob("app-*"):
                add(app_dir / "resources" / "sitl" / "windows" / "inav_SITL.exe")
            for child in entry.glob("*"):
                if child.is_dir():
                    add(child / "resources" / "sitl" / "windows" / "inav_SITL.exe")

    which = shutil.which("inav_SITL.exe")
    if which:
        add(Path(which))
    return found


def _path_version(path: Path) -> tuple[int, int, int]:
    best = (0, 0, 0)
    for match in re.findall(r"(\d+)\.(\d+)\.(\d+)", str(path)):
        best = max(best, (int(match[0]), int(match[1]), int(match[2])))
    return best


def find_sitl() -> Path | None:
    env = os.environ.get("HIDCTL_SITL")
    if env:
        path = Path(env).expanduser()
        if path.is_file():
            return path
    candidates = _sitl_candidates()
    if not candidates:
        return None
    return max(candidates, key=_path_version)


# ---------------------------------------------------------------------------
# Process lifecycle
# ---------------------------------------------------------------------------
def spawn(component: str, cmd: list[str]) -> int | None:
    """Start cmd under the log pump; return the child PID or None.

    The pump keeps running after sitlctl exits, timestamps every output line,
    records the child's exit code, and writes/removes run\\<component>.pid.
    """
    ensure_dirs()
    log = log_file(component)
    append_log_header(component, "start")
    append_log_line(component, "$ " + " ".join(cmd))

    pid_path = pid_file(component)
    try:
        pid_path.unlink()
    except FileNotFoundError:
        pass

    pump_cmd = [
        sys.executable,
        "-u",
        str(LOGPUMP),
        "--log",
        str(log),
        "--pidfile",
        str(pid_path),
        "--cwd",
        str(ROOT),
        "--",
        *cmd,
    ]
    try:
        # Force UTF-8 in the child: logpump decodes stdout as UTF-8, and a
        # cp936 default would mojibake any non-ASCII (e.g. extra-key names).
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        pump = subprocess.Popen(
            pump_cmd,
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=DETACHED_PROCESS,
            close_fds=True,
            env=env,
        )
    except OSError as exc:
        append_log_line(component, f"spawn failed: {exc}")
        audit(f"spawn {component} failed: {exc}")
        return None

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        pid = read_pid(component)
        if pid is not None:
            if pid_exists(pid):
                append_log_line(component, f"pid={pid}")
                audit(f"spawn {component} pid={pid} pump={pump.pid}")
                return pid
            break
        if pump.poll() is not None:
            break
        time.sleep(0.1)

    append_log_line(component, "spawn failed (no pid file)")
    audit(f"spawn {component} failed (pump exited)")
    return None


def _terminate(pid: int) -> bool:
    handle = _open_process(pid, PROCESS_TERMINATE)
    if not handle:
        return False
    try:
        return bool(kernel32.TerminateProcess(handle, 1))
    finally:
        kernel32.CloseHandle(handle)


def _taskkill(pid: int) -> None:
    _hidden_run(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=10.0)


def stop_component(component: str) -> int:
    pid = read_pid(component)
    if pid is None:
        remove_pid(component)
        return 0
    if not pid_is_component(component, pid):
        remove_pid(component)
        return 0

    append_log_header(component, "stop")
    audit(f"stop {component} pid={pid}")
    # Ask politely first: CTRL_BREAK to the child's process group.  Without a
    # console there is nothing to signal, so go straight to taskkill.
    graceful = False
    if kernel32.GetConsoleWindow():
        graceful = bool(kernel32.GenerateConsoleCtrlEvent(CTRL_BREAK_EVENT, pid))

    deadline = time.monotonic() + (5.0 if graceful else 0.5)
    while time.monotonic() < deadline:
        if not pid_exists(pid):
            remove_pid(component)
            return 0
        time.sleep(0.1)

    _taskkill(pid)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if not pid_exists(pid):
            remove_pid(component)
            return 0
        time.sleep(0.1)

    if pid_exists(pid):
        _terminate(pid)
    remove_pid(component)
    return 0


def cmd_kill_strays() -> int:
    """Kill inav_SITL.exe / bridge processes that run\\*.pid does not track.

    A stray holds the 5760-5763 listeners, so start refuses to run until it
    is gone.  Only processes matched by untracked_sitl/untracked_bridge are
    touched; the managed components are never targeted here.
    """
    killed: list[str] = []
    sitl_running, sitl_pid = component_running("sitl")
    for pid in untracked_sitl(sitl_pid if sitl_running else None):
        _taskkill(pid)
        killed.append(f"inav_SITL.exe pid {pid}")
    bridge_running, bridge_pid = component_running("bridge")
    for pid in untracked_bridge(bridge_pid if bridge_running else None):
        _taskkill(pid)
        killed.append(f"bridge pid {pid}")
    if not killed:
        print("no stray processes")
        return 0
    audit("kill-strays: " + ", ".join(killed))
    for item in killed:
        print(f"killed  {item}")
    return 0


def start_sitl(wait: bool = True) -> int:
    ensure_dirs()
    running, _ = component_running("sitl")
    if running:
        return 0

    sitl = find_sitl()
    if sitl is None:
        err("SITL not found; install INAV Configurator or set HIDCTL_SITL")
        return 1
    if not sitl.is_file():
        err(f"SITL not found: {sitl}")
        return 1

    strays = untracked_sitl(None)
    if strays:
        err(
            "another inav_SITL.exe is already running: "
            + ", ".join(f"pid {pid}" for pid in strays)
            + " (not in run\\sitl.pid; stop it first)"
        )
        return 1

    busy = [port for port in PORTS if port_open(port)]
    if busy:
        err(
            "SITL ports already in use: "
            + ", ".join(str(p) for p in busy)
            + " (stop old SITL first)"
        )
        return 1

    RUNTIME.mkdir(parents=True, exist_ok=True)
    pid = spawn("sitl", [str(sitl), f"--path={EEPROM}"])
    if pid is None:
        err("failed to start SITL; see logs\\sitl.log")
        return 1

    if wait and not wait_ports((5760, 5761), 20.0, pid):
        err("SITL did not open 5760/5761; see logs\\sitl.log")
        stop_component("sitl")
        return 1
    if not pid_exists(pid):
        err("SITL exited during startup; see logs\\sitl.log")
        remove_pid("sitl")
        return 1
    audit(f"start sitl ok pid={pid}")
    return 0


def start_bridge(wait: bool = True, input_source: str | None = None) -> int:
    ensure_dirs()
    running, _ = component_running("bridge")
    if running:
        return 0

    strays = untracked_bridge(None)
    if strays:
        err(
            "another bridge is already connected to 5762: "
            + ", ".join(f"pid {pid}" for pid in strays)
            + " (not in run\\bridge.pid; stop it first)"
        )
        return 1

    sitl_running, _ = component_running("sitl")
    if not sitl_running:
        err("warning: SITL is not running; bridge will keep retrying 127.0.0.1:5762")
    elif not port_open(5762):
        err(
            "warning: 5762 is closed; SITL UART3 is not MSP yet. "
            "Load config\\INAV_SITL_MINIMAL_NODEFAULTS.txt in Configurator and save."
        )

    if not HID_CONFIG.is_file():
        err(f"HID config not found: {HID_CONFIG}")
        err("run: .\\sitlctl.cmd setup joystick   (gamepad)")
        err("or:  .\\sitlctl.cmd setup keyboard (keyboard only)")
        return 1
    if not BRIDGE.is_file():
        err(f"bridge script not found: {BRIDGE}")
        return 1

    command = [
        sys.executable,
        "-u",
        str(BRIDGE),
        "--config",
        str(HID_CONFIG),
        "--port",
        "5762",
        "--state-file",
        str(RUN / "channels.json"),
        "--command-file",
        str(RUN / "input-mode.json"),
    ]
    if input_source:
        command += ["--input", input_source]
    pid = spawn("bridge", command)
    if pid is None:
        err("failed to start bridge; see logs\\bridge.log")
        return 1

    if wait:
        time.sleep(2.0)
        if not pid_exists(pid):
            err("bridge exited immediately; see logs\\bridge.log")
            remove_pid("bridge")
            return 1
    audit(f"start bridge ok pid={pid}")
    return 0


def start_all(input_source: str | None = None) -> int:
    rc = start_sitl()
    if rc != 0:
        return rc
    rc = start_bridge(input_source=input_source)
    if rc != 0:
        err("bridge failed; stopping SITL to avoid a half-started stack")
        stop_component("sitl")
        return rc
    return 0


def stop_all() -> int:
    stop_component("bridge")
    stop_component("sitl")
    return 0


def cmd_start(component: str, verbose: bool = True, follow: bool = False, input_source: str | None = None) -> int:
    names = ["sitl", "bridge"] if component == "all" else [component]
    offsets = {name: log_size(name) for name in names}

    if component == "sitl":
        rc = start_sitl()
    elif component == "bridge":
        rc = start_bridge(input_source=input_source)
    else:
        rc = start_all(input_source=input_source)

    if verbose:
        for name in names:
            text = read_new_log(name, offsets[name]).strip()
            print(f"--- {name} startup log ---")
            print(text if text else "(no new output)")
        cmd_status(False)
    if follow:
        cmd_logs(component, True, 20)
    return rc


def cmd_stop(component: str, verbose: bool = True) -> int:
    names = ["bridge", "sitl"] if component == "all" else [component]
    for name in names:
        running, pid = component_running(name)
        stop_component(name)
        if verbose:
            if running and pid is not None:
                print(f"{name}: stopped (pid {pid})")
            else:
                print(f"{name}: not running")
    return 0


def cmd_restart(component: str, verbose: bool = True, input_source: str | None = None) -> int:
    if component == "sitl":
        rc = cmd_stop("sitl", verbose)
        if rc != 0:
            return rc
        return cmd_start("sitl", verbose, False, input_source)
    if component == "bridge":
        rc = cmd_stop("bridge", verbose)
        if rc != 0:
            return rc
        return cmd_start("bridge", verbose, False, input_source)
    rc = cmd_stop("all", verbose)
    if rc != 0:
        return rc
    return cmd_start("all", verbose, False, input_source)


# ---------------------------------------------------------------------------
# X-Plane / HITL detection (external; never managed)
# ---------------------------------------------------------------------------
def _steam_roots() -> list[Path]:
    roots: list[Path] = []
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            value, _ = winreg.QueryValueEx(key, "SteamPath")
            roots.append(Path(str(value)))
    except (OSError, ImportError, ValueError):
        pass
    return roots


def _xplane_candidates() -> list[Path]:
    candidates: list[Path] = []
    for variable in ("XPLANE_PATH", "XPLANE_APP"):
        value = os.environ.get(variable)
        if value:
            candidates.append(Path(value))
    for root in _steam_roots():
        candidates.append(root / "steamapps" / "common" / "X-Plane 11")
        candidates.append(root / "steamapps" / "common" / "X-Plane 12")
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if base:
            candidates.append(Path(base) / "X-Plane 11")
            candidates.append(Path(base) / "X-Plane 12")
    candidates.append(Path("C:/X-Plane 11"))
    candidates.append(Path("C:/X-Plane 12"))

    result: list[Path] = []
    seen: set[str] = set()
    for item in candidates:
        try:
            key = str(item.resolve())
        except OSError:
            key = str(item)
        if key not in seen and item.exists():
            seen.add(key)
            result.append(item)
    return result


def _file_version(path: Path) -> str | None:
    try:
        version = ctypes.WinDLL("version", use_last_error=True)
        version.GetFileVersionInfoSizeW.argtypes = [
            wintypes.LPCWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        version.GetFileVersionInfoSizeW.restype = wintypes.DWORD
        version.GetFileVersionInfoW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
        ]
        version.GetFileVersionInfoW.restype = wintypes.BOOL
        version.VerQueryValueW.argtypes = [
            ctypes.c_void_p,
            wintypes.LPCWSTR,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.UINT),
        ]
        version.VerQueryValueW.restype = wintypes.BOOL

        size = version.GetFileVersionInfoSizeW(str(path), None)
        if not size:
            return None
        buffer = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(str(path), 0, size, buffer):
            return None

        pointer = ctypes.c_void_p()
        length = wintypes.UINT()
        if not version.VerQueryValueW(
            buffer, "\\VarFileInfo\\Translation", ctypes.byref(pointer), ctypes.byref(length)
        ):
            return None
        words = ctypes.cast(pointer, ctypes.POINTER(wintypes.WORD))
        language, codepage = words[0], words[1]

        query = f"\\StringFileInfo\\{language:04x}{codepage:04x}\\FileVersion"
        pointer = ctypes.c_void_p()
        length = wintypes.UINT()
        if not version.VerQueryValueW(
            buffer, query, ctypes.byref(pointer), ctypes.byref(length)
        ):
            return None
        return str(ctypes.wstring_at(pointer.value)).strip() or None
    except (OSError, ValueError):
        return None


def _log_version(root: Path) -> str | None:
    try:
        with (root / "Log.txt").open("r", encoding="utf-8", errors="replace") as fh:
            first = fh.readline()
    except OSError:
        return None
    match = re.search(r"X-Plane\s+(\S+)", first)
    return match.group(1) if match else None


def xplane_info() -> dict:
    pids = _running_pids("X-Plane.exe")
    pid = pids[0] if pids else None

    exe: Path | None = None
    if pid is not None:
        exe = process_path(pid)
    if exe is None:
        for candidate in _xplane_candidates():
            if candidate.is_file() and candidate.name.lower() == "x-plane.exe":
                exe = candidate
                break
            if candidate.is_dir() and (candidate / "X-Plane.exe").is_file():
                exe = candidate / "X-Plane.exe"
                break

    version = _file_version(exe) if exe is not None else None
    root = exe.parent if exe is not None else None
    if version is None and root is not None:
        version = _log_version(root)

    return {
        "external": True,
        "managed": False,
        "running": pid is not None,
        "pid": pid,
        "version": version,
        "path": str(exe) if exe is not None else None,
        "root": str(root) if root is not None else None,
    }


def _hitl_candidates(xp: dict) -> list[Path]:
    roots: list[Path] = []
    if xp.get("root"):
        roots.append(Path(xp["root"]))
    for candidate in _xplane_candidates():
        if candidate.is_dir() and candidate.name.lower() != "x-plane.exe":
            roots.append(candidate)

    patterns = (
        "Aircraft/Extra Aircraft/NK_FPVSurfwing/plugins/INAV-X-Plane-HITL/64/win.xpl",
        "Aircraft/Extra Aircraft/*/plugins/INAV-X-Plane-HITL/64/win.xpl",
        "Aircraft/*/plugins/INAV-X-Plane-HITL/64/win.xpl",
    )
    found: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        for pattern in patterns:
            try:
                matches = list(root.glob(pattern))
            except OSError:
                matches = []
            for path in matches:
                key = str(path)
                if key not in seen and path.is_file():
                    seen.add(key)
                    found.append(path)
    return found


def _hitl_version(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        data = path.read_bytes()
        matches = re.findall(rb"V(\d+\.\d+\.\d+)", data)
        if matches:
            return matches[-1].decode("ascii", errors="replace")
    except OSError:
        pass
    return None


def hitl_info(xp: dict | None = None) -> dict:
    if xp is None:
        xp = xplane_info()
    paths = _hitl_candidates(xp)
    path = paths[0] if paths else None
    return {
        "external": True,
        "installed": path is not None,
        "version": _hitl_version(path),
        "path": str(path) if path is not None else None,
        "connected": port_has_established(5761),
    }


def _hitl_label(info: dict) -> str:
    if not info.get("installed"):
        return "plugin not found"
    version = info.get("version") or "version unknown"
    link = "connected" if info.get("connected") else "disconnected"
    return f"installed v{version}  link: {link}"


def _xplane_label(info: dict) -> str:
    version = info.get("version") or "version unknown"
    if info.get("running"):
        return f"running {version}  pid {info.get('pid')}"
    if info.get("path"):
        return f"installed {version}  (not running)"
    return "not found"


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------
def status_data() -> dict:
    sitl_running, sitl_pid = component_running("sitl")
    bridge_running, bridge_pid = component_running("bridge")

    connected = None
    if bridge_running and bridge_pid is not None:
        connected = bridge_connected(bridge_pid)

    eeprom = {
        "path": str(EEPROM),
        "exists": EEPROM.is_file(),
        "size": EEPROM.stat().st_size if EEPROM.is_file() else None,
        "mtime": (
            datetime.fromtimestamp(EEPROM.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            if EEPROM.is_file()
            else None
        ),
    }
    xp = xplane_info()
    sitl = find_sitl()
    stray_sitl = untracked_sitl(sitl_pid if sitl_running else None)
    stray_bridge = untracked_bridge(bridge_pid if bridge_running else None)
    # Never probe SITL ports by connecting: the Cygwin SITL build dies from
    # SIGPIPE when a client connects and drops mid-write (e.g. while the OSD
    # stream is active after arming).  Read LISTENING state from netstat.
    listening = listening_ports(sitl_pid if sitl_running else None)
    return {
        "platform": "windows",
        "sitl": {
            "running": sitl_running,
            "pid": sitl_pid,
            "ports": {str(port): port in listening for port in PORTS},
            "binary": str(sitl) if sitl else None,
        },
        "bridge": {
            "running": bridge_running,
            "pid": bridge_pid,
            "target": "127.0.0.1:5762",
            "connected": connected,
        },
        "stray": {
            "sitl": [
                {"pid": pid, "name": process_name(pid) or "?"} for pid in stray_sitl
            ],
            "bridge": [
                {"pid": pid, "name": process_name(pid) or "?"} for pid in stray_bridge
            ],
        },
        "eeprom": eeprom,
        "config": str(HID_CONFIG),
        "xplane": xp,
        "hitl": hitl_info(xp),
    }


def cmd_status(as_json: bool) -> int:
    data = status_data()

    if as_json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        sitl = data["sitl"]
        if sitl["running"]:
            open_ports = [p for p, is_open in sitl["ports"].items() if is_open]
            print(
                f"sitl    running  pid {sitl['pid']}  ports "
                + (",".join(open_ports) if open_ports else "none")
            )
        else:
            print("sitl    stopped")

        bridge = data["bridge"]
        if bridge["running"]:
            if bridge["connected"] is True:
                state = "connected"
            elif bridge["connected"] is False:
                state = "waiting"
            else:
                state = "unknown"
            print(f"bridge  running  pid {bridge['pid']}  target {bridge['target']}  {state}")
        else:
            print("bridge  stopped")

        eeprom = data["eeprom"]
        if eeprom["exists"]:
            print(f"eeprom  {display_path(EEPROM)}  ({eeprom['size']} bytes, {eeprom['mtime']})")
        else:
            print(f"eeprom  {display_path(EEPROM)}  (missing)")

        print(f"config  {display_path(HID_CONFIG)}")
        print(f"xplane  {_xplane_label(data['xplane'])}  (external, not managed)")
        print(f"hitl    {_hitl_label(data['hitl'])}  (X-Plane plugin)")

        for item in data["stray"]["sitl"]:
            print(
                f"stray   pid {item['pid']}  {item['name']}  "
                "(inav_SITL not managed by this sitlctl)"
            )
        for item in data["stray"]["bridge"]:
            print(
                f"stray   pid {item['pid']}  {item['name']}  "
                "(connected to 5762, not managed by this sitlctl)"
            )

    ok = (
        data["sitl"]["running"]
        and data["bridge"]["running"]
        and data["bridge"]["connected"] is not False
    )
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# Logs
# ---------------------------------------------------------------------------
def tail_lines(path: Path, count: int) -> list[str]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return []
    return lines[-count:] if count > 0 else lines


def cmd_logs(component: str, follow: bool, lines: int) -> int:
    names = ["sitl", "bridge", "sitlctl"] if component == "all" else [component]
    paths = [log_file(name) for name in names]

    if follow:
        existing = [path for path in paths if path.is_file()]
        if not existing:
            err("no log files yet")
            return 1
        for path in existing:
            print(f"==> {path} <==")
            for line in tail_lines(path, lines):
                print(line.rstrip("\n"))
        handles = []
        for path in existing:
            handle = path.open("r", encoding="utf-8", errors="replace")
            handle.seek(0, os.SEEK_END)
            handles.append(handle)
        print("(following; Ctrl-C to stop)")
        try:
            while True:
                moved = False
                for handle in handles:
                    chunk = handle.read()
                    if chunk:
                        sys.stdout.write(chunk)
                        sys.stdout.flush()
                        moved = True
                if not moved:
                    time.sleep(0.3)
        except KeyboardInterrupt:
            print()
        finally:
            for handle in handles:
                handle.close()
        return 0

    missing = False
    for path in paths:
        print(f"==> {path} <==")
        if not path.is_file():
            print("(missing)")
            missing = True
            continue
        for line in tail_lines(path, lines):
            print(line.rstrip("\n"))
        print()
    return 1 if missing and all(not path.is_file() for path in paths) else 0


# ---------------------------------------------------------------------------
# Backups
# ---------------------------------------------------------------------------
def safe_label(label: str | None) -> str:
    if not label:
        return ""
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-")
    return f"-{value}" if value else ""


def backup_eeprom(label: str | None = None, quiet: bool = False) -> Path | None:
    if not EEPROM.is_file():
        err(f"eeprom not found: {EEPROM}")
        return None

    BACKUPS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = f"plane-{stamp}{safe_label(label)}"
    target = BACKUPS / f"{base}.bin"
    counter = 1
    while target.exists():
        target = BACKUPS / f"{base}-{counter:02d}.bin"
        counter += 1

    if not quiet:
        running, _ = component_running("sitl")
        if running:
            err("warning: live eeprom snapshot; avoid saving config at the same time")
    shutil.copyfile(EEPROM, target)
    audit(f"backup eeprom {target}")
    return target


def cmd_backup(label: str | None) -> int:
    path = backup_eeprom(label)
    if path is None:
        return 1
    print(path)
    return 0


def cmd_backups() -> int:
    BACKUPS.mkdir(parents=True, exist_ok=True)
    files = sorted(
        (p for p in BACKUPS.glob("plane-*.bin") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not files:
        print("no backups")
        return 0

    print(f"{'TIME':20} {'SIZE':>8}  NAME")
    for path in files:
        mtime = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        print(f"{mtime:20} {path.stat().st_size:>7}  {path.name}")
    return 0


def resolve_backup(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        candidate = Path.cwd() / path
        if candidate.exists():
            return candidate.resolve()
        candidate = ROOT / path
        if candidate.exists():
            return candidate.resolve()
        return path
    return path


def cmd_restore(file: str, yes: bool, no_start: bool, no_backup: bool) -> int:
    if not yes:
        err("restore is destructive; pass --yes")
        return 2

    source = resolve_backup(file)
    if not source.is_file():
        err(f"backup not found: {file}")
        return 1
    if EEPROM.exists() and source.resolve() == EEPROM.resolve():
        err("source is the current eeprom; choose a backup file")
        return 1

    stop_all()
    previous = None
    if not no_backup and EEPROM.is_file():
        previous = backup_eeprom("before-restore", quiet=True)
    RUNTIME.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, EEPROM)

    print(f"restored: {source} -> {EEPROM}")
    audit(f"restore eeprom {source} -> {EEPROM}")
    if previous:
        print(f"previous eeprom saved: {previous}")

    if no_start:
        return 0
    return start_all()


# ---------------------------------------------------------------------------
# Reset
# ---------------------------------------------------------------------------
def cmd_reset(no_backup: bool, yes: bool) -> int:
    if not yes:
        err("reset eeprom is destructive; pass --yes")
        return 2

    stop_all()
    backup = None
    if not no_backup and EEPROM.is_file():
        backup = backup_eeprom("before-reset", quiet=True)
    try:
        EEPROM.unlink()
    except FileNotFoundError:
        pass

    rc = start_sitl()
    print(f"eeprom reset: {EEPROM}")
    if backup:
        print(f"backup: {backup}")
    else:
        print("backup: none")
    print(
        "next: Configurator -> TCP 127.0.0.1:5760 -> CLI -> paste "
        "config\\INAV_SITL_MINIMAL_NODEFAULTS.txt -> save"
    )
    print("then: sitlctl.cmd start bridge")
    return rc


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------
def _check_channel(channel: int, where: str, errors: list[str]) -> None:
    if not isinstance(channel, int) or not 1 <= channel <= 16:
        errors.append(f"{where}: channel must be 1..16")


def _check_pwm(value: int, where: str, errors: list[str]) -> None:
    if not isinstance(value, int) or not PWM_MIN <= value <= PWM_MAX:
        errors.append(f"{where}: PWM must be {PWM_MIN}..{PWM_MAX}")


def validate_config(path: Path) -> list[str]:
    errors: list[str] = []
    if not path.is_file():
        return [f"config not found: {path}"]

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"cannot parse JSON: {exc}"]

    if not isinstance(data, dict):
        return ["top-level JSON must be an object"]

    port = data.get("port", 5762)
    if not isinstance(port, int) or not 1 <= port <= 65535:
        errors.append("port must be 1..65535")
    rate = data.get("rate_hz", 50)
    if not isinstance(rate, (int, float)) or rate <= 0:
        errors.append("rate_hz must be > 0")

    channels: dict[int, str] = {}
    has_mapping = bool(
        data.get("axes")
        or data.get("buttons")
        or data.get("buttons3")
        or data.get("combine")
        or data.get("constants")
    )

    def claim(channel: int, where: str) -> None:
        _check_channel(channel, where, errors)
        if isinstance(channel, int):
            if channel in channels:
                errors.append(f"{where}: channel {channel} already used by {channels[channel]}")
            else:
                channels[channel] = where

    for index, item in enumerate(data.get("axes", []) or []):
        where = f"axes[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{where}: must be an object")
            continue
        if not isinstance(item.get("axis"), int) or item.get("axis", -1) < 0:
            errors.append(f"{where}: axis must be >= 0")
        claim(item.get("channel"), where)
        kind = item.get("kind", "bipolar")
        if kind not in KINDS:
            errors.append(f"{where}: kind must be one of {sorted(KINDS)}")
        trim = item.get("trim", 1500)
        _check_pwm(trim, f"{where}.trim", errors)
        if kind == "multi":
            levels = item.get("levels", 6)
            values = item.get("values", [])
            if not isinstance(levels, int) or levels < 2:
                errors.append(f"{where}: levels must be >= 2")
            if not isinstance(values, list) or len(values) != levels:
                errors.append(f"{where}: values length must equal levels")
            else:
                for value in values:
                    _check_pwm(value, f"{where}.values", errors)

    for index, item in enumerate(data.get("buttons", []) or []):
        where = f"buttons[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{where}: must be an object")
            continue
        if not isinstance(item.get("button"), int) or item.get("button", -1) < 0:
            errors.append(f"{where}: button must be >= 0")
        claim(item.get("channel"), where)
        _check_pwm(item.get("low", PWM_MIN), f"{where}.low", errors)
        _check_pwm(item.get("high", PWM_MAX), f"{where}.high", errors)

    for index, item in enumerate(data.get("buttons3", []) or []):
        where = f"buttons3[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{where}: must be an object")
            continue
        claim(item.get("channel"), where)
        for key in ("low", "mid", "high"):
            if key in item:
                _check_pwm(item[key], f"{where}.{key}", errors)

    for index, item in enumerate(data.get("combine", []) or []):
        where = f"combine[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{where}: must be an object")
            continue
        claim(item.get("channel"), where)
        a_axis = item.get("a_axis")
        if a_axis is not None:
            if not isinstance(a_axis, int) or a_axis < 0:
                errors.append(f"{where}.a_axis: must be >= 0")
        else:
            value = item.get("a")
            if not isinstance(value, int) or not 1 <= value <= 16:
                errors.append(f"{where}.a: must be channel 1..16 (or set a_axis)")
        b_button = item.get("b_button")
        if b_button is not None:
            if not isinstance(b_button, int) or b_button < 0:
                errors.append(f"{where}.b_button: must be >= 0")
        else:
            value = item.get("b")
            if not isinstance(value, int) or not 1 <= value <= 16:
                errors.append(f"{where}.b: must be channel 1..16 (or set b_button)")
        values = item.get("values", []) or []
        need = int(item.get("a_levels", 3)) * int(item.get("b_levels", 2))
        if len(values) < need:
            errors.append(f"{where}.values: need at least a_levels*b_levels ({need}) entries")
        for value in values:
            _check_pwm(value, f"{where}.values", errors)

    for key, value in (data.get("constants", {}) or {}).items():
        try:
            channel = int(key)
        except (TypeError, ValueError):
            errors.append(f"constants[{key!r}]: key must be a channel number")
            continue
        claim(channel, f"constants[{key}]")
        _check_pwm(value, f"constants[{key}]", errors)

    for index, item in enumerate(data.get("extras", []) or []):
        where = f"extras[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{where}: must be an object")
            continue
        if not str(item.get("name", "")).strip():
            errors.append(f"{where}: name must be non-empty")
        claim(item.get("channel"), where)
        key_name = str(item.get("key", "")).strip()
        if not key_name:
            errors.append(f"{where}: key must be non-empty")
        else:
            try:
                resolve_combo(normalize_combo(key_name))
            except ValueError as exc:
                errors.append(f"{where}.key: {exc}")
        _check_pwm(item.get("low", PWM_MIN), f"{where}.low", errors)
        _check_pwm(item.get("high", PWM_MAX), f"{where}.high", errors)
        has_mapping = True

    if "keyboard" in data:
        keyboard = data.get("keyboard") or {}
        if not isinstance(keyboard, dict):
            errors.append("keyboard: must be an object")
        else:
            source = str(keyboard.get("source", "auto")).lower()
            if source not in ("auto", "hid", "keyboard"):
                errors.append("keyboard.source: must be auto, hid, or keyboard")
            for field_name in ("axis_rate", "throttle_rate"):
                value = keyboard.get(field_name, 600)
                if not isinstance(value, (int, float)) or value <= 0:
                    errors.append(f"keyboard.{field_name}: must be > 0")
            if not isinstance(keyboard.get("foreground_only", True), bool):
                errors.append("keyboard.foreground_only: must be true or false")
            window_process = keyboard.get("window_process", "X-Plane.exe")
            if not isinstance(window_process, str) or not window_process.strip():
                errors.append("keyboard.window_process: must be a non-empty string")
            keys = keyboard.get("keys", {}) or {}
            if not isinstance(keys, dict):
                errors.append("keyboard.keys: must be an object")
            else:
                used_keys: dict[str, str] = {}
                for action, key_name in keys.items():
                    if action not in KEYBOARD_ACTIONS:
                        errors.append(f"keyboard.keys.{action}: unknown action")
                    try:
                        canonical = normalize_combo(key_name)
                        resolve_combo(canonical)
                    except ValueError as exc:
                        errors.append(f"keyboard.keys.{action}: {exc}")
                        continue
                    if canonical in used_keys and used_keys[canonical] != action:
                        errors.append(
                            f"keyboard.keys.{action}: key {canonical!r} already used by "
                            f"{used_keys[canonical]}"
                        )
                    used_keys[canonical] = action
                has_mapping = has_mapping or bool(keys)

    if not has_mapping:
        errors.append("no mappings configured; run: .\\sitlctl.cmd setup joystick (or setup keyboard)")

    return errors


def cmd_config_check() -> int:
    errors = validate_config(HID_CONFIG)
    if errors:
        for item in errors:
            err(item)
        return 4
    print(f"OK: {HID_CONFIG}")
    return 0


def cmd_config_show() -> int:
    print(f"root        {display_path(ROOT)}")
    print(f"sitl        {display_path(find_sitl()) if find_sitl() else 'not found'}")
    print(f"eeprom      {display_path(EEPROM)}")
    print(f"hid config  {display_path(HID_CONFIG)}")
    print(f"backups     {display_path(BACKUPS)}")
    print(f"logs        {display_path(LOGS)}")
    print(f"pid dir     {display_path(RUN)}")
    return 0


def cmd_invert(channel: int, restart: bool = False) -> int:
    data = _read_hid_data()
    target = None
    for item in data.get("axes", []):
        if item.get("channel") == channel:
            target = item
            break
    if target is None:
        err(f"CH{channel} is not an axis channel in {display_path(HID_CONFIG)}")
        return 1

    target["reverse"] = not bool(target.get("reverse", False))
    HID_CONFIG.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(
        f"CH{channel}: axis {target.get('axis')} reverse="
        f"{str(target['reverse']).lower()}"
    )
    audit(f"invert CH{channel} axis={target.get('axis')} reverse={target['reverse']}")

    errors = validate_config(HID_CONFIG)
    if errors:
        for item in errors:
            err(item)
        return 1

    if restart:
        stop_component("bridge")
        return start_bridge()
    print("next: .\\sitlctl.cmd restart bridge")
    return 0


def _cli_commands(path: Path) -> list[str]:
    commands: list[str] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            commands.append(stripped)
    return commands


def _cli_session(port: int, commands: list[str], save: bool) -> tuple[list[str], int]:
    """Enter the INAV CLI with '#', send commands, optionally 'save'.

    Returns (error lines, command count).
    """
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.settimeout(0.2)
    output = bytearray()

    def drain() -> None:
        while True:
            try:
                chunk = sock.recv(8192)
            except (socket.timeout, OSError):
                return
            if not chunk:
                return
            output.extend(chunk)

    sock.sendall(b"#")
    time.sleep(0.5)
    drain()

    for command in commands:
        sock.sendall(command.encode() + b"\r\n")
        time.sleep(0.012)
        drain()

    time.sleep(0.3)
    drain()

    if save:
        sock.sendall(b"save\r\n")
        time.sleep(0.5)
        drain()

    try:
        sock.close()
    except OSError:
        pass

    text = output.decode("utf-8", errors="replace")
    errors = [
        line.strip()
        for line in text.splitlines()
        if not line.strip().startswith("#")
        and ("nknown" in line or "nvalid" in line or "rror" in line or "ailed" in line)
    ]
    return errors, len(commands)


def cmd_config_load(file: str | None, port: int, save: bool) -> int:
    path = Path(file).expanduser() if file else CONFIG / "INAV_SITL_MINIMAL_NODEFAULTS.txt"
    if not path.is_file():
        err(f"CLI file not found: {path}")
        return 1
    if not port_open(port):
        err(f"SITL is not listening on 127.0.0.1:{port}; run 'sitlctl.cmd start sitl' first")
        return 1

    commands = _cli_commands(path)
    if not commands:
        err(f"no commands in {path}")
        return 1

    audit(f"config load file={path} port={port} save={save} commands={len(commands)}")

    print(f"loading {len(commands)} CLI commands from {display_path(path)} into 127.0.0.1:{port}")
    errors, count = _cli_session(port, commands, save)
    print(f"sent {count} commands" + (" and requested save" if save else " (not saved)"))

    if errors:
        print(f"{len(errors)} error line(s):")
        for line in errors[:20]:
            print(f"  {line}")
    else:
        print("no error lines in the CLI response")

    if save:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and port_open(port):
            time.sleep(0.2)
        while time.monotonic() < deadline and not port_open(port):
            time.sleep(0.2)
        if port_open(port):
            print("SITL rebooted and is listening again")
            return 0
        err("SITL did not come back after save; check logs\\sitl.log")
        return 1
    return 0


# ---------------------------------------------------------------------------
# HID setup wizard
# ---------------------------------------------------------------------------
SETUP_WAIT_SECONDS = 10.0
SETUP_HOLD_SECONDS = 1.0
SETUP_MODE_HOLD_SECONDS = 3.0
SETUP_AXIS_THRESHOLD = 0.7
SETUP_KNOB_THRESHOLD = 0.8


def _ask(message: str) -> None:
    try:
        input(message)
    except EOFError:
        raise KeyboardInterrupt


def _detect_axis_hold(
    pad,
    timeout: float,
    threshold: float = SETUP_AXIS_THRESHOLD,
    hold_seconds: float = SETUP_HOLD_SECONDS,
    exclude_axes: frozenset[int] = frozenset(),
) -> tuple[int, float] | None:
    """Wait for an axis to pass ``threshold`` and hold there; return (axis, delta).

    The same axis must keep the same sign for ``hold_seconds`` so a stick
    swept through on the way to another one is not misdetected.
    """
    baseline, _ = pad.poll()
    deadline = time.monotonic() + timeout
    candidate_axis: int | None = None
    candidate_sign = 0
    hold_start: float | None = None
    next_report = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        now = time.monotonic()
        axes, _ = pad.poll()
        if len(axes) == len(baseline):
            deltas = [axes[i] - baseline[i] for i in range(len(axes))]
            candidates = [i for i in range(len(deltas)) if i not in exclude_axes]
            if candidates:
                axis = max(candidates, key=lambda i: abs(deltas[i]))
                delta = deltas[axis]
                sign = 1 if delta > 0 else -1
                if abs(delta) >= threshold:
                    if axis != candidate_axis or sign != candidate_sign:
                        candidate_axis, candidate_sign, hold_start = axis, sign, now
                    elif hold_start is not None and now - hold_start >= hold_seconds:
                        print()
                        return axis, delta
                else:
                    candidate_axis = None
                    hold_start = None
        if time.monotonic() >= next_report:
            print(".", end="", flush=True)
            next_report += 1.0
        time.sleep(0.02)
    print()
    return None


def _sample_direction(pad, control: str, direction: str, throttle: bool = False) -> tuple[int, float] | None:
    """Capture one direction of one control; up to 3 attempts."""
    for attempt in range(3):
        if throttle:
            text = f"{control}：把油门推到「{direction}」位置，保持约 1 秒再松开"
        else:
            text = f"{control}：把摇杆向「{direction}」打到最大，保持约 1 秒再松开"
        if attempt:
            text += "（上一次没有检测到，请重试）"
        print(text)
        found = _detect_axis_hold(pad, SETUP_WAIT_SECONDS)
        if found is None:
            print(f"  没有检测到有效移动，第 {attempt + 1}/3 次失败")
            continue
        axis, delta = found
        sign = "正" if delta > 0 else "负"
        print(f"  -> 已检测到：axis {axis}，{sign}方向（变化 {delta:+.2f}）")
        _ask("  按 Enter 确认并继续")
        return axis, delta
    return None


def _capture_pair(
    pad,
    label: str,
    first: str,
    second: str,
    throttle: bool,
    used_axes: dict[int, str],
) -> tuple[int, bool] | None:
    """Capture both directions of one stick; return (axis, reverse).

    Both directions must land on the same axis with opposite signs, and the
    axis must not already belong to another control.
    """
    for attempt in range(3):
        if attempt:
            print(f"{label}：上一次采集无效，两个方向重新各做一次")
        first_result = _sample_direction(pad, label, first, throttle)
        if first_result is None:
            return None
        second_result = _sample_direction(pad, label, second, throttle)
        if second_result is None:
            return None
        axis1, delta1 = first_result
        axis2, delta2 = second_result
        if axis1 != axis2:
            print(f"  {label}：两个方向检测到了不同轴（axis {axis1} / axis {axis2}），重试")
            continue
        if delta1 * delta2 >= 0:
            print(f"  {label}：两个方向没有形成正/负反向，重试")
            continue
        if axis1 in used_axes:
            print(
                f"  {label}：axis {axis1} 已经被「{used_axes[axis1]}」使用；"
                "请松开所有摇杆，只动这一项，重试"
            )
            continue
        used_axes[axis1] = label
        # The first direction is the low-PWM end (左/上仰/最低).
        reverse = delta1 > 0
        return axis1, reverse
    return None


def _detect_knob(pad, used_axes: dict[int, str]) -> tuple[int, bool] | None:
    """Mode knob: lowest detent, then sweep to the top and hold 3 s."""
    for attempt in range(3):
        suffix = "（上一次没有检测到，请重新做一次）" if attempt else ""
        _ask(f"\n模式旋钮 mode：把旋钮转到最低档（第 1 档），然后按 Enter{suffix}")
        print(f"现在把旋钮转到最高档（第 6 档），保持约 {SETUP_MODE_HOLD_SECONDS:.0f} 秒")
        found = _detect_axis_hold(
            pad,
            SETUP_WAIT_SECONDS,
            threshold=SETUP_KNOB_THRESHOLD,
            hold_seconds=SETUP_MODE_HOLD_SECONDS,
            exclude_axes=frozenset(used_axes),
        )
        if found is None:
            print(f"  没有检测到从最低档到最高档的移动，第 {attempt + 1}/3 次失败")
            continue
        axis, delta = found
        if axis in used_axes:
            print(
                f"  axis {axis} 已经是「{used_axes[axis]}」的轴；"
                "模式档位需要一个独立的旋钮轴，请换一个旋钮再试"
            )
            continue
        print(f"  -> 已检测到：axis {axis}（变化 {delta:+.2f}）")
        _ask("  按 Enter 确认并继续")
        used_axes[axis] = "模式旋钮 mode"
        return axis, delta < 0
    return None


def _detect_switch(
    pad, label: str, low_label: str = "LOW/关", high_label: str = "HIGH/开"
) -> tuple[int, bool] | None:
    """Two-position switch: baseline at low, then one button changes to high."""
    for attempt in range(3):
        _ask(f"\n{label}：把开关拨到「{low_label}」位置，然后按 Enter")
        _, low = pad.poll()
        print(f"现在把开关拨到「{high_label}」位置（等待最多 {SETUP_WAIT_SECONDS:.0f} 秒）")
        deadline = time.monotonic() + SETUP_WAIT_SECONDS
        next_report = time.monotonic() + 1.0
        detected: tuple[int, bool] | None = None
        while time.monotonic() < deadline:
            _, high = pad.poll()
            changed = [
                index
                for index, pressed in enumerate(high)
                if index < len(low) and bool(pressed) != bool(low[index])
            ]
            if len(changed) == 1:
                button = changed[0]
                print(f"\n  -> 已检测到：button {button}，「{high_label}」状态={bool(high[button])}")
                detected = (button, not bool(high[button]))
                break
            if len(changed) > 1:
                print(f"\n  多个按钮同时变化 {changed}；只拨动一个开关", end="")
            if time.monotonic() >= next_report:
                print(".", end="", flush=True)
                next_report += 1.0
            time.sleep(0.02)
        if detected is not None:
            _ask("  按 Enter 确认并继续")
            return detected
        print(f"\n  没有检测到开关变化，第 {attempt + 1}/3 次失败")
    return None


def _new_hid_data() -> dict:
    """Blank config written by the setup wizards; no default mapping."""
    return {
        "host": "127.0.0.1",
        "port": 5762,
        "rate_hz": 50,
        "axes": [],
        "buttons": [],
        "constants": {},
        "keyboard": {
            "enabled": True,
            "source": "auto",
            "foreground_only": True,
            "window_process": "X-Plane.exe",
            "axis_rate": 600,
            "throttle_rate": 600,
            "keys": {},
        },
    }


def _read_hid_data() -> dict:
    if not HID_CONFIG.is_file():
        return _new_hid_data()
    return json.loads(HID_CONFIG.read_text(encoding="utf-8"))


def build_joystick_config(
    data: dict,
    device_name: str,
    detected: list[tuple[int, int, str, bool]],
    knob: tuple[int, bool] | None,
    swc: tuple[int, bool] | None,
    swb: tuple[int, bool] | None,
    mix: tuple[int, bool, tuple[int, bool]] | None = None,
    centers: dict[int, float] | None = None,
    spans: dict[int, tuple[float, float]] | None = None,
) -> dict:
    """Merge wizard-detected joystick mappings into an existing config dict.

    ``detected`` holds (channel, axis, kind, reverse) for CH1-4.  Two CH8
    styles: ``knob`` is (axis, reverse) for the 6-position mode knob; or
    ``mix`` is (swa_axis, swa_reverse, mix_switch) which builds CH8 directly
    from SWA (raw tri axis) x a 2-position switch (raw button) via a combine
    rule, consuming no intermediate channels.  ``swc``/``swb`` are
    (button, inverted) for NAV WP / ARM; either may be None when the wizard
    skipped it (channel parked at 1000, no channel_map label).
    ``centers`` maps axis -> measured raw resting value (stick calibration).
    ``spans`` maps axis -> (lo, hi) measured raw travel extremes; the bridge
    maps them to 1000/2000 us so the physical stick throw uses the full range.
    """
    axis_of = {channel: axis for channel, axis, _kind, _reverse in detected}
    axes = []
    for channel, axis, kind, reverse in sorted(detected):
        entry = {
            "axis": axis,
            "channel": channel,
            "kind": kind,
            "trim": 1000 if kind == "unipolar" else 1500,
            "reverse": reverse,
            "deadband": 0.03,
            "expo": 0.0,
        }
        center = (centers or {}).get(axis, 0.0)
        if abs(center) > 0.005:
            entry["center"] = round(center, 4)
        span = (spans or {}).get(axis)
        if span is not None:
            entry["lo"], entry["hi"] = round(span[0], 4), round(span[1], 4)
        axes.append(entry)
    buttons = []
    constants: dict[int, int] = {}
    channel_map = {
        "1": f"Roll (axis{axis_of[1]})",
        "2": f"Pitch (axis{axis_of[2]})",
        "3": f"Throttle (axis{axis_of[3]})",
        "4": f"Yaw (axis{axis_of[4]})",
    }
    if mix is not None:
        swa_axis, swa_reverse, mixsw = mix
        data["combine"] = [
            {
                "channel": 8,
                "a_levels": 3,
                "b_levels": 2,
                "values": [1000, 1200, 1400, 1600, 1800, 2000],
                "a_axis": swa_axis,
                "a_reverse": swa_reverse,
                "b_button": mixsw[0],
                "b_inverted": mixsw[1],
            }
        ]
        channel_map["8"] = "6-position mode (SWA x 2-pos mix)"
    else:
        assert knob is not None
        axes.append(
            {
                "axis": knob[0],
                "channel": 8,
                "kind": "multi",
                "levels": 6,
                "values": [1000, 1200, 1400, 1600, 1800, 2000],
                "reverse": knob[1],
            }
        )
        data["combine"] = []
        channel_map["8"] = f"6-position mode (axis{knob[0]})"
    for channel, label, switch in ((5, "ARM", swb), (6, "NAV WP", swc)):
        if switch is None:
            # Skipped: leave the channel unassigned (no parked constant) so
            # the user can own it later via extras or the mapping editor.
            continue
        button, invert = switch
        buttons.append(
            {
                "button": button,
                "channel": channel,
                "low": 2000 if invert else 1000,
                "high": 1000 if invert else 2000,
                "toggle": False,
            }
        )
        channel_map[str(channel)] = f"{label} (button{button})"
    data["axes"] = axes
    data["buttons"] = buttons
    data["constants"] = constants
    data["notes"] = f"Calibrated with sitlctl setup joystick on Windows: {device_name}."
    data["channel_map"] = channel_map
    return data


def cmd_setup(no_write: bool = False, restart: bool = False) -> int:
    try:
        import hid2msp
    except Exception as exc:  # noqa: BLE001
        err(f"cannot import hid2msp: {exc}")
        return 1

    try:
        pad = hid2msp.Gamepad()
    except Exception as exc:  # noqa: BLE001
        err(f"no gamepad: {exc}")
        err("install pygame and connect a HID controller, or use keyboard mode")
        return 1

    print("=== 手柄通道设置向导 ===")
    print(f"设备：{pad.name}  轴数={pad.num_axes} 按钮数={pad.num_buttons}")
    print("每一步：按提示把控制器打到位并保持，检测到后按 Enter 确认。")
    print("Ctrl-C 取消，不会写入任何内容。\n")

    # (label, channel, kind, first direction, second direction, is throttle)
    # The first direction is always the low-PWM end; pitch-up is low on CH2,
    # which is what makes INAV command nose-up.
    sticks = [
        ("横滚 Roll", 1, "bipolar", "左", "右", False),
        ("俯仰 Pitch", 2, "bipolar", "上仰", "下俯", False),
        ("偏航 Yaw", 4, "bipolar", "左", "右", False),
        ("油门 Throttle", 3, "bipolar", "最低", "最高", True),
    ]

    detected: list[tuple[int, int, str, bool]] = []  # (channel, axis, kind, reverse)
    used_axes: dict[int, str] = {}
    try:
        _ask("开始前：把所有摇杆回中，然后按 Enter")
        for label, channel, kind, first, second, throttle in sticks:
            result = _capture_pair(pad, label, first, second, throttle, used_axes)
            if result is None:
                err(f"{label}：连续 3 次采集失败，中止")
                return 1
            axis, reverse = result
            detected.append((channel, axis, kind, reverse))
            print(f"  => {label}：axis {axis}，{'反向' if reverse else '正向'}")

        knob = _detect_knob(pad, used_axes)
        if knob is None:
            err("模式旋钮：连续 3 次检测失败，中止")
            return 1
        print(f"  => 模式旋钮：axis {knob[0]}，{'反向' if knob[1] else '正向'}")

        swc = _detect_switch(pad, "CH6 NAV WP")
        if swc is None:
            err("CH6 NAV WP：连续 3 次检测失败，中止")
            return 1

        for _attempt in range(3):
            swb = _detect_switch(pad, "CH5 解锁 ARM", low_label="上锁/未解锁", high_label="解锁")
            if swb is None:
                err("CH5 ARM：连续 3 次检测失败，中止")
                return 1
            if swb[0] == swc[0]:
                print(f"  CH6 NAV WP 和 ARM 都检测到 button {swb[0]}；请给 ARM 换一个开关")
                continue
            break
        else:
            err("CH5 ARM：连续 3 次与 CH6 NAV WP 使用同一个按钮，中止")
            return 1
    except KeyboardInterrupt:
        print("\n已取消，未写入任何内容")
        return 130

    axis_of = {channel: axis for channel, axis, _kind, _reverse in detected}
    data = build_joystick_config(_read_hid_data(), pad.name, detected, knob, swc, swb)

    print("\n=== 结果 ===")
    print(f"设备：{pad.name}  轴数={pad.num_axes} 按钮数={pad.num_buttons}")
    for channel, axis, kind, reverse in sorted(detected):
        print(f"CH{channel}     axis {axis}  {kind}，{'反向' if reverse else '正向'}")
    print(f"CH8     axis {knob[0]}  6 档模式，{'反向' if knob[1] else '正向'}")
    print(f"CH6     button {swc[0]}  NAV WP")
    print(f"CH5     button {swb[0]}  ARM")

    if no_write:
        print("\n--no-write: config\\hid2msp_inav.json not modified")
        pad.close()
        return 0

    backup = HID_CONFIG.with_suffix(".json.bak")
    try:
        if HID_CONFIG.is_file():
            shutil.copyfile(HID_CONFIG, backup)
        HID_CONFIG.write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    except OSError as exc:
        err(f"cannot write {HID_CONFIG}: {exc}")
        pad.close()
        return 1

    errors = validate_config(HID_CONFIG)
    print(f"\nwrote {display_path(HID_CONFIG)} (backup: {display_path(backup)})")
    if errors:
        for item in errors:
            err(item)
        pad.close()
        return 1

    pad.close()

    if restart:
        print("restarting bridge ...")
        stop_component("bridge")
        rc = start_bridge()
        if rc != 0:
            return rc
    print("next: .\\sitlctl.cmd restart bridge   (or rerun with --restart)")
    return 0


KEYBOARD_SETUP_STEPS = [
    ("roll_left", "Roll left"),
    ("roll_right", "Roll right"),
    ("pitch_up", "Pitch up (pull)"),
    ("pitch_down", "Pitch down (push)"),
    ("yaw_left", "Yaw left"),
    ("yaw_right", "Yaw right"),
    ("throttle_up", "Throttle up"),
    ("throttle_down", "Throttle down"),
    ("arm", "Arm / disarm"),
    ("mode_1", "Mode 1"),
    ("mode_2", "Mode 2"),
    ("mode_3", "Mode 3"),
    ("mode_4", "Mode 4"),
    ("mode_5", "Mode 5"),
    ("mode_6", "Mode 6"),
]


def _flush_console_input() -> None:
    """Drop key presses that went to the console while capture_combo() ran."""
    try:
        import msvcrt
    except ImportError:
        return
    try:
        while msvcrt.kbhit():
            msvcrt.getwch()
    except OSError:
        pass


def cmd_setup_keyboard(no_write: bool = False, restart: bool = False) -> int:
    try:
        data = _read_hid_data()
    except (OSError, ValueError) as exc:
        err(f"cannot read {display_path(HID_CONFIG)}: {exc}")
        return 1
    keyboard = data.get("keyboard")
    if keyboard is None:
        keyboard = {}
    if not isinstance(keyboard, dict):
        err("keyboard: must be an object")
        return 1

    keys: dict[str, str] = {}
    keys.update({str(k): str(v) for k, v in (keyboard.get("keys") or {}).items()})

    print("=== keyboard binding setup ===")
    print("For each action press the key you want. Combinations are supported:")
    print("hold Ctrl/Shift/Alt/Win, then press the main key.")
    print("A modifier on its own is valid too: press and release Shift or Ctrl.")
    print("Example: Ctrl+Shift+Space gives 'ctrl+shift+space'.")
    print("Press Enter to set, 's' to skip, 'q' to quit without writing.\n")

    used: dict[str, str] = {}
    for action, key in keys.items():
        try:
            used.setdefault(normalize_combo(key), action)
        except ValueError:
            pass

    try:
        for action, label in KEYBOARD_SETUP_STEPS:
            current = keys.get(action, "")
            print(f"{label:<20} current: {current}")
            answer = input("  Enter = set, s = skip, q = quit: ").strip().lower()
            if answer == "q":
                print("\ncancelled, nothing written")
                return 130
            if answer == "s":
                continue
            if action == "arm":
                print("  hint: a combo such as Ctrl+Shift+Space avoids accidental arming.")

            while True:
                captured = capture_combo(30.0)
                _flush_console_input()
                if captured is None:
                    err("  timeout, no key captured")
                    break
                try:
                    canonical = normalize_combo(captured)
                    resolve_combo(canonical)
                except ValueError as exc:
                    err(f"  {exc}")
                    continue

                previous_action = used.get(canonical)
                if previous_action and previous_action != action:
                    err(f"  {canonical} is already used by {previous_action}")
                    continue

                old = keys.get(action)
                if old and used.get(normalize_combo(old)) == action:
                    used.pop(normalize_combo(old), None)
                keys[action] = canonical
                used[canonical] = action
                print(f"  -> {canonical}")
                break
    except (EOFError, KeyboardInterrupt):
        print("\ncancelled, nothing written")
        return 130

    print("\n=== result ===")
    for action, label in KEYBOARD_SETUP_STEPS:
        print(f"{label:<20} {keys.get(action, '')}")

    missing = [action for action in REQUIRED_KEYBOARD_ACTIONS if action not in keys]
    if missing:
        err("keyboard config incomplete: " + ", ".join(missing))
        err("run the wizard again and set every action (or press s only if it already has a key)")
        return 1

    keyboard["keys"] = keys
    keyboard.setdefault("enabled", True)
    keyboard.setdefault("source", "auto")
    keyboard.setdefault("foreground_only", True)
    keyboard.setdefault("window_process", "X-Plane.exe")
    data["keyboard"] = keyboard

    if no_write:
        print("\n--no-write: config not written")
        return 0

    backup = HID_CONFIG.with_suffix(".json.bak")
    try:
        if HID_CONFIG.is_file():
            shutil.copyfile(HID_CONFIG, backup)
        HID_CONFIG.write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    except OSError as exc:
        err(f"cannot write {HID_CONFIG}: {exc}")
        return 1

    errors = validate_config(HID_CONFIG)
    print(f"\nwrote {display_path(HID_CONFIG)} (backup: {display_path(backup)})")
    if errors:
        for item in errors:
            err(item)
        return 1

    if restart:
        print("restarting bridge ...")
        stop_component("bridge")
        rc = start_bridge()
        if rc != 0:
            return rc
        return 0
    print("next: .\\sitlctl.cmd restart bridge   (or rerun with --restart)")
    return 0


# ---------------------------------------------------------------------------
# MSP capture session
# ---------------------------------------------------------------------------
def cmd_capture(seconds: float) -> int:
    """Run a throw-away SITL on ports 5860-5863 behind an MSP tap on 5761.

    The X-Plane plugin always connects to 5761; the tap forwards to SITL's
    UART2 on 5861 and logs every MSP frame, so plugin->SITL traffic can be
    inspected without admin rights or pcap drivers.
    """
    ensure_dirs()
    if component_running("sitl")[0] or component_running("bridge")[0]:
        err("stop the running stack first: .\\sitlctl.cmd stop")
        return 1
    for port in (5761, 5860, 5861, 5862, 5863):
        if port_open(port):
            err(f"port {port} is already in use; stop the old SITL/bridge first")
            return 1

    sitl = find_sitl()
    if sitl is None:
        err("SITL not found; install INAV Configurator or set HIDCTL_SITL")
        return 1

    capture_dir = LOGS / "capture"
    capture_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    msp_log = capture_dir / f"msp-{stamp}.log"
    sitl_log = capture_dir / f"sitl-{stamp}.log"
    bridge_log = capture_dir / f"bridge-{stamp}.log"

    sitl_handle = sitl_log.open("ab")
    bridge_handle = bridge_log.open("ab")
    processes: list[subprocess.Popen] = []
    try:
        sitl_proc = subprocess.Popen(
            [str(sitl), f"--path={EEPROM}", "--tcpbaseport=5860"],
            stdin=subprocess.DEVNULL,
            stdout=sitl_handle,
            stderr=subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW,
        )
        processes.append(sitl_proc)

        if not wait_ports((5860, 5861), 20.0, sitl_proc.pid):
            err("capture SITL did not open 5860/5861; see logs\\capture")
            return 1

        tap_proc = subprocess.Popen(
            [
                sys.executable,
                "-u",
                str(MSP_TAP),
                "--listen-port",
                "5761",
                "--target-port",
                "5861",
                "--log",
                str(msp_log),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
        processes.append(tap_proc)

        bridge_proc = subprocess.Popen(
            [
                sys.executable,
                "-u",
                str(BRIDGE),
                "--config",
                str(HID_CONFIG),
                "--port",
                "5862",
                "-v",
            ],
            stdin=subprocess.DEVNULL,
            stdout=bridge_handle,
            stderr=subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW,
        )
        processes.append(bridge_proc)

        print("capture session running:")
        print(f"  SITL   : 5860-5863 (eeprom {display_path(EEPROM)})")
        print(f"  tap    : 5761 -> 5861, MSP log {display_path(msp_log)}")
        print("  bridge : 5862")
        print("\nIn X-Plane: Plugins -> INAV HITL/SITL -> Connect to SITL -> 127.0.0.1:5761")
        print(f"Recording for {seconds:.0f} s; Ctrl-C stops early.\n")
        deadline = time.monotonic() + max(5.0, seconds)
        try:
            while time.monotonic() < deadline:
                time.sleep(0.5)
        except KeyboardInterrupt:
            print("\nstopping capture ...")
        return 0
    finally:
        for proc in reversed(processes):
            try:
                if proc.poll() is None:
                    _taskkill(proc.pid)
            except OSError:
                pass
        sitl_handle.close()
        bridge_handle.close()
        lines = 0
        try:
            lines = sum(1 for _ in msp_log.open("r", encoding="utf-8", errors="replace"))
        except OSError:
            pass
        print(f"MSP frames logged: {lines} lines -> {display_path(msp_log)}")
        audit(f"capture session msp={msp_log} lines={lines}")


# ---------------------------------------------------------------------------
# Doctor
# ---------------------------------------------------------------------------
def cmd_doctor() -> int:
    checks: list[tuple[str, bool, str]] = []

    sitl = find_sitl()
    checks.append(("SITL binary", sitl is not None, str(sitl) if sitl else "not found"))

    xp = xplane_info()
    checks.append(("X-Plane", xp["path"] is not None, _xplane_label(xp)))
    hitl = hitl_info(xp)
    checks.append(("HITL plugin", hitl["installed"], _hitl_label(hitl)))
    checks.append(("Python", sys.version_info >= (3, 10), sys.version.split()[0]))
    checks.append(("bridge script", BRIDGE.is_file(), str(BRIDGE)))

    keyboard_enabled = True
    keyboard_source = "auto"
    count = 0
    try:
        raw = json.loads(HID_CONFIG.read_text(encoding="utf-8"))
        keyboard_enabled = bool((raw.get("keyboard") or {}).get("enabled", True))
        keyboard_source = str((raw.get("keyboard") or {}).get("source", "auto")).lower()
    except Exception:
        pass

    try:
        os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
        import pygame  # type: ignore

        pygame.init()
        pygame.joystick.init()
        count = pygame.joystick.get_count()
        pygame.quit()
        if count > 0:
            checks.append(("pygame / HID", True, f"{count} joystick(s)"))
        elif keyboard_enabled and keyboard_source in ("auto", "keyboard"):
            checks.append(("pygame / HID", True, "0 joysticks; keyboard fallback"))
        else:
            checks.append(("pygame / HID", False, "0 joysticks and keyboard disabled/forced hid"))
    except Exception as exc:  # noqa: BLE001
        checks.append(("pygame / HID", False, str(exc)))

    keyboard_required = keyboard_enabled and (
        keyboard_source == "keyboard" or (keyboard_source == "auto" and count == 0)
    )
    if keyboard_required:
        checks.append(
            (
                "keyboard input",
                input_available(),
                "GetAsyncKeyState ready" if input_available() else "user32 unavailable",
            )
        )

    if not HID_CONFIG.is_file():
        checks.append(("HID config", False, "missing; run setup joystick / keyboard"))
    else:
        errors = validate_config(HID_CONFIG)
        checks.append(("HID config", not errors, f"{len(errors)} error(s)" if errors else "ok"))

    eeprom_ok = (
        EEPROM.is_file() and EEPROM.stat().st_size >= 8192 and EEPROM.stat().st_size % 4096 == 0
    )
    checks.append(
        (
            "eeprom",
            eeprom_ok,
            f"{EEPROM.stat().st_size} bytes" if EEPROM.is_file() else "missing",
        )
    )

    for port in PORTS:
        checks.append((f"port {port}", True, "open" if port_open(port) else "closed (ok if stopped)"))

    failed = False
    for name, ok, detail in checks:
        if not ok:
            failed = True
        print(f"{'PASS' if ok else 'FAIL':4}  {name:14}  {detail}")

    if errors:
        for item in errors:
            print(f"      - {item}")
    return 1 if failed else 0


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------
def _lock_owner_pid(lock: Path) -> int | None:
    try:
        first = lock.read_text(encoding="utf-8", errors="replace").splitlines()[0]
        return int(first.strip())
    except (OSError, ValueError, IndexError):
        return None


def acquire_lock() -> bool:
    ensure_dirs()
    lock = RUN / "sitlctl.lock"
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w") as fh:
                fh.write(f"{os.getpid()}\n{now()}\n")
            return True
        except FileExistsError:
            owner = _lock_owner_pid(lock)
            try:
                age = time.time() - lock.stat().st_mtime
            except OSError:
                age = 0

            # A closed terminal leaves the file behind but not the process.
            if owner == os.getpid() or (owner is not None and not pid_exists(owner)):
                try:
                    lock.unlink()
                    continue
                except OSError:
                    pass
            elif owner is None and age > 120:
                try:
                    lock.unlink()
                    continue
                except OSError:
                    pass

            detail = f" pid {owner}" if owner is not None else ""
            err(f"another sitlctl operation is in progress (run\\sitlctl.lock{detail})")
            return False


def cmd_dashboard(host: str, port: int) -> int:
    """Run the web dashboard server in the foreground."""
    server = ROOT / "dashboard" / "server.py"
    if not server.is_file():
        err(f"dashboard server not found: {server}")
        return 1
    print(f"dashboard: http://{host}:{port}/  (Ctrl-C to stop)")
    proc = subprocess.run(
        [sys.executable, str(server), "--host", host, "--port", str(port)],
        cwd=ROOT,
    )
    return proc.returncode


def cmd_unlock(force: bool = False) -> int:
    lock = RUN / "sitlctl.lock"
    if not lock.is_file():
        print("no lock file")
        return 0
    owner = _lock_owner_pid(lock)
    if owner is not None and owner != os.getpid() and pid_exists(owner) and not force:
        err(f"run\\sitlctl.lock is held by running sitlctl pid {owner}")
        err("wait for it to finish, or use: sitlctl.cmd unlock --force")
        return 1
    try:
        lock.unlink()
    except OSError as exc:
        err(f"cannot remove run\\sitlctl.lock: {exc}")
        return 1
    if owner is not None:
        print(f"removed run\\sitlctl.lock (owner pid {owner})")
    else:
        print("removed run\\sitlctl.lock")
    audit("unlock")
    return 0


def release_lock() -> None:
    try:
        (RUN / "sitlctl.lock").unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sitlctl",
        description="SITL Helper: manage INAV SITL and the HID-to-MSP bridge on Windows. X-Plane is external.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("start", "stop", "restart"):
        sp = sub.add_parser(name)
        sp.add_argument(
            "component",
            nargs="?",
            default="all",
            choices=("all", "sitl", "bridge"),
            help="component to manage (default: all)",
        )
        sp.add_argument(
            "-v",
            "--verbose",
            dest="verbose",
            action="store_true",
            default=True,
            help="print status/log paths (default)",
        )
        sp.add_argument(
            "-q",
            "--quiet",
            dest="verbose",
            action="store_false",
            help="suppress output",
        )
        if name == "start":
            sp.add_argument(
                "-f",
                "--follow",
                action="store_true",
                help="after starting, follow logs on stdout until Ctrl-C",
            )
        if name in ("start", "restart"):
            sp.add_argument(
                "--input",
                choices=("auto", "joystick", "keyboard"),
                default=None,
                help="input source: auto (default), joystick, or keyboard",
            )

    sp = sub.add_parser("status")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("logs")
    sp.add_argument(
        "component",
        nargs="?",
        default="all",
        choices=("all", "sitl", "bridge", "sitlctl"),
    )
    sp.add_argument("-f", "--follow", action="store_true")
    sp.add_argument("-n", "--lines", type=int, default=50)

    backup = sub.add_parser("backup")
    backup_sub = backup.add_subparsers(dest="backup_target", required=True)
    bp = backup_sub.add_parser("eeprom")
    bp.add_argument("--name", default=None)

    sub.add_parser("backups")

    restore = sub.add_parser("restore")
    restore_sub = restore.add_subparsers(dest="restore_target", required=True)
    rp = restore_sub.add_parser("eeprom")
    rp.add_argument("file")
    rp.add_argument("--yes", action="store_true")
    rp.add_argument("--no-start", action="store_true")
    rp.add_argument("--no-backup", action="store_true")

    reset = sub.add_parser("reset")
    reset_sub = reset.add_subparsers(dest="reset_target", required=True)
    ep = reset_sub.add_parser("eeprom")
    ep.add_argument("--yes", action="store_true")
    ep.add_argument("--no-backup", action="store_true")

    config = sub.add_parser("config")
    config_sub = config.add_subparsers(dest="config_command", required=True)
    config_sub.add_parser("check")
    config_sub.add_parser("show")
    config_load = config_sub.add_parser("load")
    config_load.add_argument("--file", default=None, help="CLI file (default config\\INAV_SITL_MINIMAL_NODEFAULTS.txt)")
    config_load.add_argument("--port", type=int, default=5760, help="SITL MSP port (default 5760)")
    config_load.add_argument("--no-save", action="store_true", help="send commands without save/reboot")

    sub.add_parser("doctor")

    setup = sub.add_parser("setup", help="guided setup: joystick channels or keyboard bindings")
    setup.add_argument(
        "target",
        nargs="?",
        choices=("joystick", "hid", "keyboard"),
        default="joystick",
        help="joystick/hid or keyboard (default: joystick)",
    )
    setup.add_argument("--no-write", action="store_true", help="show the result without writing the config")
    setup.add_argument("--restart", action="store_true", help="restart the bridge after writing")

    invert = sub.add_parser("invert", help="toggle reverse for one RC channel")
    invert.add_argument("channel", type=int, help="RC channel number (1-16)")
    invert.add_argument("--restart", action="store_true", help="restart the bridge after writing")

    capture = sub.add_parser(
        "capture", help="run SITL behind an MSP tap and log plugin traffic"
    )
    capture.add_argument("--seconds", type=float, default=180.0, help="capture duration (default 180)")

    sub.add_parser(
        "kill-strays",
        help="kill inav_SITL.exe / bridge processes not managed by this sitlctl",
    )

    unlock = sub.add_parser("unlock", help="remove a stale run\\sitlctl.lock")
    unlock.add_argument("--force", action="store_true", help="remove even if the owner process is still alive")

    sub.add_parser("version")

    dash = sub.add_parser("dashboard", help="launch the web dashboard (default http://127.0.0.1:7100)")
    dash.add_argument("--host", default="127.0.0.1")
    dash.add_argument("--port", type=int, default=7100)
    return parser


def main(argv: list[str] | None = None) -> int:
    # Encoding hygiene: on a console (cp936) keep the locale but never let an
    # unencodable character crash a command; on a pipe (dashboard captures
    # stdout as UTF-8) emit UTF-8 so Chinese survives the round trip.
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream.isatty():
                stream.reconfigure(errors="replace")
            else:
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    command = args.command
    audit("run " + " ".join(sys.argv))

    mutating = command in {
        "start",
        "stop",
        "restart",
        "backup",
        "restore",
        "reset",
        "setup",
        "invert",
        "kill-strays",
    } or (command == "config" and getattr(args, "config_command", None) == "load")
    if mutating and not acquire_lock():
        return 1
    try:
        if command == "start":
            return cmd_start(
                args.component,
                verbose=args.verbose,
                follow=args.follow,
                input_source=getattr(args, "input", None),
            )
        if command == "stop":
            return cmd_stop(args.component, verbose=args.verbose)
        if command == "restart":
            return cmd_restart(
                args.component,
                verbose=args.verbose,
                input_source=getattr(args, "input", None),
            )
        if command == "status":
            return cmd_status(args.json)
        if command == "logs":
            return cmd_logs(args.component, args.follow, args.lines)
        if command == "backup":
            if args.backup_target != "eeprom":
                return 2
            return cmd_backup(args.name)
        if command == "backups":
            return cmd_backups()
        if command == "restore":
            if args.restore_target != "eeprom":
                return 2
            return cmd_restore(args.file, args.yes, args.no_start, args.no_backup)
        if command == "reset":
            if args.reset_target != "eeprom":
                return 2
            return cmd_reset(args.no_backup, args.yes)
        if command == "config":
            if args.config_command == "load":
                return cmd_config_load(args.file, args.port, not args.no_save)
            return cmd_config_check() if args.config_command == "check" else cmd_config_show()
        if command == "doctor":
            return cmd_doctor()
        if command == "setup":
            if getattr(args, "target", "joystick") == "keyboard":
                return cmd_setup_keyboard(args.no_write, args.restart)
            return cmd_setup(args.no_write, args.restart)
        if command == "invert":
            return cmd_invert(args.channel, args.restart)
        if command == "capture":
            return cmd_capture(args.seconds)
        if command == "kill-strays":
            return cmd_kill_strays()
        if command == "unlock":
            return cmd_unlock(args.force)
        if command == "version":
            print(f"sitlctl {VERSION} (windows)")
            return 0
        if command == "dashboard":
            return cmd_dashboard(args.host, args.port)
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001
        err(str(exc))
        return 1
    finally:
        if mutating:
            release_lock()


if __name__ == "__main__":
    _exit_code = main()
    audit(f"exit rc={_exit_code}")
    raise SystemExit(_exit_code)
