"""Native Win32 HID backend for the FlySky SM001 trainer in PhoenixRC mode.

In PhoenixRC mode the SM001 enumerates as VID 1781 / PID 0898 with a
vendor usage page (0xFFA0), so SDL/pygame never lists it.  The device
streams a fixed 9-byte input report at ~90 Hz:

    byte 0    : report header (always 0x00)
    bytes 1-6 : one byte each, roughly 0x04..0xFB
                [1-4] stick axes, [4] VRA knob, [5] SWA 3-position switch
                (0x04 up / 0x7D mid / 0xFB down)
    byte 7    : constant 0x04 (unused)
    byte 8    : SWB and SWC INTERLEAVED per frame — even frames carry SWB,
                odd frames carry SWC (0x04 low / 0xFB high).  The phase is
                arbitrary per connection, so the two streams are exposed as
                "switch A" / "switch B" without claiming which is SWB.

The demultiplexer trusts the frame parity and only uses value continuity
to detect and repair parity shifts caused by frames the driver drops:
a frame that fits the other stream better is held back unpublished until
the next frame proves it a switch flip (applied one frame late) or a
parity slip (both frames re-assigned by continuity), so dropped frames
never become visible on the output.

This module exposes the same duck-typed interface as ``hid2msp.Gamepad``
(name / num_axes / num_buttons / poll / close).  Axes 0-5 are report
bytes 1-6 normalized to -1..1 (axis 5 = SWA); axes 6-7 are the two
demultiplexed byte-8 streams; axis 8 is report byte 7 (the VRA mode
knob, 0x04..0xFC).  The switches are additionally synthesized as buttons
so the existing button-detection flows work unchanged:

    button 0 : switch A high   button 2 : SWA up
    button 1 : switch B high   button 3 : SWA down

A dedicated thread blocks in ReadFile and re-issues it immediately, so
the HID class driver always has a pending read to fill; poll() consumes
the queued frames in order (the byte-8 demultiplexer needs the full
sequence, not just the newest frame).

Windows-only; importing the module is safe on other platforms.
"""

from __future__ import annotations

import ctypes
import threading
import time
from collections import deque
from ctypes import wintypes as wt
from typing import List, Tuple

VID_PID = "vid_1781&pid_0898"
REPORT_LEN = 9

DIGCF_PRESENT = 0x2
DIGCF_DEVICEINTERFACE = 0x10
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x1
FILE_SHARE_WRITE = 0x2
OPEN_EXISTING = 3
INVALID_HANDLE = 0xFFFFFFFFFFFFFFFF


class SM001Disconnected(RuntimeError):
    """Raised when the SM001 device vanishes or stops answering."""


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
                ("Data4", wt.BYTE * 8)]


class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("InterfaceClassGuid", _GUID),
                ("Flags", wt.DWORD), ("Reserved", ctypes.POINTER(wt.ULONG))]


def _win32():
    hid = ctypes.WinDLL("hid")
    setupapi = ctypes.WinDLL("setupapi")
    k32 = ctypes.WinDLL("kernel32")
    for fn, restype in (
        (setupapi.SetupDiGetClassDevsW, wt.HANDLE),
        (setupapi.SetupDiEnumDeviceInterfaces, wt.BOOL),
        (setupapi.SetupDiGetDeviceInterfaceDetailW, wt.BOOL),
        (setupapi.SetupDiDestroyDeviceInfoList, wt.BOOL),
        (k32.CreateFileW, wt.HANDLE),
        (k32.ReadFile, wt.BOOL),
        (k32.CloseHandle, wt.BOOL),
        (k32.OpenThread, wt.HANDLE),
        (k32.CancelSynchronousIo, wt.BOOL),
    ):
        fn.restype = restype
    setupapi.SetupDiGetClassDevsW.argtypes = [
        ctypes.POINTER(_GUID), ctypes.c_wchar_p, ctypes.c_void_p, wt.DWORD]
    setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_GUID), wt.DWORD,
        ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA)]
    setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
        ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    k32.CreateFileW.argtypes = [ctypes.c_wchar_p, wt.DWORD, wt.DWORD,
                                ctypes.c_void_p, wt.DWORD, wt.DWORD,
                                ctypes.c_void_p]
    k32.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD,
                             ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.OpenThread.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    k32.CancelSynchronousIo.argtypes = [wt.HANDLE]
    return hid, setupapi, k32


