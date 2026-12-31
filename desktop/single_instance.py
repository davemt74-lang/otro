from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

ERROR_ALREADY_EXISTS = 183


class SingleInstance:
    """Retain the tray mutex and also exclude other logon sessions on the same data root."""

    def __init__(self, data_dir: str | Path, *, supervisor: bool = False, supervised_worker: bool = False):
        # A regular launch takes the same admission lock as a supervisor.
        # The latter keeps it between workers, including crash backoff. Only
        # a worker admitted by the supervisor can skip this outer lock.
        self._admission = None if supervisor or supervised_worker else SingleInstance(data_dir, supervisor=True)
        normalized = os.path.normcase(os.path.abspath(str(data_dir)))
        digest = hashlib.sha256(normalized.encode("utf-8", "surrogatepass")).hexdigest()[:20]
        self.name = f"Local\\HomeServer-{digest}" + ("-supervisor" if supervisor else "")
        self._handle = None
        self._fd: int | None = None
        self._path = Path(data_dir) / "runtime" / ("supervisor.lock" if supervisor else "instance.lock")

    @classmethod
    def existing_supervisor(cls, data_dir: str | Path) -> bool:
        """Windows stop-only check. A negative result never grants admission.

        An explicit background launch can be rejected without inspecting
        SQLite sidecars while the active worker is writing them. Never create
        a mutex, installation or file as part of this probe.
        """
        if os.name != "nt" or not data_dir or not Path(data_dir).is_absolute():
            return False
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.OpenMutexW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        name = cls(data_dir, supervisor=True).name
        handle = kernel.OpenMutexW(0x00100000, False, name)  # SYNCHRONIZE
        if not handle:
            return False
        kernel.CloseHandle(handle)
        return True

    def acquire(self) -> bool:
        if self._fd is not None:
            return False
        if self._admission and not self._admission.acquire():
            return False
        try:
            acquired = self._acquire_lock()
        except BaseException:
            self.release()
            raise
        if not acquired:
            self.release()
        return acquired

    def _acquire_lock(self) -> bool:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            self._handle = kernel32.CreateMutexW(None, False, self.name)
            if not self._handle:
                raise OSError(ctypes.get_last_error(), "CreateMutexW failed")
            if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
                return False

        # OS locks are dropped even on abrupt death. Never unlink the lock
        # file: a late opener must not acquire a new inode in parallel.
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if self._path.is_symlink() or getattr(self._path, "is_junction", lambda: False)():
            raise OSError("Redirected instance lock")
        self._fd = os.open(self._path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        info = os.fstat(self._fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Invalid instance lock")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            return False
        return True

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        if self._handle is not None:
            import ctypes
            close = ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle
            close.argtypes = [ctypes.c_void_p]
            close(self._handle)
            self._handle = None
        if self._admission:
            self._admission.release()

    def __enter__(self) -> "SingleInstance":
        if not self.acquire():
            raise RuntimeError("HomeServer is already running for this data directory")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
