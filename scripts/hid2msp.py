#!/usr/bin/env python3
"""
hid2msp.py - HID gamepad -> INAV SITL MSP RX bridge

Sends MSP_SET_RAW_RC (200) frames over TCP to an INAV SITL UART that is
configured as MSP.  INAV then treats the gamepad exactly like an MSP receiver.

Typical SITL setup:
    inav_SITL --path=plane.bin --tcpbaseport=5760
    # UART1 = 5760 (Configurator), UART2 = 5761 (HITL plugin),
    # UART3 = 5762 (this bridge, set to MSP in Configurator/CLI)

Run:
    python hid2msp.py --list
    python hid2msp.py --port 5762
    python hid2msp.py --port 5762 --test
    python hid2msp.py --port 5762 --once
    python hid2msp.py --keys

Input is selected by config/keyboard.source:
  auto      = gamepad if present, otherwise keyboard; if the gamepad
              disappears, fall back to the keyboard (if configured), else exit
  hid       = force gamepad; exit if it disappears
  keyboard  = force keyboard

pygame is only needed for gamepad mode; keyboard mode uses GetAsyncKeyState.
If a local ``.deps`` folder exists next to the repository, it is added to
``sys.path`` so pygame can live there without a global install.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import socket
import struct
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from sm001_hid import SM001Disconnected
from keyboard_input import (
    ExtraKeys,
    KeyboardConfig,
    KeyboardInput,
    monitor_keyboard,
)

_LOCAL_DEPS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".deps")
if os.path.isdir(_LOCAL_DEPS) and _LOCAL_DEPS not in sys.path:
    sys.path.insert(0, _LOCAL_DEPS)

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

MSP_SET_RAW_RC = 200
CHANNEL_COUNT = 16
PWM_MIN, PWM_MID, PWM_MAX = 1000, 1500, 2000


# ---------------------------------------------------------------------------
# MSP v1
# ---------------------------------------------------------------------------
def msp_v1_frame(command: int, payload: bytes = b"") -> bytes:
    body = bytes((len(payload), command)) + payload
    checksum = 0
    for byte in body:
        checksum ^= byte
    return b"$M<" + body + bytes((checksum,))


class MspLink:
    """Minimal MSP v1 client over TCP.  Only TX is needed for raw RC."""

    def __init__(self, host: str, port: int, timeout: float = 2.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock: Optional[socket.socket] = None
        self.last_error: Optional[str] = None

    def connect(self) -> bool:
        self.close()
        try:
            self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.sock.settimeout(self.timeout)
            self.last_error = None
            return True
        except OSError as exc:
            self.last_error = str(exc)
            self.sock = None
            return False

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def send_raw_rc(self, channels: Sequence[int]) -> bool:
        if self.sock is None:
            return False
        payload = struct.pack("<%dH" % len(channels), *channels)
        try:
            self.sock.sendall(msp_v1_frame(MSP_SET_RAW_RC, payload))
            return True
        except OSError as exc:
            self.last_error = str(exc)
            self.close()
            return False


# ---------------------------------------------------------------------------
# Channel mapping
# ---------------------------------------------------------------------------
@dataclass
class AxisMap:
    axis: int
    channel: int
    kind: str = "bipolar"          # bipolar/unipolar/tri/binary/multi
    reverse: bool = False
    trim: int = PWM_MID            # center for bipolar, low endpoint for unipolar
    deadband: float = 0.06
    expo: float = 0.0
    threshold: float = 0.0         # tri/binary switch center or threshold
    levels: int = 6                # multi: number of discrete positions
    values: List[int] = field(default_factory=list)  # multi: PWM values per position
    center: float = 0.0            # measured raw resting value (calibration)
    lo: float = -1.0               # measured raw travel extremes (bipolar/unipolar);
    hi: float = 1.0                # mapped to PWM_MIN/PWM_MAX per INAV convention
    name: str = ""                 # optional display label (dashboard)


@dataclass
class ButtonMap:
    button: int
    channel: int
    low: int = PWM_MIN
    high: int = PWM_MAX
    toggle: bool = True
    name: str = ""                 # optional display label (dashboard)


@dataclass
class Button3Map:
    """Three-position switch made from two buttons: up=high, down=low, neither=mid."""
    channel: int
    up: int = -1
    down: int = -1
    low: int = PWM_MIN
    mid: int = PWM_MID
    high: int = PWM_MAX


@dataclass
class CombineMap:
    """Derive a channel from two switches (e.g. 3-position SWA + 2-position SWC).

    Each side reads either an intermediate channel (a/b = channel number) or a
    raw input directly (a_axis/b_button), the latter leaving no footprint on
    other channels.
    """
    channel: int
    a: int = 0
    b: int = 0
    a_levels: int = 3
    b_levels: int = 2
    values: List[int] = field(default_factory=lambda: [1000, 1200, 1400, 1600, 1800, 2000])
    a_axis: Optional[int] = None
    a_reverse: bool = False
    b_button: Optional[int] = None
    b_inverted: bool = False


@dataclass
class ExtraKeyMap:
    """Named keyboard key bound to a spare channel; polled in every input mode."""
    name: str
    key: str
    channel: int
    low: int = PWM_MIN
    high: int = PWM_MAX
    toggle: bool = True


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 5762
    rate_hz: float = 50.0
    axes: List[AxisMap] = field(default_factory=list)
    buttons: List[ButtonMap] = field(default_factory=list)
    buttons3: List[Button3Map] = field(default_factory=list)
    combine: List[CombineMap] = field(default_factory=list)
    constants: Dict[int, int] = field(default_factory=dict)
    keyboard: KeyboardConfig = field(default_factory=KeyboardConfig)
    extras: List[ExtraKeyMap] = field(default_factory=list)


def default_config() -> Config:
    # No built-in HID/keyboard mapping: run `sitlctl setup joystick` / `setup keyboard`
    # once to generate config/hid2msp_inav.json for this machine.
    return Config()


def load_config(path: Optional[str]) -> Config:
    cfg = default_config()
    if not path:
        return cfg
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    cfg.host = data.get("host", cfg.host)
    cfg.port = int(data.get("port", cfg.port))
    cfg.rate_hz = float(data.get("rate_hz", cfg.rate_hz))
    if "axes" in data:
        cfg.axes = [AxisMap(**item) for item in data["axes"]]
    if "buttons" in data:
        cfg.buttons = [ButtonMap(**item) for item in data["buttons"]]
    if "buttons3" in data:
        cfg.buttons3 = [Button3Map(**item) for item in data["buttons3"]]
    if "combine" in data:
        cfg.combine = [CombineMap(**item) for item in data["combine"]]
    if "constants" in data:
        cfg.constants = {int(k): int(v) for k, v in data["constants"].items()}
    if "extras" in data:
        cfg.extras = [ExtraKeyMap(**item) for item in data["extras"]]
    if "keyboard" in data:
        raw = data.get("keyboard") or {}
        if not isinstance(raw, dict):
            raise ValueError("keyboard must be an object")
        source = str(raw.get("source", "auto")).lower()
        if source not in ("auto", "hid", "keyboard"):
            raise ValueError("keyboard.source must be auto, hid, or keyboard")
        keys = {}
        raw_keys = raw.get("keys") or {}
        if not isinstance(raw_keys, dict):
            raise ValueError("keyboard.keys must be an object")
        keys.update({str(k): str(v) for k, v in raw_keys.items()})
        cfg.keyboard = KeyboardConfig(
            enabled=bool(raw.get("enabled", True)),
            source=source,
            axis_rate=float(raw.get("axis_rate", 600.0)),
            throttle_rate=float(raw.get("throttle_rate", 600.0)),
            keys=keys,
            foreground_only=bool(raw.get("foreground_only", True)),
            window_process=str(raw.get("window_process", "X-Plane.exe")),
        )
    return cfg


def clamp_pwm(value: float) -> int:
    return int(max(PWM_MIN, min(PWM_MAX, round(value))))


def apply_deadband(value: float, deadband: float) -> float:
    if abs(value) <= deadband:
        return 0.0
    return math.copysign((abs(value) - deadband) / (1.0 - deadband), value)


def apply_expo(value: float, expo: float) -> float:
    # expo in [0, 1); positive expo softens the center.
    return (1.0 - expo) * value + expo * value * value * value


def axis_to_pwm(raw: float, mapping: AxisMap) -> int:
    if mapping.kind in ("bipolar", "unipolar"):
        # Piecewise rescale over the measured travel: lo -> -1, center -> 0,
        # hi -> +1, so the physical extremes land exactly on PWM_MIN/PWM_MAX.
        lo, hi = mapping.lo, mapping.hi
        if not lo < hi:
            lo, hi = -1.0, 1.0
        center = mapping.center if mapping.center else (lo + hi) / 2.0
        span = (hi - center) if raw >= center else (center - lo)
        raw = (raw - center) / max(0.05, span)
    elif mapping.center:
        # Two-sided rescale around the measured resting point so the stick
        # center maps exactly to trim while the endpoints stay at PWM_MIN/MAX.
        span = (1.0 - mapping.center) if raw >= mapping.center else (1.0 + mapping.center)
        raw = (raw - mapping.center) / max(0.05, span)
    value = -raw if mapping.reverse else raw
    value = max(-1.0, min(1.0, value))
    if mapping.kind == "unipolar":
        value = max(0.0, value)
        return clamp_pwm(mapping.trim + value * (PWM_MAX - mapping.trim))
    if mapping.kind == "tri":
        if value < mapping.threshold - 0.33:
            return PWM_MIN
        if value < mapping.threshold + 0.33:
            return PWM_MID
        return PWM_MAX
    if mapping.kind == "binary":
        return PWM_MAX if value >= mapping.threshold else PWM_MIN
    if mapping.kind == "multi":
        n = max(2, mapping.levels)
        idx = int(round((value + 1.0) * (n - 1) / 2.0))
        idx = max(0, min(n - 1, idx))
        if mapping.values and len(mapping.values) >= n:
            return clamp_pwm(mapping.values[idx])
        return clamp_pwm(PWM_MIN + idx * (PWM_MAX - PWM_MIN) / (n - 1))
    value = apply_deadband(value, mapping.deadband)
    value = apply_expo(value, mapping.expo)
    return clamp_pwm(mapping.trim + value * 500.0)


# ---------------------------------------------------------------------------
# Gamepad
# ---------------------------------------------------------------------------
class GamepadDisconnected(RuntimeError):
    """Raised when pygame/SDL reports that the active joystick is gone."""


def open_hid_device():
    """Open the RC input device: SDL gamepad first, SM001 native fallback.

    The FlySky SM001 in PhoenixRC mode uses a vendor HID page that SDL
    cannot see; it is served by the raw-report backend in sm001_hid.
    Returns a duck-typed Gamepad (name/num_axes/num_buttons/poll/close).
    """
    try:
        return Gamepad()
    except Exception as sdl_error:
        try:
            from sm001_hid import SM001Phoenix
            return SM001Phoenix()
        except ImportError:
            raise sdl_error
        except Exception as sm_error:
            raise RuntimeError(f"{sdl_error}; SM001 native: {sm_error}")


class Gamepad:
    def __init__(self) -> None:
        import pygame  # lazy import so --test works without pygame
        pygame.init()
        # A gamepad connected moments ago can need a second joystick
        # subsystem init before SDL lists it.
        found = False
        for _ in range(2):
            pygame.joystick.init()
            pygame.event.pump()
            pygame.event.get()
            if pygame.joystick.get_count() > 0:
                found = True
                break
            pygame.joystick.quit()
        if not found:
            raise RuntimeError("No joystick/gamepad detected by SDL2")
        self.pygame = pygame
        self.joy = pygame.joystick.Joystick(0)
        self.joy.init()
        self.name = self.joy.get_name()
        self.num_axes = self.joy.get_numaxes()
        self.num_buttons = self.joy.get_numbuttons()

    def poll(self) -> Tuple[List[float], List[int]]:
        try:
            self.pygame.event.pump()
            if self.pygame.joystick.get_count() == 0 or not self.joy.get_init():
                raise GamepadDisconnected("joystick no longer present")
            removed_event = getattr(self.pygame, "JOYDEVICEREMOVED", None)
            if removed_event is not None:
                for event in self.pygame.event.get():
                    if event.type == removed_event and event.instance_id == self.joy.get_instance_id():
                        raise GamepadDisconnected("joystick removed")
            axes = [self.joy.get_axis(i) for i in range(self.num_axes)]
            buttons = [self.joy.get_button(i) for i in range(self.num_buttons)]
            return axes, buttons
        except GamepadDisconnected:
            raise
        except Exception as exc:  # pygame.error, invalid joystick, SDL failure
            raise GamepadDisconnected(str(exc)) from exc

    def close(self) -> None:
        try:
            self.joy.quit()
            self.pygame.joystick.quit()
            self.pygame.quit()
        except Exception:
            pass


def list_gamepads() -> int:
    try:
        import pygame
    except ImportError:
        print("pygame is not installed.  Install it with:  python3 -m pip install pygame", file=sys.stderr)
        return 1
    pygame.init()
    pygame.joystick.init()
    count = pygame.joystick.get_count()
    print("joysticks:", count)
    for index in range(count):
        joy = pygame.joystick.Joystick(index)
        joy.init()
        print(f"  [{index}] {joy.get_name()}  axes={joy.get_numaxes()} buttons={joy.get_numbuttons()}")
    if count:
        joy = pygame.joystick.Joystick(0)
        joy.init()
        print("\nMove sticks/triggers; Ctrl-C to stop.")
        try:
            while True:
                pygame.event.pump()
                axes = [round(joy.get_axis(i), 3) for i in range(joy.get_numaxes())]
                buttons = [joy.get_button(i) for i in range(joy.get_numbuttons())]
                print("\raxes=" + str(axes) + " buttons=" + str(buttons), end="", flush=True)
                time.sleep(0.05)
        except KeyboardInterrupt:
            print()
    pygame.quit()
    return 0


def pwm_to_level(value: int, levels: int) -> int:
    if levels <= 1:
        return 0
    if levels == 2:
        return 1 if value >= PWM_MID else 0
    if levels == 3:
        if value < 1250:
            return 0
        if value < 1750:
            return 1
        return 2
    # generic evenly-spaced levels
    span = (PWM_MAX - PWM_MIN) / max(1, levels - 1)
    return max(0, min(levels - 1, int(round((value - PWM_MIN) / span))))


def build_channels(cfg: Config, axes: Sequence[float], buttons: Sequence[int],
                   toggles: Dict[int, bool], previous: Dict[int, bool]) -> List[int]:
    channels = [PWM_MID] * CHANNEL_COUNT
    channels[2] = PWM_MIN  # throttle low by default
    for mapping in cfg.axes:
        if mapping.axis < len(axes):
            channels[mapping.channel - 1] = axis_to_pwm(axes[mapping.axis], mapping)
    for mapping in cfg.buttons:
        if mapping.button >= len(buttons):
            continue
        pressed = bool(buttons[mapping.button])
        was_pressed = previous.get(mapping.button, False)
        if mapping.toggle:
            if pressed and not was_pressed:
                toggles[mapping.button] = not toggles.get(mapping.button, False)
            channels[mapping.channel - 1] = mapping.high if toggles.get(mapping.button, False) else mapping.low
        else:
            channels[mapping.channel - 1] = mapping.high if pressed else mapping.low
        previous[mapping.button] = pressed
    for mapping in cfg.buttons3:
        up = 0 <= mapping.up < len(buttons) and bool(buttons[mapping.up])
        down = 0 <= mapping.down < len(buttons) and bool(buttons[mapping.down])
        channels[mapping.channel - 1] = mapping.high if up else (mapping.low if down else mapping.mid)
    for mapping in cfg.combine:
        if mapping.a_axis is not None:
            if mapping.a_axis >= len(axes):
                continue
            raw = -axes[mapping.a_axis] if mapping.a_reverse else axes[mapping.a_axis]
            a_level = min(mapping.a_levels - 1,
                          max(0, int((raw + 1.0) / (2.0 / mapping.a_levels))))
        else:
            a_level = pwm_to_level(channels[mapping.a - 1], mapping.a_levels)
        if mapping.b_button is not None:
            if mapping.b_button >= len(buttons):
                continue
            b_level = int(bool(buttons[mapping.b_button]) != mapping.b_inverted)
        else:
            b_level = pwm_to_level(channels[mapping.b - 1], mapping.b_levels)
        # b is the coarse digit: with a=SWA(3) x b=2-pos the values index
        # runs SWA-through-its-detents first, so SWA sweeps modes 1-2-3 with
        # the 2-pos switch low and 4-5-6 with it high.
        index = b_level * mapping.a_levels + a_level
        if 0 <= index < len(mapping.values):
            channels[mapping.channel - 1] = mapping.values[index]
    for channel, value in cfg.constants.items():
        if 1 <= channel <= CHANNEL_COUNT:
            channels[channel - 1] = value
    return channels


def synthetic_channels(t: float) -> List[int]:
    channels = [PWM_MID] * CHANNEL_COUNT
    channels[0] = clamp_pwm(PWM_MID + 400 * math.sin(t * 0.7))       # roll
    channels[1] = clamp_pwm(PWM_MID + 300 * math.sin(t * 0.5))       # pitch
    channels[2] = clamp_pwm(PWM_MID + 400 * math.sin(t * 0.3))       # throttle
    channels[3] = clamp_pwm(PWM_MID + 400 * math.sin(t * 0.9))       # yaw
    channels[4] = PWM_MIN                                            # disarmed
    return channels


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
SHM_NAME = "SITLHelperBridgeState"
SHM_VERSION = 3
SHM_SIZE = 256
SHM_SOURCE_IDS = {None: 0, "joystick": 1, "keyboard": 2}
SHM_MODE_IDS = {None: 255, "auto": 0, "hid": 1, "keyboard": 2}


class StateWriter:
    """Publish the current RC state for external observers (the dashboard).

    Every call lands in a named shared-memory segment (seqlock-guarded,
    microsecond cost, no I/O); the JSON file is only a throttled fallback
    for older readers and debugging.
    """

    def __init__(self, path: Path, interval: float = 0.2) -> None:
        self.path = path
        self.interval = interval
        self._last = 0.0
        self._seq = 0
        self._shm = None
        try:
            import mmap

            self._shm = mmap.mmap(-1, SHM_SIZE, tagname=SHM_NAME)
            self._shm[0:8] = b"HIDC" + struct.pack("<I", SHM_VERSION)
        except OSError:
            self._shm = None

    def _write_shm(
        self,
        channels: Optional[Sequence[int]],
        source: Optional[str],
        device: Optional[str],
        sending: bool,
        rate_hz: float,
        input_mode: Optional[str],
        raw: Optional[Tuple[Sequence[float], Sequence[int]]] = None,
    ) -> None:
        # seqlock: odd sequence while writing, even when the record is whole.
        self._seq += 1
        self._shm[8:16] = struct.pack("<Q", self._seq)
        chans = [int(v) for v in channels] if channels is not None else [0] * 16
        dev = (device or "").encode("utf-8", "replace")[:63]
        if raw is not None:
            axes_raw = list(raw[0])[:12]
            buttons_raw = [1 if b else 0 for b in list(raw[1])[:16]]
        else:
            axes_raw, buttons_raw = [], []
        axes_raw += [0.0] * (12 - len(axes_raw))
        buttons_raw += [0] * (16 - len(buttons_raw))
        axes_i16 = [int(max(-1.0, min(1.0, float(v))) * 32767) for v in axes_raw]
        self._shm[16:168] = struct.pack(
            "<dBBBBf16H64s12h16B",
            time.time(),
            1 if sending else 0,
            SHM_SOURCE_IDS.get(source, 0),
            SHM_MODE_IDS.get(input_mode, 255),
            0,
            float(rate_hz),
            *chans,
            dev,
            *axes_i16,
            *buttons_raw,
        )
        self._seq += 1
        self._shm[168:176] = struct.pack("<Q", self._seq)
        self._shm[8:16] = struct.pack("<Q", self._seq)  # rest state: seq1 == seq2 (even)

    def update(
        self,
        channels: Optional[Sequence[int]],
        source: Optional[str],
        device: Optional[str],
        sending: bool,
        rate_hz: float,
        input_mode: Optional[str] = None,
        force: bool = False,
        raw: Optional[Tuple[Sequence[float], Sequence[int]]] = None,
    ) -> None:
        if self._shm is not None:
            try:
                self._write_shm(channels, source, device, sending, rate_hz, input_mode, raw)
            except OSError:
                self._shm = None
        now = time.monotonic()
        if not force and now - self._last < self.interval:
            return
        self._last = now
        payload = {
            "ts": time.time(),
            "sending": sending,
            "source": source,
            "device": device,
            "input_mode": input_mode,
            "rate_hz": rate_hz,
            "channels": [int(v) for v in channels] if channels is not None else None,
        }
        try:
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            # Readers (dashboard polling) can hold the destination open;
            # os.replace then fails with PermissionError, so retry briefly.
            for _ in range(4):
                try:
                    os.replace(tmp, self.path)
                    break
                except PermissionError:
                    time.sleep(0.003)
        except OSError:
            pass


def run(cfg: Config, test: bool, once: bool, verbose: bool,
        state_file: Optional[str] = None,
        command_file: Optional[str] = None) -> int:
    link = MspLink(cfg.host, cfg.port)
    if not link.connect():
        if once:
            print(f"cannot connect to {cfg.host}:{cfg.port}: {link.last_error}", file=sys.stderr)
            return 2
        print(
            f"cannot connect to {cfg.host}:{cfg.port}: {link.last_error}; "
            "retrying (Ctrl-C to stop)",
            file=sys.stderr,
            flush=True,
        )
        while not link.connect():
            time.sleep(1.0)
        print(f"connected to {cfg.host}:{cfg.port}", flush=True)

    gamepad: Optional[Gamepad] = None
    keyboard: Optional[KeyboardInput] = None
    if not test:
        source = cfg.keyboard.source if cfg.keyboard.enabled else "hid"
        if source == "auto":
            try:
                gamepad = open_hid_device()
                print(f"gamepad: {gamepad.name}  axes={gamepad.num_axes} buttons={gamepad.num_buttons}")
            except Exception as gamepad_error:
                gamepad = None
                try:
                    keyboard = KeyboardInput(cfg.keyboard)
                    print("keyboard: enabled (no gamepad detected)")
                except Exception as keyboard_error:
                    print(f"gamepad error: {gamepad_error}", file=sys.stderr)
                    print(f"keyboard error: {keyboard_error}", file=sys.stderr)
                    print(
                        "no input available; RC paused, waiting for joystick",
                        file=sys.stderr,
                        flush=True,
                    )
        elif source == "keyboard":
            try:
                keyboard = KeyboardInput(cfg.keyboard)
                print("keyboard: enabled")
            except Exception as exc:
                print(f"keyboard error: {exc}", file=sys.stderr)
                link.close()
                return 2
        elif source == "hid":
            try:
                gamepad = open_hid_device()
                print(f"gamepad: {gamepad.name}  axes={gamepad.num_axes} buttons={gamepad.num_buttons}")
            except Exception as exc:
                print(
                    f"gamepad error: {exc}; RC paused, waiting for joystick",
                    file=sys.stderr,
                    flush=True,
                )
        else:
            print(f"invalid keyboard source: {source}", file=sys.stderr)
            link.close()
            return 2

    if gamepad is not None and not (cfg.axes or cfg.buttons or cfg.buttons3 or cfg.combine):
        print(
            "no HID mapping configured; run: .\\sitlctl.cmd setup joystick",
            file=sys.stderr,
        )
        link.close()
        return 2

    # Input mode: "auto" (prefer joystick, keyboard fallback, resume),
    # "hid" (joystick only) or "keyboard". The startup selection above
    # establishes the initial objects; the mode can be changed at runtime
    # via the command file.
    mode = "auto" if test else source
    cmd_path = Path(command_file) if command_file else None

    # Named extra keys (e.g. 'p' -> "WP 模式" on CH6) overlay spare channels
    # in every input mode, joystick included.
    extra_keys: Optional[ExtraKeys] = None
    if cfg.extras and cfg.keyboard.enabled and not test:
        try:
            extra_keys = ExtraKeys(
                [
                    {
                        "name": e.name, "key": e.key, "channel": e.channel,
                        "low": e.low, "high": e.high, "toggle": e.toggle,
                    }
                    for e in cfg.extras
                ],
                foreground_only=cfg.keyboard.foreground_only,
                window_process=cfg.keyboard.window_process,
            )
            print(
                "extra keys: " + ", ".join(f"{e.name} ({e.key}->CH{e.channel})" for e in cfg.extras),
                flush=True,
            )
        except Exception as exc:
            print(f"extra keys error: {exc}", file=sys.stderr, flush=True)

    period = 1.0 / max(1.0, cfg.rate_hz)
    toggles: Dict[int, bool] = {}
    previous_buttons: Dict[int, bool] = {}
    next_tx = time.monotonic()
    next_log = next_tx + 1.0
    started = time.monotonic()
    last_channels: Optional[List[int]] = None
    next_gamepad_probe = time.monotonic() + 2.0
    next_cmd_check = time.monotonic()
    writer = StateWriter(Path(state_file)) if state_file else None

    def publish(channels: Optional[Sequence[int]], sending: bool,
                force: bool = False,
                raw: Optional[Tuple[Sequence[float], Sequence[int]]] = None) -> None:
        if writer is None:
            return
        active_source = (
            "joystick" if gamepad is not None
            else "keyboard" if keyboard is not None
            else None
        )
        device = gamepad.name if gamepad is not None else None
        writer.update(channels, active_source, device, sending, cfg.rate_hz,
                      input_mode=mode, force=force, raw=raw)

    def try_gamepad():
        try:
            return open_hid_device()
        except Exception:
            return None

    def try_keyboard() -> Optional[KeyboardInput]:
        try:
            kb = KeyboardInput(cfg.keyboard)
            if last_channels is not None:
                kb.restore_channels(last_channels)
            return kb
        except Exception as exc:
            print(f"keyboard error: {exc}", file=sys.stderr, flush=True)
            return None

    def grab_gamepad() -> bool:
        """Attach a gamepad if one is present; resets transient state."""
        nonlocal gamepad
        candidate = try_gamepad()
        if candidate is None:
            return False
        gamepad = candidate
        toggles.clear()
        previous_buttons.clear()
        return True

    def apply_mode(new_mode: str) -> None:
        """Hot-switch the input mode without restarting the bridge."""
        nonlocal mode, gamepad, keyboard
        if new_mode == mode or test:
            return
        old = mode
        mode = new_mode
        if mode == "keyboard":
            if gamepad is not None:
                gamepad.close()
                gamepad = None
            if keyboard is None:
                keyboard = try_keyboard()
        elif mode == "hid":
            if keyboard is not None:
                keyboard.close()
                keyboard = None
            if gamepad is None:
                grab_gamepad()
        else:  # auto: prefer joystick, keep keyboard as fallback
            if gamepad is None and grab_gamepad() and keyboard is not None:
                keyboard.close()
                keyboard = None
            if gamepad is None and keyboard is None and cfg.keyboard.enabled:
                keyboard = try_keyboard()
        active = (
            "joystick" if gamepad is not None
            else "keyboard" if keyboard is not None
            else "none (RC paused)"
        )
        print(f"input mode: {old} -> {mode}; active source: {active}", flush=True)
        publish(last_channels, active != "none (RC paused)", force=True)

    # Seed the dedup with any token already sitting in the command file:
    # a swap request written before the bridge started (or before a restart)
    # is stale and must not fire again on the first poll.
    last_swap_token: Optional[str] = None
    if cmd_path is not None:
        try:
            stale = json.loads(cmd_path.read_text(encoding="utf-8"))
            if isinstance(stale, dict) and stale.get("swap_2pos"):
                last_swap_token = str(stale["swap_2pos"])
        except (OSError, ValueError):
            pass

    def poll_command_file() -> None:
        """Read runtime requests (input mode, lane swap) from the command file."""
        nonlocal last_swap_token
        if cmd_path is None:
            return
        try:
            raw = cmd_path.read_text(encoding="utf-8").strip()
        except OSError:
            return
        try:
            payload = json.loads(raw) if raw.startswith("{") else {}
        except ValueError:
            return
        desired = payload.get("input") if payload else raw
        desired = {"joystick": "hid"}.get(desired, desired)
        if desired in ("auto", "hid", "keyboard"):
            apply_mode(desired)
        # One-shot lane swap for the SM001 interleaved 2-pos switches; the
        # timestamped token makes each dashboard click apply exactly once.
        token = payload.get("swap_2pos") if payload else None
        if token and token != last_swap_token:
            last_swap_token = token
            request_swap = getattr(gamepad, "request_swap", None)
            if callable(request_swap):
                request_swap()
                print("2-pos switch lanes swapped on request", flush=True)
            else:
                print("swap_2pos ignored: active device has no swappable lanes",
                      file=sys.stderr, flush=True)

    try:
        while True:
            now = time.monotonic()
            if now >= next_cmd_check:
                next_cmd_check = now + 0.5
                poll_command_file()
            if test:
                channels = synthetic_channels(now - started)
            elif gamepad is not None:
                try:
                    axes, buttons = gamepad.poll()
                except (GamepadDisconnected, SM001Disconnected) as exc:
                    print(f"gamepad disconnected: {exc}", file=sys.stderr, flush=True)
                    gamepad.close()
                    gamepad = None
                    next_gamepad_probe = now + 2.0
                    if mode == "auto" and cfg.keyboard.enabled and keyboard is None:
                        keyboard = try_keyboard()
                        if keyboard is not None:
                            print(
                                "keyboard: enabled (joystick fallback)",
                                flush=True,
                            )
                            continue
                    print(
                        "joystick lost; RC paused (SITL should enter failsafe); "
                        "waiting for reconnect",
                        file=sys.stderr,
                        flush=True,
                    )
                    publish(None, False)
                    continue
                channels = build_channels(cfg, axes, buttons, toggles, previous_buttons)
            elif keyboard is not None:
                channels = keyboard.poll()
                if mode == "auto" and now >= next_gamepad_probe:
                    next_gamepad_probe = now + 2.0
                    if grab_gamepad():
                        keyboard.close()
                        keyboard = None
                        print("gamepad reconnected; RC control restored", flush=True)
                        continue
            else:
                # Nothing to read from: stay alive, send nothing, let SITL
                # fail safe, and keep probing for the source the mode wants.
                publish(None, False)
                if now >= next_gamepad_probe:
                    next_gamepad_probe = now + 2.0
                    if mode == "keyboard":
                        keyboard = try_keyboard()
                        if keyboard is not None:
                            print("keyboard: enabled", flush=True)
                            continue
                    elif grab_gamepad():
                        print("gamepad reconnected; RC control restored", flush=True)
                        continue
                time.sleep(0.2)
                continue

            if extra_keys is not None:
                extra_keys.apply(channels)
            last_channels = channels
            publish(channels, True,
                    raw=(axes, buttons) if gamepad is not None else None)
            if not link.send_raw_rc(channels):
                print(f"send failed: {link.last_error}; reconnecting...", file=sys.stderr)
                time.sleep(0.5)
                if not link.connect():
                    print(f"reconnect failed: {link.last_error}", file=sys.stderr)
                    time.sleep(0.5)
                    continue

            if verbose and now >= next_log:
                print("ch=" + " ".join(str(v) for v in channels[:8]))
                next_log = now + 1.0
            if once:
                return 0

            next_tx += period
            sleep_for = next_tx - time.monotonic()
            if sleep_for > 0:
                time.sleep(sleep_for)
            else:
                next_tx = time.monotonic()
    except KeyboardInterrupt:
        return 0
    finally:
        if writer is not None:
            writer.update(None, None, None, False, cfg.rate_hz,
                          input_mode=mode, force=True)
        link.close()
        if gamepad is not None:
            gamepad.close()
        if keyboard is not None:
            keyboard.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="HID gamepad -> INAV SITL MSP RX bridge")
    parser.add_argument("--host", default=None, help="SITL host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="SITL TCP port for the MSP UART (default 5762)")
    parser.add_argument("--config", help="JSON mapping file")
    parser.add_argument("--rate", type=float, default=None, help="RC frame rate in Hz (default 50)")
    parser.add_argument("--list", action="store_true", help="list gamepads and live axes/buttons")
    parser.add_argument("--keys", action="store_true", help="list keyboard-derived channels (no gamepad)")
    parser.add_argument("--source", choices=("auto", "hid", "keyboard"), default=None, help="override keyboard.source")
    parser.add_argument(
        "--input",
        choices=("auto", "joystick", "keyboard"),
        default=None,
        help="input mode (joystick is the user-facing name for source=hid)",
    )
    parser.add_argument("--test", action="store_true", help="send synthetic channel sweeps (no gamepad)")
    parser.add_argument("--once", action="store_true", help="send one frame and exit")
    parser.add_argument("-v", "--verbose", action="store_true", help="print channels once per second")
    parser.add_argument("--state-file", default=None,
                        help="atomically write current RC state as JSON to this path")
    parser.add_argument("--command-file", default=None,
                        help="poll this JSON file for runtime input-mode switches")
    args = parser.parse_args(argv)

    if args.list:
        return list_gamepads()

    try:
        cfg = load_config(args.config)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port
    if args.rate:
        cfg.rate_hz = args.rate
    if args.input:
        args.source = "hid" if args.input == "joystick" else args.input
    if args.source:
        cfg.keyboard.enabled = True
        cfg.keyboard.source = args.source
    if args.keys:
        return monitor_keyboard(cfg.keyboard)

    return run(cfg, test=args.test, once=args.once, verbose=args.verbose,
               state_file=args.state_file, command_file=args.command_file)


if __name__ == "__main__":
    raise SystemExit(main())
