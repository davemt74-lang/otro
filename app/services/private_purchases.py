"""H2 quarantine for owner-approved, opaque purchases. No player or format parser.

The trusted host supplies the dedicated offline reader and its current authority.
Neither can be loaded from a package or a recovery kit. A reference is a current
decision from that authority, never a grant made by this module. Kit recovery
restores only immutable ciphertext. It cannot install trust or enable playback.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from functools import wraps
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import struct
from typing import Protocol

from ..config import settings
from .private_history import _blob, _directory, _install, _json, _open, _owner, _seal
from .restore_io import sync_dir

_MAX_PACKAGE = 256 * 1024 * 1024
_MAX_COMPANION = 2 * 1024 * 1024
_ALLOWED = {"inventory", "trust_record", "playlist", "authorized_history"}
_MAX_SEALED = _MAX_PACKAGE + _MAX_COMPANION * len(_ALLOWED) + 8192
_DIGEST = re.compile("[0-9a-f]{64}")


class PurchaseError(RuntimeError):
    pass


@dataclass(frozen=True, repr=False)
class PurchaseRef:
    owner: str
    generation: int
    original_sha256: str
    reader_sha256: str
    companions_sha256: str


def companions_digest(companions: dict[str, bytes]) -> str:
    """Pin inventory and optional separately authorized opaque records as a set."""
    if not companions.keys() <= _ALLOWED or "inventory" not in companions:
        raise PurchaseError("Unapproved purchase records.")
    if any(type(b) is not bytes or not 0 < len(b) <= _MAX_COMPANION for b in companions.values()):
        raise PurchaseError("Invalid purchase records.")
    return sha256(_json({n: sha256(b).hexdigest() for n, b in companions.items()})).hexdigest()


class DedicatedReader(Protocol):
    """Trusted process dependency. No user-selectable plugin or generic file consumer."""

    def current_approval(self, owner: str, original_sha256: str, action: str) -> PurchaseRef | None: ...
    def accepts(self, ref: PurchaseRef, original: bytes, companions: dict[str, bytes]) -> bool: ...
    def open_offline(self, ref: PurchaseRef, original: bytes) -> bool: ...


def _private_errors(method):
    # Do not echo a path, title, reader diagnostic or owner identity to a caller.
    @wraps(method)
    def protected(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except Exception:
            raise PurchaseError("Private purchase unavailable. Keep the original and its kit.") from None
    return protected


class PurchaseArchive:
    """One immutable encrypted archive member per approved purchase revision."""

    def __init__(self, owner: str, archive_key: bytes, *, reader: DedicatedReader | None = None):
        if type(archive_key) is not bytes or len(archive_key) != 32:
            raise PurchaseError("A dedicated owner key is required.")
        self._owner = _owner(owner)
        self._key = archive_key
        self._reader = reader
        self.root = settings.data_dir / "private-r7" / "purchases"

    def _approve(self, ref: PurchaseRef, action: str) -> bytes:
        if (self._reader is None or type(ref) is not PurchaseRef or _owner(ref.owner) != self._owner
                or type(ref.generation) is not int or not 0 < ref.generation < 2**63
                or any(not _DIGEST.fullmatch(d) for d in
                       (ref.original_sha256, ref.reader_sha256, ref.companions_sha256))):
            raise PurchaseError()
        current = self._reader.current_approval(ref.owner, ref.original_sha256, action)
        if type(current) is not PurchaseRef or current != ref:
            raise PurchaseError()
        return sha256(_json(asdict(ref))).digest()

    def _pack(self, ref: PurchaseRef, original: bytes, companions: dict[str, bytes]) -> bytes:
        if (not 0 < len(original) <= _MAX_PACKAGE or sha256(original).hexdigest() != ref.original_sha256
                or companions_digest(companions) != ref.companions_sha256
                or self._reader.accepts(ref, original, companions.copy()) is not True):
            raise PurchaseError()
        sizes = _json({n: len(b) for n, b in companions.items()})
        return (struct.pack(">I", len(sizes)) + sizes +
                b"".join(companions[n] for n in sorted(companions)) + original)

    def _unpack(self, ref: PurchaseRef, data: bytes) -> bytes:
        # This framing belongs solely to encrypted HomeServer storage. The .vp3
        # member itself is passed unchanged to the separately authorized reader.
        offset = 4 + int.from_bytes(data[:4], "big")
        if offset > 4096:
            raise PurchaseError()
        companions = {}
        for name, size in json.loads(data[4:offset]).items():
            companions[name] = data[offset:offset + size]
            offset += size
        original = data[offset:]
        if self._pack(ref, original, companions) != data:
            raise PurchaseError()
        return original

    def _path(self, binding: bytes) -> Path:
        _directory(self.root)
        return self.root / (binding.hex() + ".sealed")

    def _read(self, ref: PurchaseRef, binding: bytes) -> tuple[bytes, bytes]:
        encrypted = _blob(self._path(binding), _MAX_SEALED)
        data = _open(self._key, b"owned-archive" + binding, encrypted)
        return data, self._unpack(ref, data)

    def _store(self, ref: PurchaseRef, data: bytes, action: str) -> None:
        binding = self._approve(ref, action)
        _directory(self.root.parent)  # never initialize the private store here
        self.root.mkdir(mode=0o700, exist_ok=True)
        path = self._path(binding)
        sync_dir(self.root.parent)
        if not path.exists():
            if shutil.disk_usage(self.root).free < len(data) + 32 * 1024 * 1024:
                raise PurchaseError()
            # Publish without replacement even if another process preserved
            # this revision concurrently. A failed attempt never removes a kit.
            staged = self.root / (secrets.token_hex(24) + ".staging")
            _install(staged, _seal(self._key, b"owned-archive" + binding, data))
            self._approve(ref, action)
            os.link(staged, path)
            staged.unlink()
            sync_dir(self.root)
        if self._read(ref, binding)[0] != data:
            raise PurchaseError()
        self._approve(ref, action)

    @_private_errors
    def preserve(self, ref: PurchaseRef, source: Path, *, companions: dict[str, bytes]) -> None:
        """Require current approval, no link traversal and an exact, stable source."""
        self._approve(ref, "preserve")
        if source.suffix.casefold() != ".vp3":
            raise PurchaseError()
        _directory(source.parent)
        original = _blob(source, _MAX_PACKAGE)
        data = self._pack(ref, original, dict(companions))
        _directory(source.parent)
        if _blob(source, _MAX_PACKAGE) != original:
            raise PurchaseError()
        self._store(ref, data, "preserve")

    @_private_errors
    def open_offline(self, ref: PurchaseRef) -> None:
        binding = self._approve(ref, "open_offline")
        _, original = self._read(ref, binding)
        self._approve(ref, "open_offline")
        if self._reader.open_offline(ref, original) is not True:
            raise PurchaseError()

    def _kit_scope(self, ref: PurchaseRef, action: str, unlock: bytes) -> bytes:
        if type(unlock) is not bytes or len(unlock) != 32 or unlock == self._key:
            raise PurchaseError()
        return b"owned-kit" + self._approve(ref, action)

    @_private_errors
    def export_kit(self, ref: PurchaseRef, *, unlock: bytes) -> bytes:
        scope = self._kit_scope(ref, "export_kit", unlock)
        data, _ = self._read(ref, self._approve(ref, "export_kit"))
        self._approve(ref, "export_kit")
        return _seal(unlock, scope, data)

    @_private_errors
    def restore_kit(self, ref: PurchaseRef, kit: bytes, *, unlock: bytes) -> None:
        scope = self._kit_scope(ref, "restore_kit", unlock)
        if type(kit) is not bytes or len(kit) > _MAX_SEALED:
            raise PurchaseError()
        data = _open(unlock, scope, kit)
        self._unpack(ref, data)
        self._store(ref, data, "restore_kit")
