"""Exclude private packages before public metadata, conversion or generic indexing."""
import json
import os
from urllib.parse import unquote
from pathlib import Path
import re
import stat

_RESERVED = re.compile(
    r"(?:^|[/\\])(?:private-r7|gnm-owner-r7|gnm-packs-r7|worker-r7|vp3-vault|vp3-staging|vp3-owner|vp3-recovery|(?:unit|dispatch)\.private|(?:unlock-secret|owner-receipt|vp3-receipt)\.txt)[. ]*(?:[/\\]|$)|\.vp3[butmpl]?(?:[. :/\\?#]|$)", re.I
)


def private_media_path(path: object) -> bool:
    return _RESERVED.search(unquote(unquote(str(path)))) is not None


def private_media_bytes(data: bytes) -> bool:
    # Reserve the family even for truncated, unsupported and renamed copies.
    return (data[:4] in (b"VP3M", b"VP3B", b"VP3P", b"VP3L", b"VP3U", b"VP3T")
            or data.startswith(b"\x84\x65trust"))  # canonical signed trust tuple


# A file sample must include the complete 43-character owner secret if present.
# Never pass the value to a log or attempt to use the credential.
def private_file_prefix(data: bytes) -> bool:
    return private_media_bytes(data) or bool(re.fullmatch(rb"[a-zA-Z0-9_-]{43}\r?\n?", data))


_PRIVATE_FIELDS = frozenset("""
    listenerid listenerbackup listenersecret listenergrant listenerprivatekey devicegrant
    ownersecret ownerbackup ownergrant unlocksecret recoverysecret recoverykey purchaseproof
    ownerreceipt purchasereceipt privatereceipt privategrant licensekey licensematerial wrappedkey trustsnapshot
    vp3receipt vp3grant vp3backup vp3license vp3listener vp3unit vp3secret vp3owner vp3recovery
""".split())


def private_record(value, field="", level=0) -> bool:
    """Refuse the whole structured record, including its label and identifiers."""
    if level > 32 or (value is not None and value != "" and field.lower().replace("_", "").replace("-", "") in _PRIVATE_FIELDS):
        return True
    if isinstance(value, dict):
        if "receipt" in value and value.keys() & {"listener", "unit", "edition", "backup", "unlock", "recipient"}:
            return True
        return any(private_record(item, str(key), level + 1) for key, item in value.items())
    if isinstance(value, list):
        return any(private_record(item, "", level + 1) for item in value)
    if not isinstance(value, str):
        return False
    if field in ("kind", "file_type", "content_type") and value.strip(" .").lower() in (
            "vp3", "vp3b", "vp3u", "vp3t", "vp3m", "vp3p", "vp3l", "vp3_receipt", "owned_music"):
        return True
    if private_media_bytes(value[:8].encode("utf-8", "replace")):
        return True
    if field.lower().endswith(("path", "name", "title", "uri", "url", "file", "attachment", "source_id")) and private_media_path(value):
        return True
    if field.endswith("_json") or field == "metadata" or value.startswith(("{", "[")):
        try:
            nested = json.loads(value)
        except RecursionError:
            return True
        except ValueError:
            return False
        return isinstance(nested, (dict, list)) and private_record(nested, "", level + 1)
    return False


def public_file(path: Path) -> bool:
    """Check only the signature, never the album or license. Deny ambiguous files."""
    try:
        info = path.lstat()
        if private_media_path(path) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return False
        with path.open("rb", buffering=0) as stream:
            before = os.fstat(stream.fileno())
            signature = stream.read(64)
            after = path.lstat()
            return (os.path.samestat(info, before) and os.path.samestat(info, after)
                    and info.st_mtime_ns == after.st_mtime_ns and len(signature) == min(before.st_size, 64)
                    and not private_file_prefix(signature))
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
