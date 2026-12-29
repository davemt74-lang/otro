"""Exclude private packages before public metadata, conversion or generic indexing."""
import os
from pathlib import Path
import re
import stat

_RESERVED = re.compile(
    r"(?:^|[/\\])(?:private-r7|gnm-owner-r7|gnm-packs-r7|worker-r7|vp3-vault|vp3-staging)[. ]*(?:[/\\]|$)|\.vp3[but]?(?:[. :/\\?#]|$)", re.I
)


def private_media_path(path: object) -> bool:
    return _RESERVED.search(str(path)) is not None


def private_media_bytes(data: bytes) -> bool:
    # Reserve the family even for truncated, unsupported and renamed copies.
    return data[:4] in (b"VP3M", b"VP3B", b"VP3P", b"VP3L", b"VP3U")


def public_file(path: Path) -> bool:
    """Check only the signature, never the album or license. Deny ambiguous files."""
    try:
        info = path.lstat()
        if private_media_path(path) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return False
        with path.open("rb", buffering=0) as stream:
            before = os.fstat(stream.fileno())
            signature = stream.read(4)
            after = path.lstat()
            return (os.path.samestat(info, before) and os.path.samestat(info, after)
                    and info.st_mtime_ns == after.st_mtime_ns and len(signature) == min(before.st_size, 4)
                    and not private_media_bytes(signature))
    except (OSError, RuntimeError, ValueError):
        return False


def public_index_item(root, relative):
    """A restored database is insufficient evidence for publishing a title."""
    try:
        base = Path(root)
        name = Path(relative)
        if not base.is_absolute() or name.is_absolute() or ".." in name.parts:
            return False
        candidate = base/name
        return candidate.resolve(strict=True) == candidate and public_file(candidate)
    except (OSError, RuntimeError, ValueError, TypeError):
        return False
