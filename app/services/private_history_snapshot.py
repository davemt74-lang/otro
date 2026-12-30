"""Offline, content-only snapshot adapter. No arbitrary database or app-directory backup.

Acquire the H1 exclusive writer lease on the stopped installation. A second
read of the ledger and each external file fences competing changes before
returning a complete in-memory projection. Pass the projection directly to
PrivateHistory.capture. Recovery returns isolated bytes for owner review only.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import io
import json
from pathlib import Path
import re
import sqlite3
import wave

from ..config import settings
from . import backups, restore_content, schema_readiness
from .private_history import HistoryError, _LIMIT, _blob, _check_files, _directory, _epoch, _json, _owner, _stat
from .private_media_policy import private_media_path, private_file_prefix
from .restore_io import writer_lease
from .restore_runtime import guard_normal_start

# Format limits of the owner-consented governed-recordings v1 store. Do not
# import capture services or acquire microphone / camera resources on recovery.
_CLIP_LIMIT = 40 * 1024 * 1024
_TOTAL_LIMIT = 256 * 1024 * 1024
_MAX_AGE = 7 * 86400
_APP_FILE = re.compile(r"([A-Za-z0-9_-]{1,96})/files/([A-Za-z0-9_-]{1,120}\.(?:txt|md|png|jpg|jpeg|pdf|webp|csv))")
_OMIT = re.compile("secret|session|password|token|credential|transcript|reaction|biometric|rawframe|grant", re.I)


def _timestamp(value: str) -> int:
    stamp = datetime.fromisoformat(value)
    return int((stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).timestamp())


def _identity(path: Path) -> tuple:
    info = _stat(path)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _validate_clip(kind: str, body: bytes, duration: int) -> None:
    if kind == "audio":
        try:
            with wave.open(io.BytesIO(body)) as wav:
                frames = wav.getnframes()
                if (frames <= 0 or abs(frames / wav.getframerate() - duration) > 1
                        or len(wav.readframes(frames)) != frames * wav.getnchannels() * wav.getsampwidth()):
                    raise HistoryError("Incomplete recording.")
        except (EOFError, wave.Error, ZeroDivisionError) as exc:
            raise HistoryError("Invalid audio recording.") from exc
        return
    # v1 video is a silent MP4. Reject partial containers and unexpected audio.
    parts = {}
    pos = 0
    while pos < len(body):
        size = int.from_bytes(body[pos:pos+4], "big")
        if size < 8 or pos + size > len(body):
            raise HistoryError("Incomplete video segment.")
        parts[body[pos+4:pos+8]] = (pos+8, pos+size)
        pos += size
    start, end = parts.get(b"moov", (0, 0))
    if (kind != "video" or b"ftyp" not in parts or b"mdat" not in parts
            or parts[b"mdat"][0] >= parts[b"mdat"][1] or b"vide" not in body[start:end]
            or b"soun" in body[start:end]):
        raise HistoryError("Expected an owner-approved silent video segment.")


class _Projection:
    def __init__(self, owner: str, now: int):
        self.owner = owner
        self.now = now
        self.files, self.expiry, self.files_seen = {}, {}, {}
        self.size = 0

    def member(self, path: Path, expected: str, size: int | None = None) -> bytes:
        if not path.is_relative_to(settings.data_dir) or path in self.files_seen:
            raise HistoryError("Duplicate or external file.")
        if private_media_path(path):
            raise HistoryError("Private music files belong in the separate owner kit.")
        _directory(path.parent)
        identity = _identity(path)
        if size is not None and identity[2] != size:
            raise HistoryError("Source length changed.")
        self.size += identity[2]
        if self.size > _LIMIT:
            raise HistoryError("Oversized capture. Preserve the source.")
        body = _blob(path, identity[2])
        if _identity(path) != identity or sha256(body).hexdigest() != expected:
            raise HistoryError("Source revision changed during capture.")
        if private_file_prefix(body):
            raise HistoryError("Private music files belong in the separate owner kit.")
        self.files_seen[path] = identity, expected
        return body

    def verify(self) -> None:
        for path, (identity, expected) in self.files_seen.items():
            _directory(path.parent)
            if (_identity(path) != identity or backups._sha256_path(path) != expected
                    or _identity(path) != identity):
                raise HistoryError("A linked file changed. Keep the previous checkpoint.")

    def record(self, key: str, kind: str, values: dict, blobs: dict[str, bytes] | None = None,
               expires: int | None = None) -> None:
        if expires is not None and expires <= self.now:
            return
        blobs = blobs or {}
        name = f"records/{key}.json"
        if name in self.files:
            raise HistoryError("Duplicate record.")
        receipt = {"kind": kind, "record": key, "owner": self.owner, "deleted": False,
                   "expires_at": expires, "scope": "isolated_owner_review"}
        group = {name: _json({"receipt": receipt, "record": values, "links": sorted(blobs)})}
        group.update({f"files/{key}/{slot}.bin": data for slot, data in blobs.items()})
        self.files.update(group)
        if expires is not None:
            self.expiry.update(dict.fromkeys(group, expires))

    def database_records(self, db: sqlite3.Connection) -> None:
        tombstones = set(db.execute("""SELECT dataset,authority_key FROM federated_record_links
            WHERE authority_source='homeserver' AND tombstoned=1"""))
        documents = {}
        for row in _rows(db, "knowledge_documents"):
            documents.setdefault(row["knowledge_item_id"], []).append(row)
        refs = backups._knowledge_references(db, {"knowledge_documents"})
        for table in ("contacts", "agent_memory", "knowledge_items"):
            dataset, prefix = restore_content._KEYS[table]
            for row in _rows(db, table):
                identity = row["id"]
                if (dataset, prefix + str(identity)) in tombstones:
                    continue
                key = "local_" + table + "_" + str(identity)
                if table == "agent_memory":
                    if _OMIT.search(str(row["memory_key"])) or _OMIT.search(str(row["memory_type"])):
                        continue
                    expires = _timestamp(row["expires_at"]) if row["expires_at"] else None
                    self.record(key, "memory", row, expires=expires)
                elif table == "contacts":
                    self.record(key, "contact", row)
                else:
                    if row["kind"] not in {"document", "note", "text"}:
                        continue
                    assets = json.loads(restore_content._metadata(row.pop("metadata_json"))).get("assets", [])
                    row["documents"] = documents.get(identity, [])
                    if any(private_media_path(item.get(k)) for item in [*row["documents"], *assets]
                           for k in ("stored_name", "original_name")):
                        continue
                    row["assets"] = assets
                    attachments = {}
                    for index, item in enumerate([*row["documents"], *assets]):
                        name = item["stored_name"]
                        size, expected = refs[name]
                        slot = f"attachment_{index}"
                        item["slot"] = slot
                        attachments[slot] = self.member(settings.knowledge_files_dir / name, expected, size)
                    self.record(key, "knowledge", row, attachments)

    def applications(self, db: sqlite3.Connection, approved: dict[str, str]) -> None:
        # A specific owner-approved digest is required. No SQLite, credentials,
        # generic JSON, application settings, code or recursive folder scans.
        for name, expected in sorted(approved.items()):
            path = _APP_FILE.fullmatch(name)
            if not path or _OMIT.search(name):
                raise HistoryError("Unapproved application file type.")
            row = db.execute("""SELECT app_key,installed_version,metadata_json FROM homeserver_apps
                WHERE app_id=? AND owner_key IN ('local_owner',?)
                AND lifecycle_state IN ('installed','running','stopped')""", (path[1], self.owner)).fetchone()
            if not row or not row[1]:
                raise HistoryError("Application registration unavailable.")
            revision = str(json.loads(row[2]).get("data_schema_version") or "1")
            body = self.member(settings.data_dir / "app-data" / name, expected)
            self.record("local_app_" + sha256(name.encode()).hexdigest(), "app_file",
                        {"app": row[0], "version": row[1], "schema": revision,
                         "filename": path[2], "sha256": expected}, {"content": body})

    def recordings(self, db: sqlite3.Connection, approved: dict[str, str]) -> None:
        directory = settings.data_dir / "recordings"
        try:
            _directory(directory)
        except FileNotFoundError:
            partial = 0
        else:
            partial = sum(1 for item in directory.iterdir() if item.name.endswith((".pending.wav", ".pending.mp4")))
        count, size = 0, 0
        for rid, media, seconds, length, digest, created, expiry in db.execute("""
                SELECT recording_id,media_type,duration_seconds,size_bytes,sha256,created_at,delete_after
                FROM governed_recordings ORDER BY created_at,recording_id"""):
            start = _timestamp(created)
            end = min(_timestamp(expiry), start + _MAX_AGE)
            if rid not in approved or end <= self.now:
                continue
            count += 1
            size += length
            if (not re.fullmatch(r"[0-9a-f]{32}", rid) or media not in ("audio", "video")
                    or digest != approved[rid] or not 2 <= seconds <= 30 or not 44 <= length <= _CLIP_LIMIT
                    or count > 25 or size > _TOTAL_LIMIT or start > self.now):
                raise HistoryError("Recording consent, identity or collection limit is invalid.")
            path = directory / (rid + (".wav" if media == "audio" else ".mp4"))
            body = self.member(path, digest, length)
            _validate_clip(media, body, seconds)
            self.record("local_clip_" + rid, "recording", {
                "id": rid, "media_type": media, "duration_seconds": seconds, "created_at": start,
                "delete_after": end, "sha256": digest, "size_bytes": length,
                "audio_approved": media == "audio", "closed": True, "owner_only": True,
            }, {"segment": body}, expires=end)
        self.record("local_recording_inventory", "coverage", {"incomplete_tails": partial})


def _rows(db: sqlite3.Connection, table: str):
    # Existing H1 content allowlist, never SELECT * or a raw database image.
    columns = restore_content._FIELDS[table]
    for row in db.execute(f"SELECT {columns} FROM {table} ORDER BY id"):
        yield dict(zip(columns.split(","), row, strict=True))


def offline_projection(owner: str, *, now: int, ledger=None, approved_app_files: dict[str, str] | None = None,
                       approved_recordings: dict[str, str] | None = None) -> tuple[dict, str, dict]:
    """Return files, source head and expiries for a clean, stopped installation.

    This is a deliberate owner operation. File and clip approvals are mappings
    of specific names or recording IDs to expected SHA-256 values. The caller
    must keep all source locations until the destination confirms capture.
    """
    _owner(owner)
    if not _epoch(now):
        raise HistoryError("Trusted capture time required.")
    root = _directory(settings.data_dir)
    with writer_lease():
        guard_normal_start()
        identity = _identity(settings.db_path)
        before = backups._sha256_path(settings.db_path)
        projection = _Projection(owner, now)
        snapshot = ledger.snapshot(now=now) if ledger is not None else None
        with closing(restore_content._read_only(settings.db_path)) as db:
            if (not schema_readiness.verify_schema(db)["ready"]
                    or db.execute("PRAGMA foreign_key_check").fetchone()):
                raise HistoryError("Database schema is not eligible for capture.")
            projection.database_records(db)
            projection.applications(db, dict(approved_app_files or {}))
            projection.recordings(db, dict(approved_recordings or {}))
        projection.verify()
        if snapshot is not None:
            files, head, expiries = snapshot
            if (ledger.snapshot(now=now)[1] != head or ledger.owner != owner
                    or projection.files.keys() & files.keys()):
                raise HistoryError("Private ledger or owner changed during capture.")
            projection.files.update(files)
            projection.expiry.update(expiries)
        if (_directory(settings.data_dir) != root or _identity(settings.db_path) != identity
                or backups._sha256_path(settings.db_path) != before):
            raise HistoryError("Database generation changed during capture.")
        with closing(restore_content._read_only(settings.db_path)):
            pass  # A new non-empty SQLite sidecar invalidates the offline capture.
        _check_files(projection.files)
        inventory = {k: sha256(v).hexdigest() for k, v in projection.files.items()}
        return projection.files, sha256(_json(inventory)).hexdigest(), projection.expiry
