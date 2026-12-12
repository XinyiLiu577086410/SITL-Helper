#!/usr/bin/env python3
"""Guided mapping-setup sessions driven by the dashboard UI.

One global session at a time.  The joystick wizard runs a background thread
that polls the gamepad at ~50 Hz and walks a step machine; the UI polls the
session state and drives it with ready/retry/cancel ops.  The keyboard
wizard captures bindings with the same global Win32 capture used by the CLI
wizard, so names always match ``keyboard_input`` validation.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import sitlctl  # noqa: E402  (puts scripts/ and .deps/ on sys.path)

from bridge_shm import read_shared_channels  # noqa: E402
from keyboard_input import (  # noqa: E402
    KEYBOARD_ACTIONS,
    REQUIRED_KEYBOARD_ACTIONS,
    capture_combo,
    normalize_combo,
    resolve_combo,
)


def _read_raw() -> dict | None:
    """Latest raw gamepad frame relayed by the bridge; None when unavailable."""
    data = read_shared_channels()
    if data is None or data["source"] != "joystick":
        return None
    if time.time() - data["ts"] > 1.5:
        return None
    if not data["raw_axes"] and not data["raw_buttons"]:
        return None  # bridge too old to relay raw data
    return data

SETUP_WAIT_SECONDS = 10.0
SETUP_HOLD_SECONDS = 3.0
SETUP_MODE_HOLD_SECONDS = 3.0
SETUP_AXIS_THRESHOLD = 0.7
SETUP_KNOB_THRESHOLD = 0.8
RELEASE_DELTA = 0.25
RELEASE_WAIT_SECONDS = 5.0
NEUTRAL_SETTLE_SECONDS = 3.0
SWA_MID_MAX = 0.45
SWA_MID_HOLD_SECONDS = 1.0
TELEMETRY_FLOOR = 0.15

# (step id, label, channel, kind, first direction, second direction, throttle)
STICK_SPECS = [
    ("roll", "横滚 Roll", 1, "bipolar", "左", "右", False),
    ("pitch", "俯仰 Pitch", 2, "bipolar", "上仰", "下俯", False),
    ("yaw", "偏航 Yaw", 4, "bipolar", "左", "右", False),
    ("throttle", "油门 Throttle", 3, "bipolar", "最低", "最高", True),
]

JOY_STEP_TITLES = {
    "center": "摇杆回中",
    "knob": "模式旋钮",
    "swa": "三档开关 SWA",
    "mixsw": "混控两档开关",
    "swb": "CH5 解锁 ARM 开关",
    "extras": "附加映射（可选）",
    "done": "完成",
}

# Steps whose result feeds used_axes (axis-conflict checks).
_AXIS_RESULT_LABELS = {"knob": "模式旋钮", "swa": "三档开关 SWA"}
# Button-detect steps and their display labels (collision checks).
_BUTTON_STEP_LABELS = {"mixsw": "混控两档开关", "swb": "ARM"}
PREPARE_STEPS = ("knob", "swa", "mixsw", "swb")

# Channels the joystick wizard always owns; extras must avoid these.
_WIZARD_OWNED_CHANNELS = (1, 2, 3, 4, 5, 8)

KEY_ACTION_LABELS = {
    "roll_left": "横滚 左", "roll_right": "横滚 右",
    "pitch_up": "俯仰 上仰", "pitch_down": "俯仰 下俯",
    "yaw_left": "偏航 左", "yaw_right": "偏航 右",
    "throttle_up": "油门 增加", "throttle_down": "油门 减少",
    "arm": "解锁 / 上锁", "nav_wp": "NAV WP 开关",
    "mode_1": "模式 1", "mode_2": "模式 2", "mode_3": "模式 3",
    "mode_4": "模式 4", "mode_5": "模式 5", "mode_6": "模式 6",
}


class _AxisHoldDetector:
    """Incrementally detect an axis that crosses ``threshold`` and holds."""

    def __init__(self, baseline, threshold, hold_seconds, exclude=frozenset()):
        self.baseline = list(baseline)
        self.threshold = threshold
        self.hold_seconds = hold_seconds
        self.exclude = exclude
        self.deadline = time.monotonic() + SETUP_WAIT_SECONDS
        self.candidate_axis = None
        self.candidate_sign = 0
        self.hold_start = None
        self.best_axis = None
        self.best_delta = 0.0

    def update(self, axes):
        """Return (axis, delta) once held, None while still waiting."""
        if len(axes) != len(self.baseline):
            return None
        deltas = [axes[i] - self.baseline[i] for i in range(len(axes))]
        candidates = [i for i in range(len(deltas)) if i not in self.exclude]
        if not candidates:
            return None
        axis = max(candidates, key=lambda i: abs(deltas[i]))
        delta = deltas[axis]
        self.best_axis, self.best_delta = axis, delta
        now = time.monotonic()
        if abs(delta) >= self.threshold:
            sign = 1 if delta > 0 else -1
            if axis != self.candidate_axis or sign != self.candidate_sign:
                self.candidate_axis, self.candidate_sign, self.hold_start = axis, sign, now
            elif self.hold_start is not None and now - self.hold_start >= self.hold_seconds:
                return axis, delta
        else:
            self.candidate_axis = None
            self.hold_start = None
        return None

    @property
    def expired(self) -> bool:
        return time.monotonic() >= self.deadline


class JoystickWizard:
    kind = "joystick"

    def __init__(self, ch8_mode: str = "knob"):
        self.error = ""
        self.ch8_mode = "mix" if ch8_mode == "mix" else "knob"
        frame = _read_raw()
        if frame is None:
            self.ok = False
            self.error = (
                "桥没有手柄数据：请确认桥在运行、输入源为 auto/手柄，且手柄已插入"
            )
            return
        self.ok = True
        self.device_name = frame["device"] or "手柄"
        self._axes: list[float] = list(frame["raw_axes"])
        self._buttons: list[int] = list(frame["raw_buttons"])
        self._data_lost = False
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.used_axes: dict[int, str] = {}
        self.results: dict[str, dict] = {}
        self.steps = ["center"]
        for spec_id, label, *_rest in STICK_SPECS:
            self.steps.append(spec_id)
        if self.ch8_mode == "mix":
            self.steps += ["swa", "mixsw", "swb", "extras", "done"]
        else:
            self.steps += ["knob", "swb", "extras", "done"]
        self.step_index = 0
        self.phase = "prepare"  # prepare | detect | release | done | failed
        self.direction = 0  # 0 = first, 1 = second (stick steps)
        self.pair: list[tuple[int, float]] = []
        self.attempts = 0
        self.message = "把所有摇杆回中，然后点击「准备好了」"
        self.baseline_axes: list[float] = []
        self.baseline_buttons: list[bool] = []
        self.center_axes: list[float] = []
        # Running per-axis travel extremes observed over the whole session;
        # the stick steps sweep each axis to both ends, so by save time these
        # bracket the physical throw and become the lo/hi calibration.
        self._axis_lo: list[float] = list(self._axes)
        self._axis_hi: list[float] = list(self._axes)
        self.detector: _AxisHoldDetector | None = None
        self.multi_warn = ""
        self.release_until = 0.0
        self._settle_start: float | None = None
        self._settle_samples: list[float] = []
        self._pending_neutral: float | None = None
        self._swa_mid_start: float | None = None
        self._swa_mid_until = 0.0
        self.telemetry = {"axis": None, "delta": 0.0, "buttons": [], "axes": []}
        # Custom named bindings managed on the final "extras" step.  Each
        # entry: {kind: "key"|"button", name, channel, key?|button?, inverted?}.
        # Pre-existing entries from the config file are loaded so a wizard
        # re-run edits them instead of silently dropping them.
        self.extras: list[dict] = []
        self.extras_capturing: dict | None = None
        self.extra_error = ""
        self._load_existing_extras()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _load_existing_extras(self) -> None:
        try:
            data = json.loads(sitlctl.HID_CONFIG.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for item in data.get("extras", []) or []:
            try:
                self.extras.append({
                    "kind": "key",
                    "name": str(item["name"]),
                    "channel": int(item["channel"]),
                    "key": str(item["key"]),
                })
            except (KeyError, TypeError, ValueError):
                continue
        owned = set(_WIZARD_OWNED_CHANNELS) | {e["channel"] for e in self.extras}
        for item in data.get("buttons", []) or []:
            try:
                channel = int(item["channel"])
                button = int(item["button"])
            except (KeyError, TypeError, ValueError):
                continue
            if not str(item.get("name", "")).strip() or channel in owned:
                continue
            self.extras.append({
                "kind": "button",
                "name": str(item["name"]),
                "channel": channel,
                "button": button,
                "inverted": int(item.get("low", 1000)) > int(item.get("high", 2000)),
            })

    # ------------------------------------------------------------- ops
    def op(self, action: str, target: str | None = None,
           payload: dict | None = None) -> tuple[bool, str]:
        if not self.ok:
            return False, self.error
        payload = payload or {}
        with self.lock:
            if action == "cancel":
                self.stop_event.set()
                return True, ""
            if action == "ready" and self.phase == "prepare":
                self._enter_detect_locked()
                return True, ""
            if action == "ready" and self.phase == "extras":
                if self.extras_capturing is not None:
                    return False, "正在采集，请完成或等待超时"
                self._advance_locked()
                return True, ""
            if action == "restart":
                self._goto_locked(0)
                return True, ""
            if action == "goto" and target in self.steps and target != "done":
                self._goto_locked(self.steps.index(target))
                return True, ""
            if (
                action == "retry"
                and self.phase in ("failed", "done")
                and self.steps[self.step_index] != "done"
            ):
                self._retry_step_locked()
                return True, ""
            if (
                action == "skip"
                and self.ch8_mode == "mix"
                and self.steps[self.step_index] == "swb"
                and self.phase in ("prepare", "detect")
            ):
                self.results[self.steps[self.step_index]] = None
                self._advance_locked()
                return True, ""
            if action == "extra_capture" and self.phase == "extras":
                return self._extra_capture_locked(payload)
            if action == "extra_remove" and self.phase == "extras":
                try:
                    index = int(payload.get("index"))
                    del self.extras[index]
                except (TypeError, ValueError, IndexError):
                    return False, "无效条目"
                self.extra_error = ""
                return True, ""
        return False, "当前状态不接受该操作"

    def _extra_capture_locked(self, payload: dict) -> tuple[bool, str]:
        def _fail(msg: str) -> tuple[bool, str]:
            self.extra_error = msg
            return False, msg

        if self.extras_capturing is not None:
            return _fail("正在采集中")
        name = str(payload.get("name", "")).strip()
        if not name:
            return _fail("先填写名称")
        if any(e["name"] == name for e in self.extras):
            return _fail(f"名称「{name}」已存在")
        try:
            channel = int(payload.get("channel"))
        except (TypeError, ValueError):
            return _fail("通道必须是数字")
        owned = set(_WIZARD_OWNED_CHANNELS) | {e["channel"] for e in self.extras}
        if not 1 <= channel <= 16 or channel in owned:
            free = [c for c in range(6, 17) if c not in owned]
            hint = f"，空闲：{', '.join(map(str, free))}" if free else ""
            return _fail(
                f"通道 {channel} 不可用（{', '.join(map(str, sorted(owned)))} 已占用{hint}）"
            )
        kind = str(payload.get("kind", "key"))
        if kind == "key":
            token = object()
            self.extras_capturing = {
                "kind": "key", "name": name, "channel": channel, "token": token,
            }
            self.extra_error = ""
            threading.Thread(
                target=self._capture_key_thread, args=(token,), daemon=True
            ).start()
            return True, ""
        if kind == "button":
            self.extras_capturing = {
                "kind": "button", "name": name, "channel": channel,
                "baseline": [bool(b) for b in self._buttons],
                "deadline": time.monotonic() + 30.0,
            }
            self.extra_error = ""
            return True, ""
        return False, "未知类型"

    def _capture_key_thread(self, token) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            captured = capture_combo(30.0)
        with self.lock:
            cap = self.extras_capturing
            if not cap or cap.get("token") is not token:
                return  # superseded or cancelled while capturing
            self.extras_capturing = None
            if captured is None:
                self.extra_error = "超时，没有捕获到按键"
                return
            try:
                canonical = normalize_combo(captured)
                resolve_combo(canonical)
            except ValueError as exc:
                self.extra_error = str(exc)
                return
            conflict = next(
                (e["name"] for e in self.extras
                 if e["kind"] == "key" and _canonical_or_none(e["key"]) == canonical),
                None,
            )
            if conflict is None:
                try:
                    data = json.loads(sitlctl.HID_CONFIG.read_text(encoding="utf-8"))
                    keys = ((data.get("keyboard") or {}).get("keys") or {})
                except (OSError, ValueError):
                    keys = {}
                conflict = next(
                    (KEY_ACTION_LABELS.get(a, a) for a, k in keys.items()
                     if _canonical_or_none(str(k)) == canonical),
                    None,
                )
            if conflict is not None:
                self.extra_error = f"按键 {canonical!r} 已被「{conflict}」占用"
                return
            self.extras.append({
                "kind": "key", "name": cap["name"],
                "channel": cap["channel"], "key": canonical,
            })
            self.extra_error = ""

    def _goto_locked(self, index: int) -> None:
        """Jump to a step, discarding its result and everything after it."""
        self.extras_capturing = None
        self.extra_error = ""
        for sid in self.steps[index:]:
            self.results.pop(sid, None)
        self.used_axes = {}
        for spec_id, label, *_rest in STICK_SPECS:
            if spec_id in self.results:
                self.used_axes[self.results[spec_id]["axis"]] = label
        for sid, label in _AXIS_RESULT_LABELS.items():
            if self.results.get(sid):
                self.used_axes[self.results[sid]["axis"]] = label
        self.step_index = index
        self.direction = 0
        self.pair = []
        self.attempts = 0
        self._settle_start = None
        self._settle_samples = []
        self._pending_neutral = None
        step = self.steps[index]
        if step == "center":
            self.phase = "prepare"
            self.message = "把所有摇杆回中，然后点击「准备好了」"
            self.detector = None
        elif step == "extras":
            self._enter_extras_locked()
        elif step in PREPARE_STEPS:
            self._enter_prepare_locked()
        else:
            self._enter_detect_locked()

    def _retry_step_locked(self) -> None:
        self.attempts = 0
        step = self.steps[self.step_index]
        if step == "center":
            self.phase = "prepare"
            self.message = "把所有摇杆回中，然后点击「准备好了」"
        elif step in PREPARE_STEPS:
            for sid, label in _AXIS_RESULT_LABELS.items():
                if sid == step:
                    self.used_axes = {a: l for a, l in self.used_axes.items() if l != label}
            self.results.pop(step, None)
            self.direction = 0
            self._enter_prepare_locked()
        else:
            label = next(s[1] for s in STICK_SPECS if s[0] == step)
            self.used_axes.pop(label, None)
            self.results.pop(step, None)
            self.pair = []
            self.direction = 0
            self._enter_detect_locked()

    # -------------------------------------------------- state helpers
    def _current_spec(self):
        step = self.steps[self.step_index]
        return next((s for s in STICK_SPECS if s[0] == step), None)

    def _enter_prepare_locked(self) -> None:
        step = self.steps[self.step_index]
        self.phase = "prepare"
        skippable = self.ch8_mode == "mix" and step == "swb"
        suffix = "；不分配就点「跳过本步」" if skippable else ""
        if step == "knob":
            self.message = "把模式旋钮转到最低档（第 1 档），然后点击「准备好了」"
        elif step == "swa":
            self.message = "把三档开关 SWA 拨到最低档（下），然后点击「准备好了」"
        elif step == "mixsw":
            self.message = "把参与混控的两档开关拨到「LOW/关」，然后点击「准备好了」"
        elif step == "swb":
            self.message = f"把 ARM 开关拨到「上锁/未解锁」，然后点击「准备好了」{suffix}"

    def _enter_extras_locked(self) -> None:
        self.phase = "extras"
        self.detector = None
        self.message = (
            "可选：为空闲通道添加命名绑定（键盘按键或手柄开关）。"
            "不添加就直接点「下一步」完成向导"
        )

    def _enter_detect_locked(self) -> None:
        step = self.steps[self.step_index]
        self.baseline_axes = list(self._axes)
        self.baseline_buttons = [bool(b) for b in self._buttons]
        self.multi_warn = ""
        if step == "center":
            self.center_axes = list(self._axes)
            self._advance_locked()
            return
        if step in ("knob", "swa"):
            self.phase = "detect"
            self.detector = _AxisHoldDetector(
                self.baseline_axes,
                SETUP_KNOB_THRESHOLD,
                SETUP_MODE_HOLD_SECONDS,
                exclude=frozenset(self.used_axes),
            )
            if step == "knob":
                self.message = f"现在把旋钮转到最高档（第 6 档），保持约 {SETUP_MODE_HOLD_SECONDS:.0f} 秒"
            else:
                self.message = f"现在把 SWA 拨到最高档（上），保持约 {SETUP_MODE_HOLD_SECONDS:.0f} 秒"
            return
        if step in ("mixsw", "swb"):
            self.phase = "detect"
            self.detector = None
            high = {"mixsw": "HIGH/开", "swb": "解锁"}[step]
            self.message = f"现在把开关拨到「{high}」位置"
            return
        spec = self._current_spec()
        _id, label, _ch, _kind, first, second, throttle = spec
        direction = first if self.direction == 0 else second
        self.phase = "detect"
        self.detector = _AxisHoldDetector(
            self.baseline_axes, SETUP_AXIS_THRESHOLD, SETUP_HOLD_SECONDS
        )
        verb = "把油门推到" if throttle else "把摇杆向"
        self.message = (
            f"{label}：{verb}「{direction}」{'位置' if throttle else '打到最大'}，"
            f"保持约 {SETUP_HOLD_SECONDS:.0f} 秒"
        )

    def _advance_locked(self) -> None:
        self.step_index += 1
        self.direction = 0
        self.pair = []
        self.attempts = 0
        self._settle_start = None
        self._settle_samples = []
        self._pending_neutral = None
        step = self.steps[self.step_index]
        if step == "done":
            self.phase = "done"
            self.message = "全部采集完成，核对结果后点击「校验并保存」"
            self.detector = None
        elif step == "extras":
            self._enter_extras_locked()
        elif step in PREPARE_STEPS:
            self._enter_prepare_locked()
        else:
            self._enter_detect_locked()

    def _fail_attempt_locked(self, reason: str) -> None:
        self.attempts += 1
        self._settle_start = None
        self._settle_samples = []
        self._pending_neutral = None
        if self.attempts >= 3:
            self.phase = "failed"
            self.message = f"{reason}（连续 3 次失败；点击「重试本步」再来）"
        else:
            self.message = f"{reason}（第 {self.attempts}/3 次失败，自动重来）"
            step = self.steps[self.step_index]
            if step in PREPARE_STEPS:
                self._enter_prepare_locked()
            else:
                self.pair = []
                self.direction = 0
                self.detector = None
                self.phase = "detect"

    # ---------------------------------------------------------- thread
    def _run(self) -> None:
        while not self.stop_event.is_set():
            frame = _read_raw()
            with self.lock:
                if frame is None:
                    if not self._data_lost:
                        self._data_lost = True
                        self.phase = "failed"
                        self.message = (
                            "手柄数据中断（桥停了、手柄掉了或输入源被切走）；"
                            "恢复后点击「重试本步」"
                        )
                else:
                    self._data_lost = False
                    self._axes = list(frame["raw_axes"])
                    self._buttons = list(frame["raw_buttons"])
                    self.device_name = frame["device"] or self.device_name
                    self._tick_locked(self._axes, self._buttons)
            time.sleep(0.02)

    def close(self) -> None:
        self.stop_event.set()

    def _tick_locked(self, axes, buttons) -> None:
        for i, v in enumerate(axes):
            if i < len(self._axis_lo):
                self._axis_lo[i] = min(self._axis_lo[i], v)
                self._axis_hi[i] = max(self._axis_hi[i], v)
            else:
                self._axis_lo.append(v)
                self._axis_hi.append(v)
        self.telemetry["axes"] = [round(v, 3) for v in axes]
        if self.detector is not None:
            self.detector.update(axes)
            self.telemetry["axis"] = self.detector.best_axis
            self.telemetry["delta"] = round(self.detector.best_delta, 3)
        elif self.baseline_axes:
            deltas = [axes[i] - self.baseline_axes[i] for i in range(len(self.baseline_axes))]
            axis = max(range(len(deltas)), key=lambda i: abs(deltas[i]))
            self.telemetry["axis"] = axis
            self.telemetry["delta"] = round(deltas[axis], 3)
        # Idle sticks jitter a few counts around center and would otherwise
        # make the "strongest axis" meter flicker between axes for no reason.
        if abs(self.telemetry["delta"]) < TELEMETRY_FLOOR:
            self.telemetry["axis"] = None
            self.telemetry["delta"] = 0.0
        self.telemetry["buttons"] = [
            i for i, b in enumerate(buttons)
            if i < len(self.baseline_buttons) and bool(b) != self.baseline_buttons[i]
        ]

        cap = self.extras_capturing
        if cap is not None and cap.get("kind") == "button":
            if time.monotonic() > cap["deadline"]:
                self.extras_capturing = None
                self.extra_error = "超时，没有检测到开关动作"
            else:
                changed = [
                    i for i, b in enumerate(buttons)
                    if i < len(cap["baseline"]) and bool(b) != cap["baseline"][i]
                ]
                if len(changed) == 1:
                    button = changed[0]
                    owner = next(
                        (label for sid, label in _BUTTON_STEP_LABELS.items()
                         if (self.results.get(sid) or {}).get("button") == button),
                        None,
                    ) or next(
                        (e["name"] for e in self.extras
                         if e["kind"] == "button" and e["button"] == button),
                        None,
                    )
                    if owner is not None:
                        self.extra_error = f"button {button} 已被「{owner}」占用，请换一个开关"
                    else:
                        self.extras.append({
                            "kind": "button", "name": cap["name"],
                            "channel": cap["channel"], "button": button,
                            "inverted": not bool(buttons[button]),
                        })
                        self.extra_error = ""
                    self.extras_capturing = None
                elif len(changed) > 1:
                    self.extra_error = f"多个按钮同时变化 {changed}；只拨动一个开关"

        if self.phase == "release":
            released = bool(self.center_axes) and all(
                abs(axes[i] - self.center_axes[i]) < RELEASE_DELTA
                for i in range(min(len(axes), len(self.center_axes)))
            )
            if released:
                if self.direction == 0:
                    # Neutral capture: hold still for a short settle window,
                    # then use the average as this stick's center point.
                    now = time.monotonic()
                    if self._settle_start is None:
                        self._settle_start = now
                        self._settle_samples = []
                    if self.pair:
                        self._settle_samples.append(axes[self.pair[0][0]])
                    self.message = (
                        f"已回中，保持不动，正在采集中立点…"
                        f"（约 {NEUTRAL_SETTLE_SECONDS:.0f} 秒）"
                    )
                    if now - self._settle_start >= NEUTRAL_SETTLE_SECONDS:
                        if self._settle_samples:
                            self._pending_neutral = (
                                sum(self._settle_samples) / len(self._settle_samples)
                            )
                        self._settle_start = None
                        self._settle_samples = []
                        self.direction = 1
                        self._enter_detect_locked()
                else:
                    self._advance_locked()
            else:
                self._settle_start = None
                self._settle_samples = []
                if time.monotonic() > self.release_until:
                    if self.direction == 0:
                        self._fail_attempt_locked("没有松开摇杆")
                    else:
                        self._advance_locked()  # slow release; proceed anyway
            return
        if self.phase == "detect_mid":
            # SWA mid-position verification (mix mode): the axis was found by
            # the down->up sweep; now the user must show a stable middle
            # detent so a missing middle position cannot pass silently.
            result = self.results.get("swa")
            if result is None:
                self._enter_detect_locked()
                return
            axis = result["axis"]
            value = axes[axis] if axis < len(axes) else 1.0
            self.telemetry["axis"] = axis
            self.telemetry["delta"] = round(value, 3)
            now = time.monotonic()
            if abs(value) < SWA_MID_MAX:
                if self._swa_mid_start is None:
                    self._swa_mid_start = now
                elif now - self._swa_mid_start >= SWA_MID_HOLD_SECONDS:
                    self._swa_mid_start = None
                    self._advance_locked()
            else:
                self._swa_mid_start = None
            if self.phase == "detect_mid" and now > self._swa_mid_until:
                self._swa_mid_start = None
                self._fail_attempt_locked("没有检测到稳定的中档位置")
            return
        if self.phase != "detect":
            return

        step = self.steps[self.step_index]
        if step in ("knob", "swa"):
            if self.detector is None:
                self._enter_detect_locked()
                return
            found = self.detector.update(axes)
            if found:
                axis, delta = found
                label = _AXIS_RESULT_LABELS[step]
                self.used_axes[axis] = label
                self.results[step] = {"axis": axis, "reverse": delta < 0}
                if step == "swa" and self.ch8_mode == "mix":
                    self.phase = "detect_mid"
                    self.detector = None
                    self._swa_mid_start = None
                    self._swa_mid_until = time.monotonic() + SETUP_WAIT_SECONDS
                    self.message = "已识别 SWA 轴。现在把 SWA 拨到中档，保持约 1 秒"
                else:
                    self._advance_locked()
            elif self.detector.expired:
                self._fail_attempt_locked("没有检测到最低档到最高档的移动")
            return
        if step in _BUTTON_STEP_LABELS:
            changed = [
                i for i, b in enumerate(buttons)
                if i < len(self.baseline_buttons) and bool(b) != self.baseline_buttons[i]
            ]
            if len(changed) == 1:
                button = changed[0]
                owner = next(
                    (_BUTTON_STEP_LABELS[s] for s in _BUTTON_STEP_LABELS
                     if s != step and (self.results.get(s) or {}).get("button") == button),
                    None,
                )
                if owner is not None:
                    self._fail_attempt_locked(
                        f"{_BUTTON_STEP_LABELS[step]} 与 {owner} 撞在同一个 button {button}，请换一个开关"
                    )
                    return
                inverted = not bool(buttons[button])
                self.results[step] = {"button": button, "inverted": inverted}
                self._advance_locked()
            elif len(changed) > 1:
                self.multi_warn = f"多个按钮同时变化 {changed}；只拨动一个开关"
            else:
                self.multi_warn = ""
            return
        # stick direction step
        if self.detector is None:
            self._enter_detect_locked()
            return
        found = self.detector.update(axes)
        if not found:
            if self.detector.expired:
                self._fail_attempt_locked("没有检测到有效移动")
            return
        axis, delta = found
        self.pair.append((axis, delta))
        if self.direction == 0:
            self.phase = "release"
            self.release_until = time.monotonic() + RELEASE_WAIT_SECONDS
            self.message = (
                f"已检测到！请松开摇杆回中，保持不动 "
                f"{NEUTRAL_SETTLE_SECONDS:.0f} 秒采集中立点…"
            )
            return
        axis1, delta1 = self.pair[0]
        spec = self._current_spec()
        _id, label, channel, kind, _first, _second, _throttle = spec
        if axis1 != axis:
            self._fail_attempt_locked(f"两个方向落在不同轴（axis {axis1} / axis {axis}）")
            return
        if delta1 * delta >= 0:
            self._fail_attempt_locked("两个方向没有形成正/负反向")
            return
        if axis1 in self.used_axes:
            self._fail_attempt_locked(f"axis {axis1} 已被「{self.used_axes[axis1]}」占用")
            return
        self.used_axes[axis1] = label
        self.results[step] = {
            "axis": axis1,
            "channel": channel,
            "kind": kind,
            "reverse": delta1 > 0,  # first direction is the low-PWM end
        }
        if self._pending_neutral is not None:
            self.results[step]["neutral"] = self._pending_neutral
            self._pending_neutral = None
        self.direction = 1
        self.phase = "release"
        self.release_until = time.monotonic() + RELEASE_WAIT_SECONDS
        self.message = f"{label} 采集完成，请松开摇杆回中…"

    # ----------------------------------------------------------- state
    def state(self) -> dict:
        with self.lock:
            step = self.steps[self.step_index]
            spec = self._current_spec()
            steps_view = []
            for index, sid in enumerate(self.steps):
                if sid == "done":
                    continue
                title = JOY_STEP_TITLES.get(sid)
                if title is None:
                    title = next(s[1] for s in STICK_SPECS if s[0] == sid)
                status = "pending"
                if index < self.step_index:
                    status = "done"
                elif index == self.step_index:
                    status = "failed" if self.phase == "failed" else "active"
                steps_view.append({"id": sid, "title": title, "status": status})
            prompt = self.message
            if spec is not None and self.phase == "detect":
                _id, label, _ch, _kind, first, second, throttle = spec
                direction = first if self.direction == 0 else second
                verb = "把油门推到" if throttle else "把摇杆向"
                suffix = "位置" if throttle else "打到最大"
                prompt = (
                    f"{label}：{verb}「{direction}」{suffix}，"
                    f"保持约 {SETUP_HOLD_SECONDS:.0f} 秒"
                )
            result_rows = []
            for spec_id, label, channel, kind, _f, _s, _t in STICK_SPECS:
                r = self.results.get(spec_id)
                if r:
                    result_rows.append(
                        f"CH{channel} {label}：axis {r['axis']}（{kind}，{'反向' if r['reverse'] else '正向'}）"
                    )
            axis_map = {}
            for spec_id, _label, _ch, kind, _f, _s, _t in STICK_SPECS:
                r = self.results.get(spec_id)
                if r:
                    center = r.get("neutral")
                    if center is None and r["axis"] < len(self.center_axes):
                        center = self.center_axes[r["axis"]]
                    entry = {
                        "axis": r["axis"],
                        "reverse": r["reverse"],
                        "unipolar": kind == "unipolar",
                        "center": center or 0.0,
                    }
                    if r["axis"] < len(self._axis_lo):
                        entry["lo"] = round(self._axis_lo[r["axis"]], 3)
                        entry["hi"] = round(self._axis_hi[r["axis"]], 3)
                    axis_map[spec_id] = entry
            if self.results.get("knob"):
                r = self.results["knob"]
                result_rows.append(f"CH8 模式旋钮：axis {r['axis']}（6 档，{'反向' if r['reverse'] else '正向'}）")
            if self.results.get("swa"):
                r = self.results["swa"]
                result_rows.append(f"CH8 混控 SWA：axis {r['axis']}（3 档 x 两档，{'反向' if r['reverse'] else '正向'}）")
            if self.results.get("mixsw"):
                result_rows.append(f"CH8 混控两档开关：button {self.results['mixsw']['button']}")
            if "swb" in self.results:
                r = self.results["swb"]
                if r is None:
                    result_rows.append("CH5 ARM：跳过（不分配通道）")
                else:
                    result_rows.append(f"CH5 ARM：button {r['button']}")
            for e in self.extras:
                if e["kind"] == "key":
                    result_rows.append(f"CH{e['channel']} {e['name']}：键盘 {e['key']}")
                else:
                    result_rows.append(f"CH{e['channel']} {e['name']}：button {e['button']}")
            cap = self.extras_capturing
            extras_capturing = (
                {"kind": cap["kind"], "name": cap["name"], "channel": cap["channel"]}
                if cap else None
            )
            return {
                "kind": self.kind,
                "device": self.device_name,
                "ch8_mode": self.ch8_mode,
                "steps": steps_view,
                "step": step,
                "phase": self.phase,
                "direction": self.direction,
                "attempts": self.attempts,
                "prompt": prompt,
                "warn": self.multi_warn,
                "telemetry": dict(self.telemetry),
                "axis_map": axis_map,
                "results": result_rows,
                "extras": [dict(e) for e in self.extras],
                "extras_capturing": extras_capturing,
                "extra_error": self.extra_error,
                "can_save": step == "done" and self.phase == "done",
            }

    def build_config_text(self) -> str:
        with self.lock:
            if not (self.steps[self.step_index] == "done" and self.phase == "done"):
                raise RuntimeError("采集尚未完成")
            missing = [s[1] for s in STICK_SPECS if s[0] not in self.results]
            if missing:
                raise RuntimeError("还有步骤未采集：" + "、".join(missing))
            if self.ch8_mode == "mix":
                if not self.results.get("swa") or not self.results.get("mixsw"):
                    raise RuntimeError("混控步骤（SWA / 两档开关）尚未采集")
            elif not self.results.get("knob"):
                raise RuntimeError("模式旋钮尚未采集")
            detected = [
                (r["channel"], r["axis"], r["kind"], r["reverse"])
                for r in (self.results[s[0]] for s in STICK_SPECS)
            ]

            r = self.results.get("swb")
            swb = (r["button"], r["inverted"]) if r else None
            knob = None
            mix = None
            if self.ch8_mode == "mix":
                swa = self.results["swa"]
                mixsw = self.results["mixsw"]
                mix = (swa["axis"], swa["reverse"],
                       (mixsw["button"], mixsw["inverted"]))
            else:
                knob = (self.results["knob"]["axis"], self.results["knob"]["reverse"])
            centers = {}
            for _sid, _label, _ch, _kind, _f, _s, _t in STICK_SPECS:
                r = self.results.get(_sid)
                if not r:
                    continue
                # Prefer the per-stick neutral captured between the two
                # direction captures; fall back to the global center step.
                resting = r.get("neutral")
                if resting is None and r["axis"] < len(self.center_axes):
                    resting = self.center_axes[r["axis"]]
                # A non-centering stick (e.g. SM001 throttle) reads far from
                # zero at rest; calibrating that would blow up the two-sided
                # rescale, so only plausible centers count.
                if resting is not None and abs(resting) <= 0.3:
                    centers[r["axis"]] = resting
            spans = {}
            for _sid, _label, _ch, _kind, _f, _s, _t in STICK_SPECS:
                r = self.results.get(_sid)
                if not r or r["axis"] >= len(self._axis_lo):
                    continue
                lo = self._axis_lo[r["axis"]]
                hi = self._axis_hi[r["axis"]]
                center = centers.get(r["axis"], (lo + hi) / 2.0)
                # Only trust extremes that bracket real travel on both sides
                # of the center; otherwise fall back to the nominal -1..1.
                if center - lo >= 0.2 and hi - center >= 0.2:
                    spans[r["axis"]] = (round(lo, 4), round(hi, 4))
            try:
                data = json.loads(sitlctl.HID_CONFIG.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            data = sitlctl.build_joystick_config(
                data, self.device_name, detected, knob, swb, mix=mix,
                centers=centers, spans=spans)
            key_extras = []
            for e in self.extras:
                if e["kind"] == "key":
                    key_extras.append({
                        "name": e["name"], "key": e["key"],
                        "channel": e["channel"],
                        "low": 1000, "high": 2000, "toggle": True,
                    })
                else:
                    inverted = bool(e.get("inverted"))
                    data["buttons"].append({
                        "button": e["button"], "channel": e["channel"],
                        "low": 2000 if inverted else 1000,
                        "high": 1000 if inverted else 2000,
                        "toggle": False, "name": e["name"],
                    })
                    data["channel_map"][str(e["channel"])] = (
                        f"{e['name']} (button{e['button']})"
                    )
            data["extras"] = key_extras
            return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


class KeyboardWizard:
    kind = "keyboard"

    def __init__(self):
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.keys: dict[str, str] = {}
        self.errors: dict[str, str] = {}
        self.capturing: str | None = None
        self.capture_deadline = 0.0
        self._load_existing()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.capture_request: str | None = None
        self.thread.start()

    def _load_existing(self) -> None:
        try:
            data = json.loads(sitlctl.HID_CONFIG.read_text(encoding="utf-8"))
            existing = ((data.get("keyboard") or {}).get("keys") or {})
            self.keys = {str(k): str(v) for k, v in existing.items()}
        except (OSError, ValueError):
            self.keys = {}

    def op(self, action: str, target: str | None = None,
           payload: dict | None = None) -> tuple[bool, str]:
        with self.lock:
            if action == "cancel":
                self.stop_event.set()
                return True, ""
            if action == "restart":
                self._load_existing()
                self.errors.clear()
                return True, ""
            if action == "capture":
                if target not in KEYBOARD_ACTIONS:
                    return False, "未知动作"
                if self.capturing is not None:
                    return False, "正在采集其他按键"
                self.capturing = target
                self.errors.pop(target, None)
                self.capture_request = target
                self.capture_deadline = time.monotonic() + 30.0
                return True, ""
            if action == "clear":
                if target not in KEYBOARD_ACTIONS:
                    return False, "未知动作"
                self.keys.pop(target, None)
                self.errors.pop(target, None)
                return True, ""
        return False, "当前状态不接受该操作"

    def _run(self) -> None:
        while not self.stop_event.is_set():
            with self.lock:
                action = self.capture_request
                self.capture_request = None
            if action is None:
                time.sleep(0.05)
                continue
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                captured = capture_combo(30.0)
            with self.lock:
                self.capturing = None
                if captured is None:
                    self.errors[action] = "超时，没有捕获到按键"
                    continue
                try:
                    canonical = normalize_combo(captured)
                    resolve_combo(canonical)
                except ValueError as exc:
                    self.errors[action] = str(exc)
                    continue
                owner = next(
                    (a for a, k in self.keys.items()
                     if a != action and _canonical_or_none(k) == canonical),
                    None,
                )
                if owner is not None:
                    label = KEY_ACTION_LABELS.get(owner, owner)
                    self.errors[action] = f"按键 {canonical!r} 已被「{label}」占用"
                    continue
                self.keys[action] = canonical

    def state(self) -> dict:
        with self.lock:
            rows = []
            for action in REQUIRED_KEYBOARD_ACTIONS:
                rows.append({
                    "action": action,
                    "label": KEY_ACTION_LABELS.get(action, action),
                    "key": self.keys.get(action, ""),
                    "error": self.errors.get(action, ""),
                    "capturing": self.capturing == action,
                })
            done = sum(1 for a in REQUIRED_KEYBOARD_ACTIONS if a in self.keys)
            return {
                "kind": self.kind,
                "rows": rows,
                "done_count": done,
                "total": len(REQUIRED_KEYBOARD_ACTIONS),
                "capturing": self.capturing,
                "can_save": done == len(REQUIRED_KEYBOARD_ACTIONS),
            }

    def build_config_text(self) -> str:
        with self.lock:
            missing = [a for a in REQUIRED_KEYBOARD_ACTIONS if a not in self.keys]
            if missing:
                raise RuntimeError("还缺按键：" + "、".join(missing))
            try:
                data = json.loads(sitlctl.HID_CONFIG.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            keyboard = data.get("keyboard")
            if not isinstance(keyboard, dict):
                keyboard = {}
            keyboard["keys"] = dict(self.keys)
            keyboard.setdefault("enabled", True)
            keyboard.setdefault("source", "auto")
            keyboard.setdefault("foreground_only", True)
            keyboard.setdefault("window_process", "X-Plane.exe")
            data["keyboard"] = keyboard
            return json.dumps(data, indent=2, ensure_ascii=False) + "\n"

    def close(self) -> None:
        self.stop_event.set()


def _canonical_or_none(key: str) -> str | None:
    try:
        return normalize_combo(key)
    except ValueError:
        return None


_session_lock = threading.Lock()
_session: JoystickWizard | KeyboardWizard | None = None


def start(kind: str, ch8_mode: str = "knob") -> tuple[bool, str]:
    global _session
    with _session_lock:
        if _session is not None:
            _session.close()
            _session = None
        if kind == "joystick":
            _session = JoystickWizard(ch8_mode)
            if not _session.ok:
                error = _session.error
                _session = None
                return False, error
        elif kind == "keyboard":
            _session = KeyboardWizard()
        else:
            return False, "未知向导类型"
        return True, ""


def state() -> dict:
    with _session_lock:
        session = _session
    if session is None:
        return {"active": False}
    data = session.state()
    data["active"] = True
    return data


def op(payload: dict) -> tuple[bool, str]:
    with _session_lock:
        session = _session
    if session is None:
        return False, "向导未在运行"
    action = str(payload.get("op", ""))
    target = payload.get("action")
    return session.op(action, target, payload)


def build_text() -> str:
    with _session_lock:
        session = _session
    if session is None:
        raise RuntimeError("向导未在运行")
    return session.build_config_text()


def cancel() -> None:
    global _session
    with _session_lock:
        session = _session
        _session = None
    if session is not None:
        session.close()
