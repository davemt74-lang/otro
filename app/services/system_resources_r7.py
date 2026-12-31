"""Passive Windows resource counters for the local owner. No inventory or writes."""
from __future__ import annotations

import ctypes
import os
from pathlib import PureWindowsPath
import threading
import time

from ..config import settings

# Keep byte counts lossless in the browser. A missing counter is distinct from zero.
_MAX_BYTES = (1 << 53) - 1
_DISK_WAIT = 0.10
_disk_busy = threading.Lock()
_cpu_lock = threading.Lock()
_previous = None
_UNAVAILABLE = (OSError, ValueError, AttributeError, OverflowError, ctypes.ArgumentError)


class _Performance(ctypes.Structure):
    """Win32 PERFORMANCE_INFORMATION. Commit counters are system-wide page counts."""
    _fields_ = [
        ("size", ctypes.c_uint32),
        ("committed", ctypes.c_size_t), ("limit", ctypes.c_size_t),
        ("peak", ctypes.c_size_t), ("physical", ctypes.c_size_t),
        ("available", ctypes.c_size_t), ("cache", ctypes.c_size_t),
        ("kernel", ctypes.c_size_t), ("paged", ctypes.c_size_t),
        ("nonpaged", ctypes.c_size_t), ("page_size", ctypes.c_size_t),
        ("handles", ctypes.c_uint32), ("processes", ctypes.c_uint32),
        ("threads", ctypes.c_uint32),
    ]


def _memory(kernel):
    row = _Performance()
    row.size = ctypes.sizeof(row)
    if not kernel.K32GetPerformanceInfo(ctypes.byref(row), row.size):
        return None, None
    size = row.page_size
    if not 4096 <= size <= 65536 or size & (size - 1):
        return None, None
    ram = commit = None
    if 0 < row.physical <= _MAX_BYTES // size and row.available <= row.physical:
        ram = row.available * size
    if 0 < row.limit <= _MAX_BYTES // size and row.committed <= row.limit:
        commit = (row.limit - row.committed) * size
    return ram, commit


def _cpu(kernel):
    """Use consecutive observations, never sleep or average across a long gap."""
    global _previous
    with _cpu_lock:
        previous, _previous = _previous, None
        # GetSystemTimes is scoped to the calling group on large Windows hosts.
        if kernel.GetActiveProcessorGroupCount() != 1:
            return None
        idle, system, user = ctypes.c_uint64(), ctypes.c_uint64(), ctypes.c_uint64()
        if not kernel.GetSystemTimes(ctypes.byref(idle), ctypes.byref(system), ctypes.byref(user)):
            return None
        now = time.monotonic()
        current = now, idle.value, system.value, user.value
        if idle.value > system.value:
            return None
        _previous = current
        if previous is None or not 0 < now - previous[0] <= 20:
            return None
        if now - previous[0] < 0.1:
            _previous = previous
            return None
        # Windows includes idle time in the kernel counter.
        idle_delta = idle.value - previous[1]
        kernel_delta = system.value - previous[2]
        user_delta = user.value - previous[3]
        total = kernel_delta + user_delta
        if not 0 <= idle_delta <= kernel_delta or user_delta < 0 or not total:
            return None
        return round(100 * (total - idle_delta) / total)


def _disk_free(kernel):
    """Use caller-available space at the existing data directory, never its parent."""
    path = PureWindowsPath(settings.data_dir)
    if (not path.is_absolute() or len(path.drive) != 2 or not path.drive[0].isascii()
            or not path.drive[0].isalpha() or '..' in path.parts or len(path.parts) > 64):
        return None
    if kernel.GetDriveTypeW(path.anchor) != 3:  # DRIVE_FIXED
        return None
    # Reject a missing directory, file, junction or other reparse point before
    # following the path into a redirected volume.
    for directory in (*reversed(path.parents), path):
        attrs = kernel.GetFileAttributesW(str(directory))
        if not attrs & 0x10 or attrs & 0x400:
            return None
    free, total = ctypes.c_uint64(), ctypes.c_uint64()
    if (kernel.GetDiskFreeSpaceExW(str(path), ctypes.byref(free), ctypes.byref(total), None)
            and 0 < total.value <= _MAX_BYTES and free.value <= total.value):
        return free.value
    return None


def _bounded_disk(kernel):
    # A stalled driver must not hold up the dashboard or exhaust the thread pool.
    # The one outstanding probe owns its result and cannot publish it after timeout.
    if not _disk_busy.acquire(blocking=False):
        return None
    value = None

    def probe():
        nonlocal value
        try:
            value = _disk_free(kernel)
        except _UNAVAILABLE:
            pass
        finally:
            _disk_busy.release()

    try:
        worker = threading.Thread(target=probe, daemon=True)
        worker.start()
    except (RuntimeError, OSError):
        _disk_busy.release()
        return None
    worker.join(_DISK_WAIT)
    return None if worker.is_alive() else value


def _kernel():
    return ctypes.windll.kernel32 if os.name == "nt" else None


def sample() -> dict[str, int | None]:
    """Return local measurements only. None means unsupported or unverified."""
    result = dict(available_bytes=None, commit_free_bytes=None, cpu_percent=None, disk_free_bytes=None)
    try:
        kernel = _kernel()
    except _UNAVAILABLE:
        return result
    if kernel is None:
        return result
    try:
        result["available_bytes"], result["commit_free_bytes"] = _memory(kernel)
    except _UNAVAILABLE:
        pass
    try:
        result["cpu_percent"] = _cpu(kernel)
    except _UNAVAILABLE:
        pass
    result["disk_free_bytes"] = _bounded_disk(kernel)
    return result
