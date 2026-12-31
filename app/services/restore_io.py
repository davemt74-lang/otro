"""Durable, same-volume restore operations. No path is supplied by a journal."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path

from ..config import settings
from . import backups


def present(path: Path) -> bool:
    try:
        backups._local_stat(path)
    except FileNotFoundError:
        return False
    return True


def sync_dir(directory: Path) -> None:
    if os.name != "nt":
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def sync_file(path: Path) -> None:
    # Windows FlushFileBuffers requires write access.
    with path.open("rb+" if os.name == "nt" else "rb") as stream:
        os.fsync(stream.fileno())


def move(source: Path, target: Path, *, replace: bool = False) -> None:
    if not replace and present(target):
        raise backups.BackupError("Restore destination is occupied. Preserve both generations.")
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        rename = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
        rename.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
        rename.restype = wintypes.BOOL
        if not rename(str(source), str(target), 8 | int(replace)):  # WRITE_THROUGH, no cross-volume copy
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        os.replace(source, target)
        sync_dir(target.parent)
        if source.parent != target.parent:
            sync_dir(source.parent)


def write_json(path: Path, payload: dict) -> None:
    encoded = json.dumps(payload, sort_keys=True, allow_nan=False, ensure_ascii=False).encode("utf-8")
    if len(encoded) > 2 * 1024 * 1024:
        raise backups.BackupError("Recovery metadata exceeds the restart limit.")
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    with tmp.open("xb") as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
    move(tmp, path, replace=True)


def digest(path: Path, *, flush: bool = False) -> str | None:
    """Fingerprint both file content and every relative name, including empty directories."""
    if not present(path):
        return None
    h = hashlib.sha256()
    volume = settings.data_dir.stat().st_dev

    def add(entry: Path) -> None:
        info = backups._local_stat(entry)
        if info.st_dev != volume:
            raise backups.BackupError("A restore store crosses a volume boundary.")
        name = entry.relative_to(path).as_posix().encode("utf-8")
        h.update(len(name).to_bytes(8, 'big') + name)
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            if flush:
                sync_file(entry)
            h.update(b"f" + bytes.fromhex(backups._sha256_path(entry)))
        elif stat.S_ISDIR(info.st_mode):
            h.update(b"d")
            for child in sorted(entry.iterdir(), key=lambda p: p.name):
                add(child)
            if flush:
                sync_dir(entry)
        else:
            raise backups.BackupError("Linked or non-regular restore data requires review.")

    add(path)
    return h.hexdigest()


_server_root = None


def owns_runtime() -> bool:
    return _server_root == (os.getpid(), settings.data_dir)


@contextmanager
def writer_lease(*, serving: bool = False):
    """Never allow a swap concurrently with the ASGI lifespan, even in another process."""
    root = settings.data_dir
    root.mkdir(parents=True, exist_ok=True)
    lock = root / ".restore-writer.lock"
    if present(lock) and not lock.is_file():
        raise backups.BackupError("Cannot verify the runtime lock.")
    with lock.open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise backups.BackupError("The runtime is still active. Stop all writers first.", 409) from exc
        global _server_root
        if serving:
            _server_root = (os.getpid(), root)
        try:
            yield
        finally:
            if serving:
                _server_root = None