def find_device_path() -> str | None:
    """Device-interface path of the SM001 in PhoenixRC mode, or None."""
    hid, setupapi, k32 = _win32()
    guid = _GUID()
    hid.HidD_GetHidGuid(ctypes.byref(guid))
    devs = setupapi.SetupDiGetClassDevsW(
        ctypes.byref(guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)
    if devs == INVALID_HANDLE:
        raise RuntimeError("SetupDiGetClassDevs failed")
    try:
        index = 0
        while True:
            ifdata = _SP_DEVICE_INTERFACE_DATA()
            ifdata.cbSize = ctypes.sizeof(_SP_DEVICE_INTERFACE_DATA)
            ok = setupapi.SetupDiEnumDeviceInterfaces(
                devs, None, ctypes.byref(guid), index, ctypes.byref(ifdata))
            index += 1
            if not ok:
                return None
            need = wt.DWORD(0)
            setupapi.SetupDiGetDeviceInterfaceDetailW(
                devs, ctypes.byref(ifdata), None, 0, ctypes.byref(need), None)
            buf = ctypes.create_unicode_buffer(need.value)
            ctypes.memset(buf, 0, ctypes.sizeof(ctypes.c_wchar) * need.value)
            # SP_DEVICE_INTERFACE_DETAIL_DATA.cbSize: 8 on x64, 6 on x86.
            ctypes.cast(buf, ctypes.POINTER(wt.DWORD))[0] = (
                8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6)
            if not setupapi.SetupDiGetDeviceInterfaceDetailW(
                    devs, ctypes.byref(ifdata), buf, need.value, None, None):
                continue
            path = buf[2:]
            if VID_PID in path.lower():
                return path
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(devs)


def _norm(value: int) -> float:
    return max(-1.0, min(1.0, value / 127.5 - 1.0))


def _snap(value: int, levels: Tuple[int, ...]) -> int:
    """Nearest of the known switch levels; kills +-1 count ADC jitter."""
    return min(levels, key=lambda lv: abs(value - lv))


SWA_LEVELS = (0x04, 0x7D, 0xFB)
SW_LEVELS = (0x04, 0xFB)


class SM001Phoenix:
    """Gamepad-compatible wrapper around the PhoenixRC-mode vendor report."""

    num_axes = 9
    num_buttons = 4

    def __init__(self) -> None:
        path = find_device_path()
        if path is None:
            raise RuntimeError(
                "SM001 not found in PhoenixRC mode (VID_1781&PID_0898)")
        self._hid, _setupapi, self._k32 = _win32()
        handle = self._k32.CreateFileW(
            path, GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None)
        if handle in (-1, INVALID_HANDLE):
            handle = self._k32.CreateFileW(
                path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
                None, OPEN_EXISTING, 0, None)
        if handle in (-1, INVALID_HANDLE):
            raise RuntimeError(
                f"cannot open SM001: err={self._k32.GetLastError()}")
        self._handle = handle
        self.name = "FlySky SM001 (PhoenixRC native)"
        self._phase = 0
        # byte-8 demultiplexed streams (SWB/SWC, identity arbitrary).
        self._streams = [4, 4]
        # A parity-inconsistent frame held back unpublished as (slot, value)
        # until the next frame proves it a switch flip or a parity slip.
        self._held: tuple[int, int] | None = None
        self._axes = [-1.0] * 6 + [_norm(4), _norm(4), _norm(4)]
        self._buttons = [0, 0, 0, 0]
        # Set by request_swap() (any thread), applied by the poll thread.
        self._swap_pending = False
        # Lane identity flip: output lanes read streams through this XOR, so
        # the demux's parity bookkeeping stays untouched and cannot "correct"
        # the swap away (value continuity always re-derives physical parity).
        self._lane_flip = False
        self._queue: deque[bytes] = deque()
        self._lock = threading.Lock()
        self._stop = False
        self._error: int | None = None
        # A dedicated thread blocks in ReadFile and re-issues it within
        # microseconds of every completion: the device reports at ~92 Hz
        # while poll() runs at 50 Hz, and any gap without a pending read
        # makes the HID class driver drop reports (measured ~6%/s), which
        # silently flips the SWB/SWC interleave parity whenever both
        # switches happen to sit at the same level.
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    def _reader(self) -> None:
        buf = (wt.BYTE * 64)()
        read = wt.DWORD(0)
        while not self._stop:
            if not self._k32.ReadFile(self._handle, buf, 64,
                                      ctypes.byref(read), None):
                if not self._stop:
                    self._error = self._k32.GetLastError()
                return
            if read.value >= REPORT_LEN:
                frame = bytes(buf[:read.value])
                with self._lock:
                    self._queue.append(frame)

    def _consume(self, report: bytes) -> None:
        raw = report[1:REPORT_LEN]
        # byte 8 interleaves the two 2-position switches per frame.  Trust
        # the parity, but a frame that fits the OTHER stream better is not
        # published right away: it is either a legitimate switch flip (the
        # next frame will be consistent) or the driver dropped a frame and
        # the parity slipped (the next frame will be inconsistent too, and
        # both are then re-assigned by value continuity).  Holding the odd
        # frame back keeps dropped frames invisible on the output.
        value = raw[7]
        slot = self._phase
        dist_slot = abs(value - self._streams[slot])
        dist_other = abs(value - self._streams[1 - slot])
        # With a frame held, ties count as inconsistent (values ambiguous).
        consistent = dist_slot < dist_other or (
            dist_slot == dist_other and self._held is None
        )
        advance = 1 - slot
        if self._held is None:
            if consistent:
                self._streams[slot] = _snap(value, SW_LEVELS)
            else:
                self._held = (slot, value)
        elif consistent:
            # Held frame was a switch flip: its parity slot was right.
            held_slot, held_value = self._held
            self._streams[held_slot] = _snap(held_value, SW_LEVELS)
            self._streams[slot] = _snap(value, SW_LEVELS)
            self._held = None
        else:
            # Two in a row: a dropped frame slipped the parity by one.
            # Re-assign both held-back frames by value continuity.
            held_slot, held_value = self._held
            if abs(held_value - self._streams[1 - held_slot]) < abs(
                held_value - self._streams[held_slot]
            ):
                corrected = 1 - held_slot
            else:
                corrected = held_slot
            self._streams[corrected] = _snap(held_value, SW_LEVELS)
            self._streams[1 - corrected] = _snap(value, SW_LEVELS)
            self._held = None
            # Next frame alternates after slot 1-corrected.
            advance = corrected
        self._phase = advance
        swa = _snap(raw[5], SWA_LEVELS)
        lane0, lane1 = self._lanes()
        self._axes = [_norm(v) for v in raw[:5]] + [_norm(swa)]
        self._axes += [_norm(lane0), _norm(lane1)]
        self._axes.append(_norm(raw[6]))  # byte 7: VRA mode knob
        self._buttons = [
            1 if lane0 > 128 else 0,
            1 if lane1 > 128 else 0,
            1 if swa < 64 else 0,
            1 if swa > 192 else 0,
        ]

    def _lanes(self) -> tuple[int, int]:
        """Stream values as (lane0, lane1), honoring the requested swap."""
        if self._lane_flip:
            return self._streams[1], self._streams[0]
        return self._streams[0], self._streams[1]

    def request_swap(self) -> None:
        """Ask the poll thread to swap the two 2-pos lane identities.

        Which lane is which physical switch (SWB vs SWC) is a coin flip
        decided by the frame parity when the device handle is opened, so the
        assignment can only be fixed at runtime, not by configuration.
        """
        with self._lock:
            self._swap_pending = True

    def _apply_swap(self) -> None:
        # Flip which stream feeds which output lane.  The streams and frame
        # parity keep matching physical reality; swapping _streams instead
        # would be reverted two frames later by the value-continuity fixup.
        self._lane_flip = not self._lane_flip
        lane0, lane1 = self._lanes()
        self._axes[6] = _norm(lane0)
        self._axes[7] = _norm(lane1)
        self._buttons[0] = 1 if lane0 > 128 else 0
        self._buttons[1] = 1 if lane1 > 128 else 0

    def poll(self) -> Tuple[List[float], List[int]]:
        # Consume every queued frame in arrival order (the demultiplexer
        # needs the full sequence); only the resulting state is returned.
        deadline = time.monotonic() + 2.0
        while True:
            with self._lock:
                frames = list(self._queue)
                self._queue.clear()
            if frames:
                break
            if self._error is not None:
                raise SM001Disconnected(f"read err={self._error}")
            if time.monotonic() >= deadline:
                raise SM001Disconnected("no report")
            time.sleep(0.002)
        with self._lock:
            swap = self._swap_pending
            self._swap_pending = False
        if swap:
            self._apply_swap()
        for frame in frames:
            self._consume(frame)
        return list(self._axes), list(self._buttons)

    def close(self) -> None:
        self._stop = True
        handle = getattr(self, "_handle", None)
        thread = getattr(self, "_thread", None)
        if handle and thread is not None and thread.is_alive():
            # Unblock the reader thread's synchronous ReadFile.
            ht = self._k32.OpenThread(0x0001, False, thread.ident)  # TERMINATE
            if ht:
                self._k32.CancelSynchronousIo(ht)
                self._k32.CloseHandle(ht)
            thread.join(timeout=1.0)
        if handle:
            self._k32.CloseHandle(handle)
            self._handle = None
