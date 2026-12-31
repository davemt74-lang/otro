"""One restartable, startup-only decision for normal and damaged installations.

The active record is written before any move. Its phase, never UI status or
timestamps, decides which generation may run. The old and pending sets are
retained outside the live namespace. No error path unlinks an original.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import stat
import tempfile
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

from ..config import settings
from . import backups, restore_content, schema_readiness
from .backups import BackupError
from .restore_io import digest, move, present, sync_dir, sync_file, write_json, writer_lease

LATEST_UNREADABLE_STATE = "unreadable-live-latest.json"
ACTIVE = "active-restore.json"
COMMIT = "last-commit.json"
RESTRICTED = "recovery-required.json"
REPORT = "report-pending.json"
DB = "homeserver.db"
SIDE = (DB + "-wal", DB + "-shm", DB + "-journal")
FILES = "knowledge/files"
APPS = "app-data"


def _boundary(name: str) -> None:
    """Fault-injection seam for offline rehearsal. No environment-controlled faults."""


def _read(name: str) -> dict | None:
    path = settings.restore_dir / name
    if not present(path):
        return None
    if not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
        raise BackupError("Recovery record requires review.")
    return backups._decode_metadata(path.read_bytes())


def latest_unreadable_snapshot() -> dict[str, Any] | None:
    return _read(LATEST_UNREADABLE_STATE)


def _stores(apps: bool) -> tuple[str, ...]:
    # The database is always installed last. Workers remain stopped throughout.
    return (FILES,) + ((APPS,) if apps else ()) + SIDE + (DB,)


def _paths(state: dict) -> tuple[Path, Path, Path]:
    op = state["operation_id"]
    if not re.fullmatch("[0-9a-f]{32}", op):
        raise BackupError("Invalid restore operation.")
    work = settings.restore_dir / ("operation-" + op)
    return work, work / "old", work / "new"


def _seal(state: dict) -> str:
    return hashlib.sha256(json.dumps(state, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _persist(state: dict) -> None:
    write_json(settings.restore_dir / ACTIVE, {"state": state, "sha256": _seal(state)})


def _active() -> dict | None:
    record = _read(ACTIVE)
    if record is None:
        return None
    state = record.get("state")
    if (not isinstance(state, dict) or _seal(state) != record.get("sha256")
            or state.get("phase") not in ("switching", "committed")
            or state.get("source") not in ("empty", "healthy", "damaged")
            or state.get("operation_id") != state["result"]["operation_id"]):
        raise BackupError("Cannot prove the active restore decision. Preserve all files.")
    work, old, new = _paths(state)
    for directory in (work, old, new):
        backups._require_directory(directory)
    for side in ("old", "new"):
        if set(state[side]) != set(_stores(state["apps"])):
            raise BackupError("Restore inventory is incomplete.")
    if not state["new"][DB] or not state["new"][FILES]:
        raise BackupError("Restore candidate is incomplete.")
    return state


def _database_state() -> str:
    """Only proven structural damage qualifies for quarantine. Busy is not corrupt."""
    if not present(settings.db_path):
        if any(present(settings.data_dir / name) for name in SIDE):
            raise BackupError("Orphaned database journals require review. No empty database will be created.")
        return "empty"
    if not settings.db_path.is_file():
        raise BackupError("HomeServer database is not a regular file.")
    if not settings.db_path.stat().st_size:
        return "damaged"
    with settings.db_path.open("rb") as db:
        if db.read(16) != b"SQLite format 3\x00":
            return "damaged"
    try:
        uri = settings.db_path.absolute().as_uri() + "?mode=ro"
        # Under the startup lease a closed standalone WAL database can be
        # inspected without creating empty WAL/SHM files on the original.
        if not any(present(settings.data_dir / suffix) for suffix in SIDE):
            uri += "&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
            conn.execute("PRAGMA trusted_schema=OFF")
            if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                return "damaged"
            if not conn.execute("SELECT 1 FROM schema_migrations LIMIT 1").fetchone():
                raise BackupError("Database ownership and schema could not be verified.")
            return "healthy"
    except sqlite3.Error as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            return "damaged"
        raise BackupError("Cannot establish exclusive access and schema. Preserve the original.", 409) from exc


def _no_unresolved_data() -> None:
    if present(settings.restore_dir / RESTRICTED):
        raise BackupError("No verified generation is available. Stage a known-good restore.")
    if not present(settings.db_path):
        previous = (settings.knowledge_files_dir, settings.data_dir / APPS, settings.backups_dir,
                    settings.bootstrap_state_path, settings.remote_bridge_secret_path, settings.remote_https_session_path,
                    settings.provider_credentials_path,
                    settings.restore_dir / COMMIT, settings.restore_dir / backups.RESTORE_RESULT_NAME)
        if any(present(p) for p in previous) or any(present(settings.data_dir / f) for f in SIDE):
            raise BackupError("Installation data exists without its database. Check the original volume.")
    elif _database_state() != "healthy":
        raise BackupError("No verified database is available. Start restricted recovery.")


def guard_normal_start() -> None:
    """The ASGI entry point cannot bypass a pending or interrupted startup."""
    if backups._require_directory(settings.restore_dir, optional=True):
        for name in (ACTIVE, "pending", ".pending-before-stage"):
            if present(settings.restore_dir / name):
                raise BackupError("Complete recovery in the launcher before starting services.")
    _no_unresolved_data()
    from .upgrade_recovery_r7 import guard_upgrade
    guard_upgrade()


def _verify_db(path: Path, files: Path) -> int:
    with closing(restore_content._read_only(path)) as connection:
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)] or connection.execute(
                "PRAGMA foreign_key_check").fetchone():
            raise BackupError("Recovered records did not pass integrity checks.")
        tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        refs = backups._knowledge_references(connection, tables)
        for name, (size, sha) in refs.items():
            item = files / name
            if not present(item) or item.stat().st_size != size or backups._sha256_path(item) != sha:
                raise BackupError("A recovered attachment is missing or changed.")
        return backups._sqlite_schema_version(connection)


def _inventory(root: Path, keys: tuple[str, ...], *, flush: bool = False) -> dict:
    return {name: digest(root / name, flush=flush) for name in keys}


def _verify(state: dict, side: str) -> None:
    actual = _inventory(settings.data_dir, _stores(state["apps"]))
    if actual != state[side]:
        raise BackupError("Restore generation mismatch. Keep all copies for recovery review.")
    if side == "new" or state["source"] == "healthy":
        _verify_db(settings.db_path, settings.knowledge_files_dir)


def _report() -> bool:
    """Retry notifications only. No moves, migrations or app code in this path."""
    marker = settings.restore_dir / REPORT
    try:
        result = _read(REPORT)
        if result is None:
            return True
        if result.get("status") == "applied":
            if result != _read(COMMIT):
                raise BackupError("Restore report no longer matches the commit.")
            if result.get("unreadable_live_snapshot"):
                _record_latest_quarantine(Path(result["unreadable_live_snapshot"]), status="preserved")
        _boundary("before:report")
        backups._write_restore_result(result)
        _boundary("after:report")
        marker.unlink()
        sync_dir(marker.parent)
        return True
    except OSError:
        return False


def _record_latest_quarantine(target: Path, *, status: str) -> None:
    write_json(settings.restore_dir / LATEST_UNREADABLE_STATE, {
        "status": status, "recorded_at": backups._iso_now(), "path": str(target),
        "warning": "Raw pre-restore data. This is not a validated backup.",
    })


def _retire(state: dict, result: dict) -> dict:
    """Keep failed, raw and previous generations. Never prune during recovery."""
    work, _, _ = _paths(state)
    root = settings.restore_dir
    if state["phase"] == "committed":
        write_json(root / COMMIT, result)
        if present(root / RESTRICTED):
            move(root / RESTRICTED, work / "previous-restriction.json")
    elif state["source"] != "healthy":
        write_json(root / RESTRICTED, {"operation_id": state["operation_id"], "reason": "no verified original"})
    write_json(root / REPORT, result)
    _boundary("before:cleanup")
    move(root / ACTIVE, work / "decision.json")
    _boundary("after:cleanup")
    if not _report():
        return {**result, "report_pending": True}
    return result


def _rollback(state: dict) -> None:
    """Reverse only proven moves. Restart is safe even between rename and journal flush."""
    work, old, new = _paths(state)
    # An interruption before claiming the request must not apply it a second time.
    if present(settings.pending_restore_dir):
        if digest(settings.pending_restore_dir) != state["request"]:
            raise BackupError("Pending restore changed during rollback.")
        move(settings.pending_restore_dir, work / "request")
    for name in reversed(_stores(state["apps"])):
        saved, live, candidate = old / name, settings.data_dir / name, new / name
        original, replacement = state["old"][name], state["new"][name]
        if present(saved):
            if original is None or digest(saved) != original:
                raise BackupError("The retained original changed. Preserve all candidates.")
        elif original is not None:
            if digest(live) != original:
                raise BackupError("An original is missing. No automatic cleanup is safe.")
            continue  # Not moved, or already reversed.
        if present(live):
            if not replacement or present(candidate) or digest(live) != replacement:
                raise BackupError("Unknown live data. Recovery requires review.")
            move(live, candidate)
        if present(saved):
            _boundary("rollback:" + name)
            move(saved, live)
        state["moves"].append("reversed:" + name)
        _persist(state)
    _verify(state, "old")
    _retire(state, {"status": "failed", "operation_id": state["operation_id"],
                     "failed_at": backups._iso_now(), "original_verified": state["source"] == "healthy",
                     "pre_restore_backup": state["result"]["pre_restore_backup"]})
    if state["source"] != "healthy":
        raise BackupError("Original files preserved. An approved replacement is still required.")


def _recover(state: dict) -> dict | None:
    if state["phase"] != "committed":
        _rollback(state)
        return None
    _verify(state, "new")
    return _retire(state, state["result"])


def _switch(state: dict) -> dict:
    work, old, new = _paths(state)
    _persist(state)
    move(settings.pending_restore_dir, work / "request")
    if digest(work / "request") != state["request"]:
        raise BackupError("The staged request changed before activation.")
    for name in _stores(state["apps"]):
        live = settings.data_dir / name
        if digest(live) != state["old"][name]:
            raise BackupError("The live installation changed. Restore is paused.")
        for label, source, destination in (("old", live, old / name), ("new", new / name, live)):
            if state[label][name] is None:
                continue
            event = label + ":" + name
            _boundary("before:" + event)
            move(source, destination)
            _boundary("after:" + event)
            state["moves"].append(event)
            _persist(state)
    _boundary("before:verification")
    _verify(state, "new")
    if _inventory(old, _stores(state["apps"])) != state["old"]:
        raise BackupError("Previous generation verification failed.")
    _boundary("after:verification")
    _boundary("before:commit")
    state["phase"] = "committed"
    state["result"]["applied_at"] = backups._iso_now()
    _persist(state)
    _boundary("after:commit")
    return _retire(state, state["result"])


def check_rollback_space(validated: dict) -> None:
    """Count originals without following aliases during staging or activation."""
    volume = settings.data_dir.stat().st_dev
    if settings.restore_dir.stat().st_dev != volume:
        raise BackupError("Restore staging and live data must share a volume.")
    backups._require_directory(settings.data_dir / "knowledge", optional=True)
    live_bytes = 0
    # The live safety copy can include apps even if the incoming set omits
    # them. Budget the full current tree without opening a live or damaged
    # database to read its policy before the WAL checkpoint.
    for name in _stores(True):
        root = settings.data_dir / name
        if not present(root):
            continue
        todo = [root]
        while todo:
            path = todo.pop()
            info = backups._local_stat(path)
            if info.st_dev != volume:
                raise BackupError("A restore store crosses a volume boundary.")
            if stat.S_ISDIR(info.st_mode):
                todo.extend(path.iterdir())
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                live_bytes += info.st_size
            else:
                raise BackupError("Linked or non-regular restore data requires review.")
    requested = sum(entry["size"] for entry in validated["manifest"]["files"])
    if shutil.disk_usage(settings.restore_dir).free < 3 * live_bytes + 2 * requested + 16 * 1024 * 1024:
        raise BackupError("Not enough space for a verified rollback and restore.", 507)


def _make_candidate(validated: dict, request_digest: str) -> dict:
    pending = settings.pending_restore_dir
    manifest = validated["manifest"]
    apps = validated["app_data"]["included"]
    keys = _stores(apps)
    for directory in (settings.data_dir / "knowledge", settings.knowledge_files_dir,
                      settings.data_dir / APPS, settings.backups_dir):
        backups._require_directory(directory, optional=True)
    for name in (*SIDE, DB):
        present(settings.data_dir / name)
    source = _database_state()
    if source != "healthy" and any(present(path) for path in (
            settings.remote_bridge_secret_path, settings.remote_https_session_path,
            settings.provider_credentials_path)):
        # Do not attach a replacement database to an existing remote session.
        # Leave both the local identity and its original data exactly where they are.
        raise BackupError("Current access cannot be reconciled with the original database. Keep this installation offline.")
    token = uuid.uuid4().hex
    state = {"operation_id": token, "source": source, "apps": apps, "phase": "switching", "moves": []}
    work, old, new = _paths(state)
    if settings.restore_dir.stat().st_dev != settings.data_dir.stat().st_dev:
        raise BackupError("Restore staging and live data must share a volume.")
    state["request"] = request_digest
    _inventory(settings.data_dir, keys)  # Reject links and crossed storage before making a safety copy.
    check_rollback_space(validated)
    backup = None
    if source == "healthy":
        state["checkpoint"] = backups._checkpoint_live_database()
    _boundary("before:directory")
    work.mkdir(mode=0o700)
    for parent in (old, new):
        (parent / "knowledge").mkdir(parents=True, mode=0o700)
    sync_dir(settings.restore_dir)
    state["old"] = _inventory(settings.data_dir, keys)
    if source == "healthy":
        _verify_db(settings.db_path, settings.knowledge_files_dir)
    db = new / DB
    info = restore_content.prepare_content(pending / "database" / DB,
                                           settings.db_path if source == "healthy" else None, db)
    restore_content.verify_app_authority(db, manifest, live_app_data=settings.data_dir / APPS)
    file_stores = (FILES, APPS) if apps else (FILES,)
    for name in file_stores:
        _boundary("copy:" + name)
        if present(pending / name):
            shutil.copytree(pending / name, new / name)
        else:
            (new / name).mkdir()
    with closing(restore_content._read_only(db)) as connection:
        readiness = schema_readiness.verify_schema(connection)
    if not readiness["ready"]:
        raise BackupError(readiness["blockers"][0])
    state["bundle_sha256"] = readiness["bundle_sha256"]
    schema = _verify_db(db, new / FILES)
    state["new"] = _inventory(new, keys, flush=True)
    for name in file_stores:
        expected = digest(pending / name)
        if expected is None:
            if any((new / name).iterdir()):
                raise BackupError("Unexpected files in a supposedly empty store.")
        elif state["new"][name] != expected:
            raise BackupError("Copied restore data does not match the staged source.")
    if any(state["new"][s] for s in SIDE):
        raise BackupError("The new database has an unresolved journal.")
    if source == "healthy":
        backup = backups.create_backup("pre-restore")
        archive = Path(backup["path"])
        sync_file(archive)
        sync_dir(archive.parent)
        if backups._sha256_path(archive) != backup["sha256"]:
            raise BackupError("The rollback archive could not be verified.")
        # Only this extra scratch extraction may be discarded. The source archive,
        # request, live files and both generations are never in the temporary tree.
        with tempfile.TemporaryDirectory(prefix="verify-", dir=work) as scratch:
            backups._extract_and_validate_archive(archive, Path(scratch) / "verified-copy")
        state["checkpoint"] = backups._checkpoint_live_database()
        if state["old"] != _inventory(settings.data_dir, keys):
            raise BackupError("Current records changed while preparing recovery. Preserve both copies.")
    state["result"] = {
        "operation_id": token, "status": "applied", "schema_version": schema,
        "backup_created_at": manifest.get("created_at"), "backup_app_version": manifest.get("app_version"),
        "format_version": manifest.get("format_version", 1), "app_data_restored": apps,
        "app_data": validated["app_data"], "member_sessions_invalidated": info["member_sessions_invalidated"],
        "pre_restore_backup": backup["name"] if backup else None, "independent_verified": False,
        "content": info,
    }
    if source == "damaged":
        state["result"]["unreadable_live_snapshot"] = str(old)
        write_json(old / "README.json", {"kind": "unreadable-live-data", "operation_id": token,
                                         "database_files": [f for f in (DB, *SIDE) if state["old"][f]]})
    for folder in (new / "knowledge", old / "knowledge", old, new, work):
        sync_dir(folder)
    settings.knowledge_files_dir.parent.mkdir(exist_ok=True)
    sync_dir(settings.data_dir)
    return state


def _check_pending() -> dict:
    try:
        return backups._validate_staged_directory(settings.pending_restore_dir)
    except BackupError:
        # An untrusted upload is kept for review but cannot auto-run.
        move(settings.pending_restore_dir, settings.restore_dir / ("rejected-" + uuid.uuid4().hex))
        backups._write_restore_result({"status": "failed", "failed_at": backups._iso_now(),
                                       "error": "Restore validation failed."})
        raise


def _startup() -> dict[str, Any] | None:
    if present(settings.runtime_dir / "updates/pending-update.json") and (
            present(settings.restore_dir / ACTIVE) or present(settings.pending_restore_dir)):
        raise BackupError("Resolve the pending software update before replacing records.", 409)
    backups._require_directory(settings.restore_dir, optional=True)
    if present(settings.restore_dir / ACTIVE):
        return _recover(_active())
    backups.recover_interrupted_stage()
    if not _report() and present(settings.pending_restore_dir):
        raise BackupError("Resolve the previous result report before restoring again.")
    if not present(settings.pending_restore_dir):
        _no_unresolved_data()
        return None
    pending = settings.pending_restore_dir
    request = digest(pending, flush=True)
    # Bind the full validation to exactly the request whose bytes we retain.
    try:
        validated = _check_pending()
        if not request or digest(pending) != request:
            raise BackupError("Staged material changed during validation.")
        state = _make_candidate(validated, request)
    except Exception as exc:
        if isinstance(exc, PermissionError) or (isinstance(exc, BackupError) and exc.status_code == 409):
            raise  # Retry lock contention without moving the pending request.
        if present(pending):
            if not present(settings.db_path):
                write_json(settings.restore_dir / RESTRICTED, {"reason": "unverified replacement"})
            move(pending, settings.restore_dir / ("held-" + uuid.uuid4().hex))
            backups._write_restore_result({"status": "failed", "failed_at": backups._iso_now(),
                                           "error": "Restore preparation needs review. Original stores retained."})
        raise
    try:
        return _switch(state)
    except Exception:
        # A commit can succeed just before a write reports failure. Re-read it.
        durable = _active()
        if durable is not None and durable["phase"] == "switching":
            _rollback(durable)
        raise


def apply_pending_restore_for_startup() -> dict[str, Any] | None:
    """Called under the desktop instance lock before schema or worker initialization."""
    try:
        with backups.RESTORE_LOCK, writer_lease():
            return _startup()
    except BackupError:
        raise
    except Exception as exc:
        raise BackupError("Recovery stopped safely. Keep all copies for review.", 409) from exc
