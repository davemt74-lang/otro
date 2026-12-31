"""Exclude private packages before public metadata, conversion or generic indexing."""
import json
import os
from urllib.parse import unquote
from pathlib import Path
import re
import stat

_RESERVED = re.compile(
    r"(?:^|[/\\])(?:private-r7|music-history-r7|gnm-owner-r7|gnm-packs-r7|worker-r7|"
    r"vp3-vault|vp3-staging|vp3-owner|vp3-recovery|(?:unit|dispatch)\.private|"
    r"(?:unlock-secret|recovery-secret|test-secret|owner-receipt|vp3-receipt|owner-[a-f0-9]{32}-v[0-9]+)"
    r"(?: ?\([0-9]+\)| [0-9]+)?\.txt)(?:[. :/\\?#]|$)|\.vp3[bcutmplr]?(?:[. :/\\?#]|$)", re.I
)


def private_media_path(path: object) -> bool:
    return _RESERVED.search(unquote(unquote(str(path)))) is not None


def private_media_bytes(data: bytes) -> bool:
    # Reserve the family even for truncated, unsupported and renamed copies.
    return (data[:4] in (b"VP3M", b"VP3B", b"VP3P", b"VP3L", b"VP3U", b"VP3T", b"VP3R", b"VP3C")
            or re.match(rb"(?:\xef\xbb\xbf)?[ \r\n\t]*VP3R/", data[:64]) is not None
            or data.startswith((b"\x84\x65trust", b"\x84\x6erecovery-proof", b"\x84\x71recovery-incident")))


# A file sample must include the complete 43-character owner secret if present.
# Never pass the value to a log or attempt to use the credential.
def private_file_prefix(data: bytes) -> bool:
    return private_media_bytes(data) or bool(re.fullmatch(rb"[a-zA-Z0-9_-]{43}\r?\n?", data))


_PRIVATE_FIELDS = frozenset("""
    listenerid listenerbackup listenersecret listenergrant listenerprivatekey devicegrant
    ownersecret ownerbackup ownergrant unlocksecret recoverysecret recoverykey purchaseproof
    ownerreceipt purchasereceipt privatereceipt privategrant licensekey licensematerial wrappedkey trustsnapshot
    vp3retry ownerretry vp3receipt vp3grant vp3backup vp3license vp3listener vp3unit vp3secret vp3owner vp3recovery
""".split())


def private_media_type(value: object) -> bool:
    return str(value).partition(";")[0].strip(" .").lower() in (
        "vp3", "vp3b", "vp3c", "vp3u", "vp3t", "vp3m", "vp3p", "vp3l", "vp3r",
        "vp3_receipt", "vp3_retry", "owned_music", "application/vnd.vp3.receipt", "application/vnd.vp3.retry")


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
    key = field.lower().replace("_", "").replace("-", "")
    if (key in ("filetype", "kind", "contenttype", "mime", "mimetype", "mediatype")
            or (key == "type" and "/" in value)) and private_media_type(value):
        return True
    if private_media_bytes(value[:64].encode("utf-8", "replace")):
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
        # A drive-relative name or rooted Windows path can replace the
        # approved root even when Path.is_absolute() is false.
        if not base.is_absolute() or name.anchor or ".." in name.parts:
            return False
        candidate = base/name
        return candidate.resolve(strict=True) == candidate and public_file(candidate)
    except (OSError, RuntimeError, ValueError, TypeError):
        return False
