"""One local heavy lane. Never wait on the heartbeat or the audio callback."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
import os
import shutil
import sys
import threading
import time

from ..config import settings

MIB = 1024**2
_lock = threading.RLock()
_active = {}
_reasons = Counter()
_last = None
_peak = {"disk": 0, "memory": 0}
_epoch = 0


class Deferred(RuntimeError):
    """A bounded status code, safe to display without any private content."""


def _memory():
    if os.name == "nt":
        import ctypes
        class Status(ctypes.Structure):
            _fields_ = [("size", ctypes.c_uint32), ("load", ctypes.c_uint32),
                        ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                        ("unused", ctypes.c_uint64 * 5)]
        row = Status()
        row.size = ctypes.sizeof(row)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(row)):
            raise OSError
        return row.available
    return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")


def _media():
    # No import may initialize a device just to check capacity.
    music = sys.modules.get(__package__ + ".owned_music_r7")
    voice = sys.modules.get(__package__ + ".device_audio")
    if voice and hasattr(voice, "device_audio"):
        front = voice.device_audio.runtime_state()
        if front["playing"] or front["capturing"]:
            return "voice_active"
    if getattr(getattr(music, "player", None), "playing", False):
        return "music_active"
    return None


def _reason(kind, claim, own=None):
    others = [value for key, value in _active.items() if key is not own]
    if kind == "recovery":
        return None
    if any(v["kind"] == "recovery" for v in others) or any(
            os.path.lexists(settings.restore_dir / n) for n in
            ("active-restore.json", "pending", ".pending-before-stage", "recovery-required.json")):
        return "recovery_active"
    if claim["epoch"] != _epoch:
        return "recovery_interrupted"
    if others:
        return "background_busy"
    if kind in {"install", "fit", "preview", "worker"}:
        busy = _media()
        if busy:
            return busy
    if claim["gpu"] or claim["cpu"] > max(1, (os.cpu_count() or 1) - 1):
        return "compute_unavailable"
    try:
        # At recheck, downloaded files already occupy part of the reservation.
        if shutil.disk_usage(settings.data_dir).free < 128*MIB + (claim["disk"] if own is None else 0):
            return "space_reserved"
        if _memory() < 256*MIB + (claim["memory"] if own is None else 0):
            return "memory_reserved"
    except (OSError, ValueError, AttributeError):
        return "capacity_unknown"
    return None


def _guard(kind, claim, own=None):
    global _last
    reason = _reason(kind, claim, own)
    if reason:
        _reasons[reason] += 1
        _last = {"kind": kind, "reason": reason, "at": int(time.time())}
        raise Deferred(reason)


@contextmanager
def reserve(kind, *, memory, disk, cpu=1, gpu=0):
    global _epoch
    if kind not in {"install","fit","preview","worker","recovery","import"} or any(
            type(n) is not int or n < 0 for n in (memory, disk, cpu, gpu)) or not cpu:
        raise ValueError("invalid_reservation")
    token = object()
    with _lock:
        if kind == "recovery":
            _epoch += 1
        claim = dict(kind=kind, memory=memory, disk=disk, cpu=cpu, gpu=gpu, epoch=_epoch)
        _guard(kind, claim)
        _active[token] = claim
        for resource in _peak:
            _peak[resource] = max(_peak[resource], sum(v[resource] for v in _active.values()))

    def check():
        with _lock:
            if token not in _active:
                raise Deferred("lease_ended")
            _guard(kind, claim, token)
    try:
        yield check
    finally:
        with _lock:
            del _active[token]


def status():
    with _lock:
        return dict(active=[v["kind"] for v in _active.values()], deferred=dict(_reasons),
                    last=_last, peak_reserved=dict(_peak), graphics="cpu_only")
