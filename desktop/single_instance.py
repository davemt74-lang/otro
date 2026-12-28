from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

ERROR_ALREADY_EXISTS = 183


class SingleInstance:
    """Retain the tray mutex and also exclude other logon sessions on the same data root."""

    def __init__(self, data_dir: str | Path, *, supervisor: bool = False):
        normalized = os.path.normcase(os.path.abspath(str(data_dir)))
        digest = hashlib.sha256(normalized.encode("utf-8", "surrogatepass")).hexdigest()[:20]
        self.name = f"Local\\HomeServer-{digest}" + ("-supervisor" if supervisor else "")
        self._handle = None
        self._fd: int | None = None
        self._path = Path(data_dir) / "runtime" / ("supervisor.lock" if supervisor else "instance.lock")

    def acquire(self) -> bool:
        if self._fd is not None:
            return False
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
                self.release()
                return False

        # OS locks are dropped even on abrupt death. Never unlink the lock
        # file: a late opener must not acquire a new inode in parallel.
        try:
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
                self.release()
                return False
            return True
        except BaseException:
            self.release()
            raise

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

    def __enter__(self) -> "SingleInstance":
        if not self.acquire():
            raise RuntimeError("HomeServer is already running for this data directory")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
