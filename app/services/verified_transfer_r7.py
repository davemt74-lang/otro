"""Resumable byte copies. A received file is never a license or an offline-play receipt.

The caller supplies a freshly verified manifest, destination and current scope
on every attempt. The sender owns its original. Only a receipt from a complete
readback confirms a local copy. There is no delete-source operation.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
import tempfile

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import private_store as storage
from .private_media_policy import private_file_prefix

BLOCK = 1024 * 1024
MAX = 4 * 1024**3
_TAGGED = 12 + 16


@dataclass(frozen=True)
class Copy:
    owner: str
    recipient: str
    source: str
    revision: str
    authority: str
    digest: str
    length: int

    def binding(self):
        if (any(type(value) is not str or not 1 <= len(value) <= 512 for value in
                (self.owner, self.recipient, self.source, self.revision, self.authority))
                or type(self.digest) is not str or not re.fullmatch('[0-9a-f]{64}', self.digest)
                or type(self.length) is not int or not 0 <= self.length <= MAX):
            raise storage.Refused("invalid_transfer")
        return storage._json(["workspace-copy-r7", vars(self)])


def _allow(allowed):
    if allowed() is not True:
        raise storage.Refused("transfer_denied")


def _fetch(fetch, offset, length, allowed):
    _allow(allowed)
    chunk = fetch(offset)
    _allow(allowed)
    if type(chunk) is not bytes or len(chunk) != min(BLOCK, length-offset):
        raise storage.Refused("invalid_block")
    if offset == 0 and private_file_prefix(chunk):
        raise storage.Refused("private_package")
    return chunk


def use_once(offer: Copy, fetch, allowed):
    """Memory-only default for temporary drafts. Never return a saved receipt."""
    offer.binding()
    if offer.length > 16 * BLOCK:
        raise storage.Refused("draft_too_large")
    data = b"".join(_fetch(fetch,i,offer.length,allowed)
                    for i in range(0,offer.length,BLOCK) or [0])
    if storage._digest(data) != offer.digest:
        raise storage.Unavailable("invalid_digest")
    _allow(allowed)
    return {"status":"use_once", "content":data, "available_offline":False}


def verified(path, digest, size):
    try:
        identity = storage._safe(path, directory=False)
    except FileNotFoundError:
        return False
    with path.open("rb") as handle:
        stat = os.fstat(handle.fileno())
        if private_file_prefix(handle.read(64)):
            return False
        handle.seek(0)
        return (identity == [stat.st_dev, stat.st_ino] and size == stat.st_size
                and hashlib.file_digest(handle, "sha256").hexdigest() == digest
                and storage._safe(path, directory=False) == identity)


def _sync(root):
    if os.name != "nt":
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _resume(part, offer, box, binding):
    """Return only authenticated whole blocks. Discard an interrupted suffix."""
    offset = 0
    while offset < offer.length:
        size = min(BLOCK, offer.length-offset)
        record = part.read(size+_TAGGED)
        if not record:
            break
        if len(record) == size+_TAGGED:
            try:
                box.decrypt(record[:12], record[12:], binding + offset.to_bytes(8, "big"))
            except InvalidTag:
                pass
            else:
                offset += size
                continue
        part.seek(-len(record), 1)
        break
    part.truncate()
    return offset


def save_copy(root: Path, offer: Copy, fetch, allowed, commit_lock, *, stage_key: bytes):
    """Explicit save, serialized by the caller's transfer worker.

    Only ordinary approved workspace files belong here. The encrypted resume
    slot is reusable by exactly one account, device, revision and grant. The
    final digest-named copies of two different edits cannot overwrite each other.
    """
    binding = offer.binding()
    _allow(allowed)
    if type(stage_key) is not bytes or len(stage_key) != 32:
        raise storage.Refused("missing_stage_key")
    box = AESGCM(stage_key)
    identity = storage._safe(root, directory=True)
    target = root / offer.digest
    receipt = {"status":"saved", "sha256":offer.digest, "size_bytes":offer.length,
               "available_offline":False}
    if verified(target, offer.digest, offer.length):
        with commit_lock:
            _allow(allowed)
            return receipt
    # Deterministic name for this source only. A new revision, account or grant
    # cannot authenticate any old block. No URL, session token or title on disk.
    part = root / (".resume-" + storage._digest(offer.source.encode()) + ".part")
    try:
        previous = storage._safe(part, directory=False)
    except FileNotFoundError:
        previous = None
    with part.open("r+b" if previous else "x+b") as pending:
        stat = os.fstat(pending.fileno())
        part_id = [stat.st_dev, stat.st_ino]
        if (previous and previous != part_id) or storage._safe(part, directory=False) != part_id:
            raise storage.Unavailable("transfer_changed")
        offset = _resume(pending, offer, box, binding)
        remaining = offer.length-offset
        if shutil.disk_usage(root).free < offer.length + remaining + _TAGGED*((remaining+BLOCK-1)//BLOCK):
            raise storage.Unavailable("space_required")
        # The last packet's source authorization can expire before publication.
        # Re-fetch it on a full-length restart instead of trusting a previous run.
        if offset == offer.length and offset:
            offset = ((offset-1)//BLOCK)*BLOCK
            pending.seek(offset + _TAGGED*(offset//BLOCK))
            pending.truncate()
        for start in range(offset, offer.length, BLOCK) if offer.length else [0]:
            block = _fetch(fetch, start, offer.length, allowed)
            if (storage._safe(root, directory=True) != identity
                    or storage._safe(part, directory=False) != part_id):
                raise storage.Unavailable("transfer_changed")
            nonce = os.urandom(12)
            pending.write(nonce + box.encrypt(nonce, block, binding + start.to_bytes(8, "big")))
            pending.flush()
            os.fsync(pending.fileno())
        _allow(allowed)
        pending.seek(0)
        fd, tmp = tempfile.mkstemp(prefix=".verify-", dir=root)
        staged = Path(tmp)
        try:
            total = 0
            digest = hashlib.sha256()
            with os.fdopen(fd, "wb") as output:
                for start in range(0, offer.length, BLOCK) if offer.length else [0]:
                    packet = pending.read(min(BLOCK, offer.length-start)+_TAGGED)
                    data = box.decrypt(packet[:12], packet[12:], binding + start.to_bytes(8, "big"))
                    digest.update(data)
                    total += output.write(data)
                output.flush()
                os.fsync(output.fileno())
            if total != offer.length or digest.hexdigest() != offer.digest or pending.read(1):
                pending.truncate(0)
                raise storage.Unavailable("invalid_digest")
            if not verified(staged, offer.digest, offer.length):
                raise storage.Unavailable("invalid_readback")
            with commit_lock:
                if (storage._safe(root, directory=True) != identity
                        or storage._safe(part, directory=False) != part_id):
                    raise storage.Unavailable("transfer_changed")
                _allow(allowed)
                os.replace(staged, target)
                _sync(root)
        finally:
            staged.unlink(missing_ok=True)
    if not verified(target, offer.digest, offer.length):
        raise storage.Unavailable("invalid_readback")
    with commit_lock:
        _allow(allowed)
        if storage._safe(part, directory=False) == part_id:
            part.unlink()
        return receipt
