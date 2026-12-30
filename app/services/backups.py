from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import uuid
import zipfile
import zlib
from contextlib import closing, suppress
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from ..config import settings
from ..database import initialize_database, migration_files

BACKUP_FORMAT = "homeserver-backup-v1"
BACKUP_FORMAT_VERSION = 2
SUPPORTED_BACKUP_FORMAT_VERSIONS = {1, 2}
BACKUP_PREFIX = "HomeServer-Backup-"
BACKUP_SUFFIX = ".zip"
MANIFEST_NAME = "manifest.json"
RESTORE_STATE_NAME = "restore-state.json"
RESTORE_RESULT_NAME = "restore-result.json"
RESTORE_LOCK = threading.RLock()
_METADATA_LIMIT = 1024 * 1024
_STAGE_RESERVE = 2 * _METADATA_LIMIT
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"{prefix}{i}" for prefix in ("COM", "LPT") for i in "123456789¹²³"),
}
WINDOWS_FORBIDDEN_CHARS = set('<>:"|?*')


class BackupError(RuntimeError):
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_now() -> str:
    return _utc_now().isoformat()


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_space(directory: Path, needed: int) -> None:
    if shutil.disk_usage(directory).free < needed + _STAGE_RESERVE:
        raise BackupError("Insufficient free space to stage this backup safely.", 507)


def _sha256_stream_to_file(source: BinaryIO, target: Path, max_bytes: int) -> tuple[int, str]:
    digest = hashlib.sha256()
    total = 0
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb") as output:
        while True:
            chunk = source.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise BackupError(
                    f"Backup upload exceeds the {max_bytes // (1024 * 1024)} MB limit.",
                    status_code=413,
                )
            _check_space(target.parent, len(chunk))
            digest.update(chunk)
            output.write(chunk)
        output.flush()
        os.fsync(output.fileno())
    return total, digest.hexdigest()


def _supported_schema_version() -> int:
    versions = [1, *(version for version, _ in migration_files())]
    return max(versions)


def _sqlite_schema_version(connection: sqlite3.Connection) -> int:
    row = connection.execute("SELECT COALESCE(MAX(version), 1) FROM schema_migrations").fetchone()
    return int(row[0] if row else 1)


def _knowledge_references(connection: sqlite3.Connection, tables: set[str]) -> dict[str, tuple[int, str]]:
    """Link document and recording bytes to their owning rows, independently of the ZIP."""
    refs: dict[str, tuple[int, str]] = {}

    def add(name: str, size: int, digest: str) -> None:
        if (type(size) is not int or size < 0 or not isinstance(digest, str)
                or not SHA256_RE.fullmatch(digest) or name in refs):
            raise BackupError("Invalid or duplicate knowledge file reference.")
        if len(refs) >= settings.max_backup_entries:
            raise BackupError("Too many knowledge file references.")
        refs[name] = (size, digest)

    from .private_media_policy import private_record
    if "knowledge_documents" in tables:
        # Preserve legacy references that predate individual descriptive
        # columns. Select only fixed identifiers and retain all digest checks.
        columns = {row[1].lower() for row in connection.execute("PRAGMA table_info(knowledge_documents)")}
        original_field = "kd.original_name" if "original_name" in columns else "NULL"
        media_field = "kd.media_type" if "media_type" in columns else "NULL"
        for name, size, digest, original, media_type in connection.execute(
            f"""SELECT kd.stored_name, kd.size_bytes, ki.content_hash, {original_field}, {media_field}
                FROM knowledge_documents kd LEFT JOIN knowledge_items ki ON ki.id = kd.knowledge_item_id"""
        ):
            if not isinstance(name, str) or "/" in _safe_member_name(name):
                raise BackupError("Backup contains an invalid stored knowledge-file name.")
            if private_record({"original_name": original, "stored_name": name, "media_type": media_type}):
                raise BackupError("Backup contains reserved private knowledge data.")
            add(name, size, digest)
    if "workspace_sync_snapshots" in tables:
        for (raw,) in connection.execute("SELECT body_json FROM workspace_sync_snapshots"):
            if private_record(json.loads(raw)):
                raise BackupError("Backup contains reserved private workspace data.")
    columns = {row[1].lower() for row in connection.execute("PRAGMA table_info(knowledge_items)")}
    source_field = "source_path" if "source_path" in columns else "NULL"
    prefix_field = "substr(content,1,64)" if "content" in columns else "NULL"
    for raw, source, prefix in connection.execute(
            f"SELECT metadata_json, {source_field}, {prefix_field} FROM knowledge_items"):
        metadata = json.loads(raw or "{}")
        if private_record({"metadata": metadata, "source_path": source, "content": prefix}):
            raise BackupError("Backup contains reserved private knowledge data.")
        if not isinstance(metadata, dict) or not isinstance(metadata.get("assets", []), list):
            raise BackupError("Invalid knowledge attachment metadata.")
        for asset in metadata.get("assets", []):
            name = asset.get("stored_name") if isinstance(asset, dict) else None
            if not isinstance(name, str) or not re.fullmatch(
                r"attachments/[a-f0-9]{32}\.(?:webm|ogg|m4a|mp3|wav)", name
            ):
                raise BackupError("Invalid recording attachment reference.")
            add(name, asset.get("size_bytes"), asset.get("sha256"))
    return refs


