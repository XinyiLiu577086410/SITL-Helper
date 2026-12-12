#!/usr/bin/env python3
"""Shared-memory reader for the bridge's live state (see hid2msp.StateWriter).

Layout (little-endian, seqlock-guarded):
    0   4s   magic "HIDC"
    4   I    layout version (1 or 2)
    8   Q    seq1 (odd while writing, equals seq2 when whole)
    16  d    ts (unix seconds)
    24  B    sending
    25  B    source (0 none, 1 joystick, 2 keyboard)
    26  B    input mode (0 auto, 1 hid, 2 keyboard, 255 unknown)
    27  B    reserved
    28  f    rate_hz
    32  16H  mapped channels
    64  64s  device name (UTF-8, zero-padded)
  v1:
    128 Q    seq2
  v2 (adds raw gamepad data):
    128 8h   raw axes, scaled by 32767, zero-padded
    144 16B  raw buttons (0/1)
    160 Q    seq2
  v3 (more raw axes, e.g. SM001's 9th knob axis):
    128 12h  raw axes, scaled by 32767, zero-padded
    152 16B  raw buttons (0/1)
    168 Q    seq2
"""

from __future__ import annotations

import struct
import time

SHM_NAME = "SITLHelperBridgeState"
SHM_SIZE = 256
SHM_SOURCES = {0: None, 1: "joystick", 2: "keyboard"}
SHM_MODES = {0: "auto", 1: "hid", 2: "keyboard"}

_shm = None


def _segment():
    global _shm
    if _shm is None:
        import mmap

        try:
            _shm = mmap.mmap(-1, SHM_SIZE, tagname=SHM_NAME)
        except OSError:
            return None
    return _shm


def read_shared_channels() -> dict | None:
    """Seqlock-read the bridge's shared-memory state; None if absent/invalid."""
    buf = _segment()
    if buf is None:
        return None
    for _ in range(3):
        header = buf[0:176]
        if header[:4] != b"HIDC":
            return None
        version = struct.unpack_from("<I", header, 4)[0]
        if version not in (1, 2, 3):
            return None
        seq1 = struct.unpack_from("<Q", header, 8)[0]
        if seq1 % 2:
            time.sleep(0.001)
            continue
        ts, sending, source_id, mode_id, _reserved, rate = struct.unpack_from("<dBBBBf", header, 16)
        chans = list(struct.unpack_from("<16H", header, 32))
        device = header[64:128].split(b"\x00", 1)[0].decode("utf-8", "replace") or None
        raw_axes: list[float] = []
        raw_buttons: list[int] = []
        seq2_at = 128
        if version >= 3:
            raw_axes = [v / 32767.0 for v in struct.unpack_from("<12h", header, 128)]
            raw_buttons = list(struct.unpack_from("<16B", header, 152))
            seq2_at = 168
        elif version == 2:
            raw_axes = [v / 32767.0 for v in struct.unpack_from("<8h", header, 128)]
            raw_buttons = list(struct.unpack_from("<16B", header, 144))
            seq2_at = 160
        seq2 = struct.unpack_from("<Q", header, seq2_at)[0]
        if seq1 != seq2:
            time.sleep(0.001)
            continue
        return {
            "ts": ts,
            "sending": bool(sending),
            "source": SHM_SOURCES.get(source_id),
            "device": device,
            "input_mode": SHM_MODES.get(mode_id),
            "rate_hz": rate,
            "channels": chans if sending else None,
            "raw_axes": raw_axes,
            "raw_buttons": raw_buttons,
        }
    return None