def _validate_sqlite_database(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise BackupError("Backup database is missing.")
    try:
        # Staged backups are standalone database snapshots. Never replay a journal
        # or create a WAL sidecar while validating their contents.
        mode = "?mode=ro" if path == settings.db_path else "?mode=ro&immutable=1"
        connection = sqlite3.connect(path.absolute().as_uri() + mode, uri=True)
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.row_factory = sqlite3.Row
        quick = [row[0] for row in connection.execute("PRAGMA quick_check").fetchall()]
        if quick != ["ok"]:
            raise BackupError("Backup database failed SQLite integrity validation.")
        if connection.execute("PRAGMA foreign_key_check").fetchone():
            raise BackupError("Backup database contains foreign-key violations.")
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        required = {"schema_migrations", "agents", "knowledge_items", "paired_apps", "agent_memory"}
        if not required.issubset(tables):
            raise BackupError("Backup database is not a compatible HomeServer database.")
        schema_version = _sqlite_schema_version(connection)
        if schema_version > _supported_schema_version():
            raise BackupError(
                f"Backup schema v{schema_version} is newer than this HomeServer supports "
                f"(v{_supported_schema_version()})."
            )
        refs = _knowledge_references(connection, tables)
        return {"schema_version": schema_version, "referenced_files": sorted(refs), "references": refs}
    except BackupError:
        raise
    except sqlite3.DatabaseError as exc:
        raise BackupError("Backup database could not be opened as SQLite.") from exc
    except (ValueError, TypeError, RecursionError) as exc:
        raise BackupError("Backup database contains invalid metadata.") from exc
    finally:
        try:
            connection.close()  # type: ignore[possibly-undefined]
        except Exception:
            pass


def _snapshot_database(target: Path) -> int:
    target.parent.mkdir(parents=True, exist_ok=True)
    # Do not change journal mode on the live generation to read a snapshot.
    source = sqlite3.connect(settings.db_path.absolute().as_uri() + "?mode=ro", uri=True, timeout=30)
    destination = sqlite3.connect(target)
    try:
        source.backup(destination)
        destination.commit()
    finally:
        destination.close()
        source.close()
    return int(_validate_sqlite_database(target)["schema_version"])


def _copy_knowledge_files(target_root: Path) -> list[Path]:
    copied: list[Path] = []
    source_root = settings.knowledge_files_dir
    if not source_root.exists():
        return copied
    for source in sorted(source_root.rglob("*")):
        if source.is_symlink():
            raise BackupError("Knowledge storage contains a symbolic link; backup was stopped for safety.")
        if not source.is_file():
            continue
        relative = source.relative_to(source_root)
        if relative.parts[0].casefold() == ".incoming":
            # Incomplete uploads and their resumable state are not committed data.
            continue
        target = target_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        copied.append(target)
    return copied


def _manifest_file_entry(root: Path, relative_path: str) -> dict[str, Any]:
    path = root / PurePosixPath(relative_path)
    return {
        "path": relative_path,
        "size": path.stat().st_size,
        "sha256": _sha256_path(path),
    }


def create_backup(reason: str = "manual") -> dict[str, Any]:
    from . import backup_protection

    reason_text = str(reason or "manual").strip().lower()[:80] or "manual"
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.backups_dir.mkdir(parents=True, exist_ok=True)
    if not settings.db_path.exists():
        if reason_text in ("pre-restore", "pre-update-apply"):
            raise BackupError("The original database is unavailable. Restore stopped.")
        initialize_database()

    timestamp = _utc_now().strftime("%Y%m%d-%H%M%SZ")
    filename = f"{BACKUP_PREFIX}{timestamp}-{uuid.uuid4().hex[:8]}{BACKUP_SUFFIX}"
    final_path = settings.backups_dir / filename
    temporary_archive = settings.backups_dir / f".{filename}.part"

    with tempfile.TemporaryDirectory(prefix="homeserver-backup-", dir=settings.data_dir) as temp_name:
        root = Path(temp_name)
        database_path = root / "database" / "homeserver.db"
        schema_version = _snapshot_database(database_path)
        knowledge_root = root / "knowledge" / "files"
        copied_files = _copy_knowledge_files(knowledge_root)

        with closing(sqlite3.connect(database_path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as snapshot:
            policy = snapshot.execute("SELECT include_app_data FROM backup_policy WHERE singleton_id=1").fetchone()
            protection_policy = {"include_app_data": bool(policy[0]) if policy else True}
        app_snapshot = {"archive_paths": [], "apps": [], "bytes": 0, "files": 0}
        if protection_policy["include_app_data"]:
            app_snapshot = backup_protection.snapshot_app_data(root,database_path)

        archive_paths = ["database/homeserver.db"]
        archive_paths.extend(
            f"knowledge/files/{path.relative_to(knowledge_root).as_posix()}"
            for path in copied_files
        )
        archive_paths.extend(app_snapshot["archive_paths"])
        archive_paths = [_safe_member_name(path) for path in archive_paths]
        if len({path.casefold() for path in archive_paths}) != len(archive_paths):
            raise BackupError("Backup storage contains file names that collide on Windows.")
        file_entries = [_manifest_file_entry(root, path) for path in sorted(archive_paths)]
        manifest = {
            "format": BACKUP_FORMAT,
            "format_version": BACKUP_FORMAT_VERSION,
            "created_at": _iso_now(),
            "app_version": settings.version,
            "schema_version": schema_version,
            "reason": reason_text,
            "coverage": {
                "database": True,
                "knowledge_files": True,
                "app_data": bool(protection_policy["include_app_data"]),
                "member_data": "database",
                "security_secrets": False,
                "runtime_state": False,
                "backup_archives": False,
                "restore_staging": False,
                "app_recovery_snapshots": False,
            },
            "apps": app_snapshot["apps"],
            "app_data_bytes": app_snapshot["bytes"],
            "app_data_files": app_snapshot["files"],
            "files": file_entries,
        }
        # Prove the local inventory is restorable before publishing a new
        # recovery point or allowing retention to prune an earlier one.
        metadata = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        if (len(metadata) > _METADATA_LIMIT
                or len(metadata) + sum(entry["size"] for entry in file_entries) > settings.max_backup_uncompressed_bytes):
            raise BackupError("Backup inventory exceeds this HomeServer's restore limits.", 413)
        _validate_manifest_shape(manifest)
        _validate_payload(root, manifest, file_entries)
        _write_new(root / MANIFEST_NAME, metadata)

        try:
            with zipfile.ZipFile(
                temporary_archive,
                "w",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=6,
                allowZip64=True,
            ) as archive:
                archive.write(root / MANIFEST_NAME, MANIFEST_NAME)
                for relative in sorted(archive_paths):
                    archive.write(root / PurePosixPath(relative), relative)
            if temporary_archive.stat().st_size > settings.max_backup_upload_bytes:
                raise BackupError(
                    "Backup archive exceeds this HomeServer's restore-upload safety limit. "
                    "Reduce backup coverage or app data before creating another archive.",
                    413,
                )
            with temporary_archive.open("r+b") as handle:
                os.fsync(handle.fileno())
            # Do not expose the new point or let it evict an older point
            # until the completed ZIP passes the actual restore reader.
            if reason_text not in ("pre-restore", "pre-update-apply"):
                _extract_and_validate_archive(temporary_archive, root / "verified-copy")
            os.replace(temporary_archive, final_path)
        finally:
            temporary_archive.unlink(missing_ok=True)

    result = {
        "name": filename,
        "path": str(final_path),
        "created_at": manifest["created_at"],
        "app_version": manifest["app_version"],
        "schema_version": manifest["schema_version"],
        "reason": manifest["reason"],
        "format_version": manifest["format_version"],
        "file_count": len(file_entries),
        "app_count": len(manifest["apps"]),
        "app_data_files": manifest["app_data_files"],
        "app_data_bytes": manifest["app_data_bytes"],
        "coverage": manifest["coverage"],
        "size_bytes": final_path.stat().st_size,
        "sha256": _sha256_path(final_path),
    }
    if reason_text in ("pre-restore", "pre-update-apply"):
        # An interrupted restore must never evict an earlier recovery point.
        result["retention_deleted_count"] = 0
        return result
    try:
        retention = backup_protection.prune_backups(list_backups(), delete_backup, protect_name=filename)
        result["retention_deleted_count"] = retention["deleted_count"]
        if retention["held"]:
            result["retention_warning"] = "Retention paused. Verify the retained archives and available space."
    except Exception as exc:
        result["retention_deleted_count"] = 0
        result["retention_warning"] = f"Backup succeeded but retention cleanup failed: {type(exc).__name__}"
    return result


def _safe_backup_name(name: str) -> str:
    value = str(name or "").strip()
    if not value or "/" in value or "\\" in value or Path(value).name != value:
        raise BackupError("Invalid backup name.", 404)
    if not value.startswith(BACKUP_PREFIX) or not value.endswith(BACKUP_SUFFIX):
        raise BackupError("Invalid backup name.", 404)
    return value


def backup_path(name: str) -> Path:
    value = _safe_backup_name(name)
    path = settings.backups_dir / value
    if not path.is_file():
        raise BackupError("Backup not found.", 404)
    return path


def restore_limits() -> dict[str, int]:
    """Advertise limits actually used by this installation, including metadata."""
    return {
        "zip_bytes": settings.max_backup_upload_bytes,
        "expanded_bytes": settings.max_backup_uncompressed_bytes,
        "entries": settings.max_backup_entries,
        "manifest_bytes": _METADATA_LIMIT,
    }


def _inspect_archive(archive: zipfile.ZipFile):
    """Share entry, path and size validation between listing and extraction."""
    infos = archive.infolist()
    if len(infos) > settings.max_backup_entries:
        raise BackupError("Backup archive contains too many entries.")
    seen_names: set[str] = set()
    seen_casefold: set[str] = set()
    total_uncompressed = 0
    info_by_name: dict[str, zipfile.ZipInfo] = {}
    for info in infos:
        if info.orig_filename != info.filename:
            raise BackupError("Backup contains an ambiguous archive path.")
        name = _safe_member_name(info.filename.removesuffix("/"))
        folded = name.casefold()
        if name in seen_names or folded in seen_casefold:
            raise BackupError("Backup archive contains duplicate or Windows-colliding paths.")
        seen_names.add(name)
        seen_casefold.add(folded)
        file_type = stat.S_IFMT(info.external_attr >> 16)
        if file_type not in (0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG):
            raise BackupError("Backup archive contains a link or special file.")
        if info.flag_bits & 0x1:
            raise BackupError("Encrypted ZIP entries are not supported by this backup format.")
        if info.is_dir():
            if info.file_size:
                raise BackupError("Backup directory unexpectedly contains data.")
            continue
        total_uncompressed += int(info.file_size)
        if total_uncompressed > settings.max_backup_uncompressed_bytes:
            raise BackupError("Backup archive expands beyond the configured safety limit.")
        info_by_name[name] = info

    manifest_info = info_by_name.get(MANIFEST_NAME)
    if manifest_info is None or manifest_info.file_size > _METADATA_LIMIT:
        raise BackupError("Backup archive is missing a valid manifest.")
    manifest_bytes = archive.read(manifest_info)
    manifest = _decode_metadata(manifest_bytes)
    entries = _validate_manifest_shape(manifest)
    expected = {entry["path"] for entry in entries}
    actual = set(info_by_name) - {MANIFEST_NAME}
    if actual != expected:
        raise BackupError("Backup archive contents do not match its integrity manifest.")

    if any(info_by_name[entry["path"]].file_size != entry["size"] for entry in entries):
        raise BackupError("Backup file size does not match its integrity manifest.")
    return info_by_name, manifest_bytes, manifest, entries, total_uncompressed


def _backup_summary(path: Path) -> dict[str, Any]:
    try:
        size = path.stat().st_size
        if size > settings.max_backup_upload_bytes:
            raise BackupError("Backup archive exceeds the restore-upload safety limit.", 413)
        with zipfile.ZipFile(path, "r") as archive:
            _, metadata, manifest, _, expanded = _inspect_archive(archive)
            entry_count = len(archive.infolist())
    except BackupError:
        raise
    except (KeyError, zipfile.BadZipFile, ValueError, RuntimeError, zlib.error, EOFError) as exc:
        raise BackupError("Backup archive does not contain a valid HomeServer manifest.") from exc
    return {
        "name": path.name,
        "size_bytes": size,
        "archive_sizes": {"zip_bytes": size, "expanded_bytes": expanded,
                          "entries": entry_count, "manifest_bytes": len(metadata)},
        "verification": "inventory_only",
        "created_at": manifest.get("created_at"),
        "app_version": manifest.get("app_version"),
        "schema_version": manifest.get("schema_version"),
        "format_version": int(manifest.get("format_version") or 1),
        "reason": manifest.get("reason", "manual"),
        "file_count": len(manifest.get("files") or []),
        "app_count": len(manifest.get("apps") or []),
        "app_data_files": int(manifest.get("app_data_files") or 0),
        "app_data_bytes": int(manifest.get("app_data_bytes") or 0),
        "coverage": manifest.get("coverage") or {
            "database": True,
            "knowledge_files": True,
            "app_data": False,
        },
    }


def list_backups() -> list[dict[str, Any]]:
    settings.backups_dir.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    for path in sorted(settings.backups_dir.glob(f"{BACKUP_PREFIX}*{BACKUP_SUFFIX}"), reverse=True):
        try:
            items.append(_backup_summary(path))
        except BackupError:
            items.append(
                {
                    "name": path.name,
                    "size_bytes": path.stat().st_size,
                    "created_at": None,
                    "app_version": None,
                    "schema_version": None,
                    "reason": "invalid",
                    "file_count": 0,
                    "invalid": True,
                }
            )
    return items


def delete_backup(name: str) -> bool:
    path = backup_path(name)
    path.unlink()
    return True


def _decode_metadata(data: bytes) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise BackupError("Backup metadata contains duplicate keys.")
        return result

    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
        if not isinstance(value, dict):
            raise ValueError
        # Do not accept non-finite numbers or invalid Unicode in restore reports.
        json.dumps(value, allow_nan=False, ensure_ascii=False).encode("utf-8")
        return value
    except (ValueError, RecursionError) as exc:
        raise BackupError("Backup metadata is invalid.") from exc


def _safe_member_name(name: str) -> str:
    if not name or "\\" in name or len(name) > 1024:
        raise BackupError("Backup contains an unsafe archive path.")
    pure = PurePosixPath(name)
    if pure.is_absolute() or any(part in {"", ".", ".."} for part in name.split("/")):
        raise BackupError("Backup contains an unsafe archive path.")
    for part in pure.parts:
        if len(part) > 255 or part != part.rstrip(" ."):
            raise BackupError("Backup contains a path that is not portable to Windows.")
        if any(ord(char) < 32 or char in WINDOWS_FORBIDDEN_CHARS for char in part):
            raise BackupError("Backup contains a path that is not portable to Windows.")
        stem = part.split(".", 1)[0].rstrip().upper()
        if stem in WINDOWS_RESERVED_NAMES:
            raise BackupError("Backup contains a Windows-reserved file name.")
    return pure.as_posix()


def _validate_app_inventory(manifest: dict[str, Any], entries: list[dict[str, Any]]) -> None:
    sizes: dict[str, tuple[int, int]] = {}
    for entry in entries:
        if not entry["path"].startswith("app-data/"):
            continue
        parts = entry["path"].split("/")
        if len(parts) < 3 or not manifest["coverage"]["app_data"]:
            raise BackupError("Backup app data conflicts with declared coverage.")
        if parts[2].casefold() == "sqlite" and (
            parts[2] != "sqlite" or len(parts) != 4 or not parts[3].lower().endswith(".db")
        ):
            raise BackupError("Backup app SQLite files must be complete snapshots.")
        count, size = sizes.get(parts[1], (0, 0))
        sizes[parts[1]] = (count + 1, size + entry["size"])
    if (manifest.get("app_data_files") != sum(count for count, _ in sizes.values())
            or manifest.get("app_data_bytes") != sum(size for _, size in sizes.values())
            or type(manifest.get("app_data_files")) is not int
            or type(manifest.get("app_data_bytes")) is not int):
        raise BackupError("Backup app totals do not match the file inventory.")
    apps = manifest.get("apps")
    if not isinstance(apps, list) or (apps and not manifest["coverage"]["app_data"]):
        raise BackupError("Backup app inventory is invalid.")
    seen: set[str] = set()
    for app in apps:
        app_id = app.get("app_id") if isinstance(app, dict) else None
        if (not isinstance(app_id, str) or "/" in _safe_member_name(app_id)
                or app_id.casefold() in seen or type(app.get("files")) is not int
                or type(app.get("bytes")) is not int
                or (app["files"], app["bytes"]) != sizes.pop(app_id, (0, 0))):
            raise BackupError("Backup per-app inventory is inconsistent.")
        seen.add(app_id.casefold())
    if sizes:
        raise BackupError("Backup app inventory omits app data.")


def _validate_manifest_shape(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(manifest, dict) or manifest.get("format") != BACKUP_FORMAT:
        raise BackupError("Unsupported HomeServer backup format.")
    format_version = manifest.get("format_version", 1)
    if type(format_version) is not int or format_version not in SUPPORTED_BACKUP_FORMAT_VERSIONS:
        raise BackupError("Unsupported HomeServer backup format version.")
    for field in ("app_version", "created_at"):
        if field in manifest and (not isinstance(manifest[field], str) or len(manifest[field]) > 128):
            raise BackupError("Invalid restore display metadata.")
    manifest_schema = manifest.get("schema_version")
    if type(manifest_schema) is not int or manifest_schema < 1:
        raise BackupError("Backup manifest has an invalid schema version.")
    if manifest_schema > _supported_schema_version():
        raise BackupError(
            f"Backup schema v{manifest_schema} is newer than this HomeServer supports "
            f"(v{_supported_schema_version()})."
        )
    raw_files = manifest.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        raise BackupError("Backup manifest does not contain a file inventory.")
    if len(raw_files) + 1 > settings.max_backup_entries:
        raise BackupError("Backup inventory contains too many entries.")
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    seen_casefold: set[str] = set()
    for raw in raw_files:
        if not isinstance(raw, dict):
            raise BackupError("Backup manifest contains an invalid file entry.")
        path = _safe_member_name(str(raw.get("path") or ""))
        folded = path.casefold()
        if path in seen or folded in seen_casefold:
            raise BackupError("Backup manifest contains duplicate or Windows-colliding file paths.")
        seen.add(path)
        seen_casefold.add(folded)
        allowed = (
            path == "database/homeserver.db"
            or path.startswith("knowledge/files/")
            or (format_version >= 2 and path.startswith("app-data/"))
        )
        if not allowed:
            raise BackupError("Backup manifest contains a file outside the HomeServer backup allowlist.")
        if path.casefold().split("/")[:3] == ["knowledge", "files", ".incoming"]:
            raise BackupError("Backup contains unfinished transfer state.")
        size = raw.get("size")
        digest = str(raw.get("sha256") or "").lower()
        if type(size) is not int or size < 0 or not SHA256_RE.fullmatch(digest):
            raise BackupError("Backup manifest contains invalid integrity metadata.")
        entries.append({"path": path, "size": size, "sha256": digest})
    if sum(entry["size"] for entry in entries) > settings.max_backup_uncompressed_bytes:
        raise BackupError("Backup inventory expands beyond the configured safety limit.")
    folders: dict[str, str] = {}
    for path in seen:
        for parent in PurePosixPath(path).parents:
            folder = parent.as_posix()
            folded = folder.casefold()
            if folded in seen_casefold or folders.setdefault(folded, folder) != folder:
                raise BackupError("Backup file and folder paths conflict on Windows.")
    if "database/homeserver.db" not in seen:
        raise BackupError("Backup manifest does not include the HomeServer database.")
    if format_version >= 2:
        coverage = manifest.get("coverage")
        if (not isinstance(coverage, dict) or coverage.get("database") is not True
                or coverage.get("knowledge_files") is not True or type(coverage.get("app_data")) is not bool):
            raise BackupError("Backup manifest is missing its coverage declaration.")
        for excluded in ("security_secrets","runtime_state","backup_archives","restore_staging","app_recovery_snapshots"):
            if bool(coverage.get(excluded)):
                raise BackupError("Backup manifest declares unsupported protected data coverage.")
        _validate_app_inventory(manifest, entries)
    else:
        coverage = manifest.get("coverage", {})
        if (not isinstance(coverage, dict) or coverage.get("app_data")
                or any(manifest.get(key) for key in ("app_data_files", "app_data_bytes", "apps"))):
            raise BackupError("Legacy backup declares unsupported app coverage.")
    return entries


def _validate_payload(root: Path, manifest: dict[str, Any], entries: list[dict[str, Any]]) -> dict[str, Any]:
    from . import backup_protection

    path = root / "database" / "homeserver.db"
    database = _validate_sqlite_database(path)
    if manifest["schema_version"] != database["schema_version"]:
        raise BackupError("Backup manifest schema version does not match its database.")
    # Inspect the staged bytes on creation AND every restore. Failing closed
    # preserves the previous recovery point and never drops a referenced file.
    from .private_media_policy import public_file
    for item in entries:
        relative = item["path"]
        if relative != "database/homeserver.db" and not public_file(root / PurePosixPath(relative)):
            raise BackupError("Backup contains an inaccessible or reserved private file.")
    by_path = {item["path"]: item for item in entries}
    for name, expected in database["references"].items():
        entry = by_path.get("knowledge/files/" + name)
        if entry is None or expected != (entry["size"], entry["sha256"]):
            raise BackupError("Backup document or attachment is missing or differs from its database reference.")
    try:
        apps = backup_protection.validate_app_data(root, path, manifest)
    except backup_protection.BackupProtectionError as exc:
        raise BackupError(str(exc), exc.status_code) from exc
    except sqlite3.Error as exc:
        raise BackupError("Backup app registry could not be verified.") from exc
    if apps["included"]:
        declared = {row["app_id"]: row for row in manifest["apps"]}
        for registered in apps["apps"]:
            app = declared.get(registered["app_id"], {})
            if any(app.get(key) != value for key, value in registered.items()):
                raise BackupError("Backup app ID, key or version differs from its database registration.")
    return {"manifest": manifest, "database": database, "app_data": apps, "file_count": len(entries)}


def _write_new(path: Path, data: bytes) -> None:
    with path.open("xb") as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())


def _extract_and_validate_archive(archive_path: Path, target_root: Path) -> dict[str, Any]:
    try:
        if archive_path.stat().st_size > settings.max_backup_upload_bytes:
            raise BackupError("Backup archive exceeds the restore-upload safety limit.", 413)
        with zipfile.ZipFile(archive_path, "r") as archive:
            info_by_name, manifest_bytes, manifest, entries, total_uncompressed = _inspect_archive(archive)
            target_root.mkdir(parents=True, exist_ok=True)
            _require_directory(target_root)
            if any(target_root.iterdir()):
                raise BackupError("Backup must be extracted into an empty staging directory.")
            _check_space(target_root, total_uncompressed + 4096 * len(entries))
            _write_new(target_root / MANIFEST_NAME, manifest_bytes)
            for entry in entries:
                info = info_by_name[entry["path"]]
                target = target_root.joinpath(*PurePosixPath(entry["path"]).parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                written = 0
                with archive.open(info, "r") as source, target.open("xb") as output:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > entry["size"]:
                            raise BackupError("Backup file expanded beyond its declared size.")
                        digest.update(chunk)
                        output.write(chunk)
                    output.flush()
                    os.fsync(output.fileno())
                if written != entry["size"] or digest.hexdigest() != entry["sha256"]:
                    raise BackupError("Backup file failed SHA-256 integrity validation.")
        validated = _validate_payload(target_root, manifest, entries)
        validated["archive_entries"] = len(archive.infolist())
        return validated
    except BackupError:
        raise
    except (zipfile.BadZipFile, ValueError, RuntimeError, zlib.error, EOFError) as exc:
        raise BackupError("Uploaded file is not a valid ZIP backup.") from exc
    except OSError as exc:
        raise BackupError("Backup staging storage is unavailable or full.", 507) from exc


def _local_stat(path: Path) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise BackupError("Restore staging contains a link or reparse point.")
    return info


def _require_directory(path: Path, *, optional: bool = False) -> bool:
    try:
        if not stat.S_ISDIR(_local_stat(path).st_mode):
            raise BackupError("Restore staging path is not a directory.")
    except FileNotFoundError:
        if optional:
            return False
        raise BackupError("Restore staging folder is missing.")
    return True


def _retire_previous(previous: Path) -> None:
    # Retire by rename first. Even interrupted deletion cannot look like a
    # previous, still valid restore waiting to be re-published.
    retired = previous.with_name(f".superseded-{uuid.uuid4().hex}")
    os.replace(previous, retired)
    shutil.rmtree(retired, ignore_errors=True)


def recover_interrupted_stage() -> None:
    """Resolve only a pending-folder publication interrupted before application."""
    with RESTORE_LOCK:
        try:
            if not _require_directory(settings.restore_dir, optional=True):
                return
            try:
                (settings.restore_dir / "active-restore.json").lstat()
            except FileNotFoundError:
                pass
            else:
                raise BackupError("Recovery is in progress. Pending restore cannot be changed.", 409)
            pending = settings.pending_restore_dir
            present = _require_directory(pending, optional=True)
            previous = settings.restore_dir / ".pending-before-stage"
            if _require_directory(previous, optional=True):
                if not present:
                    os.replace(previous, pending)
                else:
                    # Publication completed. Require valid new evidence before
                    # cleaning up an interrupted replacement.
                    _validate_staged_directory(pending)
                    _retire_previous(previous)
        except OSError as exc:
            raise BackupError("Pending restore is locked or cannot be recovered.", 409) from exc


def stage_restore(source: BinaryIO, original_name: str = "backup.zip") -> dict[str, Any]:
    from .workload_r7 import reserve
    with reserve("recovery", memory=0, disk=0), RESTORE_LOCK:
        recover_interrupted_stage()
        try:
            return _stage_restore(source, original_name)
        except OSError as exc:
            raise BackupError("Restore staging could not complete. Check storage and permissions.", 507) from exc


def _stage_restore(source: BinaryIO, original_name: str) -> dict[str, Any]:
    settings.restore_dir.mkdir(parents=True, exist_ok=True)
    upload_path = settings.restore_dir / f".upload-{uuid.uuid4().hex}.zip"
    candidate = settings.restore_dir / f".candidate-{uuid.uuid4().hex}"
    previous = settings.restore_dir / ".pending-before-stage"
    try:
        upload_size, upload_sha256 = _sha256_stream_to_file(
            source,
            upload_path,
            settings.max_backup_upload_bytes,
        )
        validated = _extract_and_validate_archive(upload_path, candidate)
        # Budget activation while the upload, new set and any earlier pending
        # set are all present. Recheck at restart if the live data has grown.
        from .restore_runtime import check_rollback_space
        check_rollback_space(validated)
        state = {
            "archive_entries": validated["archive_entries"],
            "status": "pending_restart",
            "staged_at": _iso_now(),
            "original_name": Path(str(original_name or "backup.zip")).name[:240],
            "upload_size_bytes": upload_size,
            "upload_sha256": upload_sha256,
            "backup_created_at": validated["manifest"].get("created_at"),
            "backup_app_version": validated["manifest"].get("app_version"),
            "format_version": int(validated["manifest"].get("format_version") or 1),
            "schema_version": validated["database"]["schema_version"],
            "file_count": validated["file_count"],
            "app_data": validated["app_data"],
            "coverage": validated["manifest"].get("coverage") or {
                "database": True,
                "knowledge_files": True,
                "app_data": False,
            },
        }
        state["manifest_sha256"] = _sha256_path(candidate / MANIFEST_NAME)
        state_bytes = json.dumps(state, ensure_ascii=False, sort_keys=True).encode("utf-8")
        if len(state_bytes) > _METADATA_LIMIT:
            raise BackupError("Restore state exceeds the staging metadata limit.")
        _write_new(candidate / RESTORE_STATE_NAME, state_bytes)

        pending = settings.pending_restore_dir
        replaced = _require_directory(pending, optional=True)
        if replaced:
            os.replace(pending, previous)
        try:
            os.replace(candidate, pending)
        except Exception:
            if replaced and not _require_directory(pending, optional=True):
                os.replace(previous, pending)
            raise
        if replaced:
            with suppress(OSError):
                _retire_previous(previous)
        return state
    finally:
        with suppress(OSError):
            upload_path.unlink(missing_ok=True)
        # Never delete "previous" here. A failed rollback may have left it
        # as the only intact copy of the original pending restore.
        shutil.rmtree(candidate, ignore_errors=True)


def _regular_file_size(path: Path) -> int:
    info = _local_stat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise BackupError("Restore staging requires ordinary, unlinked files.")
    return info.st_size


def _validate_staged_directory(root: Path) -> dict[str, Any]:
    try:
        if root == settings.pending_restore_dir:
            _require_directory(settings.restore_dir)
        _require_directory(root)
        manifest_path = root / MANIFEST_NAME
        state_path = root / RESTORE_STATE_NAME
        manifest_size = _regular_file_size(manifest_path)
        if max(manifest_size, _regular_file_size(state_path)) > _METADATA_LIMIT:
            raise BackupError("Pending restore metadata is too large.")
        manifest_bytes = manifest_path.read_bytes()
        manifest = _decode_metadata(manifest_bytes)
        state = _decode_metadata(state_path.read_bytes())
        if (state.get("status") != "pending_restart"
                or state.get("manifest_sha256") != hashlib.sha256(manifest_bytes).hexdigest()):
            raise BackupError("Pending restore metadata changed or predates integrity checks. Stage the backup again.")
        entries = _validate_manifest_shape(manifest)
        uploaded = state.get("upload_size_bytes")
        # Older staged records did not keep a count of optional ZIP directories.
        count = state.get("archive_entries", len(entries) + 1)
        if (type(uploaded) is not int or not 0 < uploaded <= settings.max_backup_upload_bytes
                or type(count) is not int or not len(entries) + 1 <= count <= settings.max_backup_entries):
            raise BackupError("Pending restore exceeds the configured archive limits.")
        if manifest_size + sum(entry["size"] for entry in entries) > settings.max_backup_uncompressed_bytes:
            raise BackupError("Pending restore exceeds the expansion limit.")

        # Verify the full tree, including hidden sidecars and directory links,
        # before opening SQLite or letting a recursive copy see any of it.
        expected = {entry["path"]: entry for entry in entries}
        folders = {parent.as_posix() for name in expected for parent in PurePosixPath(name).parents}
        todo = [root]
        while todo:
            for path in todo.pop().iterdir():
                name = path.relative_to(root).as_posix()
                if name in (MANIFEST_NAME, RESTORE_STATE_NAME):
                    continue
                if name in folders:
                    _require_directory(path)
                    todo.append(path)
                    continue
                entry = expected.pop(name, None)
                if entry is None or _regular_file_size(path) != entry["size"] or _sha256_path(path) != entry["sha256"]:
                    raise BackupError("Pending restore failed integrity re-validation.")
        if expected:
            raise BackupError("Pending restore is incomplete.")
        validated = _validate_payload(root, manifest, entries)
        if (state.get("schema_version") != manifest["schema_version"]
                or state.get("format_version") != manifest.get("format_version", 1)
                or state.get("file_count") != len(entries) or state.get("app_data") != validated["app_data"]):
            raise BackupError("Pending restore metadata conflicts with the validated inventory.")
        return {**validated, "state": state}
    except OSError as exc:
        raise BackupError("Pending restore data is missing or inaccessible.") from exc


def pending_restore_info() -> dict[str, Any] | None:
    with RESTORE_LOCK:
        try:
            if not _require_directory(settings.restore_dir, optional=True):
                return None
            if not _require_directory(settings.pending_restore_dir, optional=True):
                return None
            validated = _validate_staged_directory(settings.pending_restore_dir)
            return {**validated["state"], "valid": True}
        except (BackupError, OSError) as exc:
            return {"status": "invalid", "valid": False, "error": str(exc) if isinstance(exc, BackupError) else "Restore staging is unavailable."}


def cancel_pending_restore() -> bool:
    with RESTORE_LOCK:
        recover_interrupted_stage()
        pending = settings.pending_restore_dir
        if not _require_directory(pending, optional=True):
            return False
        _retire_previous(pending)
        return True


def _write_restore_result(payload: dict[str, Any]) -> None:
    settings.restore_dir.mkdir(parents=True, exist_ok=True)
    from .restore_io import write_json
    write_json(settings.restore_dir / RESTORE_RESULT_NAME, payload)


def last_restore_result() -> dict[str, Any] | None:
    path = settings.restore_dir / RESTORE_RESULT_NAME
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"status": "unknown", "error": "Restore result metadata is unreadable."}


def _checkpoint_live_database() -> dict[str, Any]:
    """A successful call is insufficient. Inspect SQLite's entire result row."""
    version = sqlite3.sqlite_version_info
    if not (version >= (3, 51, 3) or version[:2] == (3, 50) and version[2] >= 7
            or version[:2] == (3, 44) and version[2] >= 6):
        raise BackupError("This SQLite build requires WAL reset fix verification before a restore.", 409)
    connection = sqlite3.connect(settings.db_path.absolute().as_uri() + "?mode=rw", uri=True, timeout=1)
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA synchronous=FULL")
        mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        row = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if row != ((0, 0, 0) if mode == "wal" else (0, -1, -1)):
            raise BackupError(f"SQLite checkpoint incomplete {row!r}. Close the reader and retry.", 409)
        return {
            "engine": sqlite3.sqlite_version, "journal": mode, "checkpoint": list(row),
            "synchronous": connection.execute("PRAGMA synchronous").fetchone()[0],
            "compile_options": [r[0] for r in connection.execute("PRAGMA compile_options")],
        }
    finally:
        connection.close()


def apply_pending_restore() -> dict[str, Any] | None:
    from .restore_io import owns_runtime
    from .restore_runtime import _check_pending, apply_pending_restore_for_startup

    with RESTORE_LOCK:
        if owns_runtime():
            # The owning server may reject its own damaged upload, never swap live stores.
            if _require_directory(settings.pending_restore_dir, optional=True):
                _check_pending()
                raise BackupError("Restart the server before applying the pending restore.", 409)
            return None
        return apply_pending_restore_for_startup()
