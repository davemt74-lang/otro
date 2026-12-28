"""Inspect a stopped candidate against this build's bundled SQL, without migrating it."""
from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path

from .. import database

# A missing tail in an extracted bundle can otherwise look like a complete chain.
_MINIMUM_HEAD = 83
_MINIMUM_EXTENSIONS = 27
_DDL = {
    sqlite3.SQLITE_CREATE_TABLE: "table",
    sqlite3.SQLITE_CREATE_VTABLE: "table",
    sqlite3.SQLITE_CREATE_INDEX: "index",
    sqlite3.SQLITE_CREATE_TRIGGER: "trigger",
    sqlite3.SQLITE_CREATE_VIEW: "view",
}


def _objects(cursor: sqlite3.Cursor) -> dict[tuple[str, str], str]:
    return {
        (kind, name): ddl.replace("\r\n", "\n").strip()
        for kind, name, ddl in cursor.execute(
            "SELECT type, name, sql FROM main.sqlite_schema WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*'"
        )
    }


def _columns(cursor: sqlite3.Cursor, table: str) -> dict[str, tuple]:
    # table always comes from the trusted reference, never from an uploaded file.
    quoted = table.replace('"', '""')
    return {row[1]: row for row in cursor.execute(f'PRAGMA main.table_xinfo("{quoted}")')}


def _reference(memory: sqlite3.Connection, migrations: list[tuple[int, Path]]) -> None:
    """Run the same numbered migrations, exclusively in a disposable database."""
    memory.executescript(database.SCHEMA_PATH.read_text(encoding="utf-8"))
    memory.execute("INSERT INTO schema_migrations(version) VALUES (1)")
    for version, path in migrations:
        database._apply_migration(memory, version, path)


def verify_schema(connection: sqlite3.Connection) -> dict:
    """Return redacted readiness and blockers. Never open a global database or invoke repair.

    The caller owns the supplied connection, its read snapshot and any authorization
    policy. No transaction, connection-wide setting or row factory is changed here.
    """
    features = {
        name: {"ready": False, "blockers": []}
        for name in ("core", *(p.stem for p in database.FEATURE_SCHEMA_PATHS))
    }
    report = {"ready": False, "version": None, "features": features, "blockers": []}

    def block(feature: str, reason: str) -> None:
        features[feature]["blockers"].append(reason)
        report["blockers"].append(f"{feature} / {reason}")

    if len(features) - 1 < _MINIMUM_EXTENSIONS or len(features) != 1 + len(database.FEATURE_SCHEMA_PATHS):
        block("core", "Incomplete or duplicate extension inventory. Use the complete HomeServer package.")
        return report
    try:
        migrations = database.migration_files()
    except (OSError, RuntimeError):
        block("core", "Cannot read a unique migration inventory.")
        return report
    versions = [1, *(v for v, _ in migrations)]
    if versions[-1] < _MINIMUM_HEAD or versions != list(range(1, versions[-1] + 1)):
        block("core", "Missing numbered migration. Use the complete HomeServer package.")
        return report
    digest = hashlib.sha256()
    for path in (database.SCHEMA_PATH, *(p for _, p in migrations), *database.FEATURE_SCHEMA_PATHS):
        feature = path.stem if path in database.FEATURE_SCHEMA_PATHS else "core"
        try:
            data = path.read_bytes()
            if path.is_symlink() or not data.strip():
                raise ValueError
            digest.update(path.name.encode() + b"\0" + hashlib.sha256(data).digest())
        except (OSError, ValueError):
            block(feature, f"Missing, empty or unreadable bundled script {path.name}.")
    if report["blockers"]:
        return report
    report["bundle_sha256"] = digest.hexdigest()
    report["expected_version"] = versions[-1]
    owners = {}
    feature = "core"
    with closing(sqlite3.connect(":memory:")) as memory:
        # Attribute even idempotent CREATE IF NOT EXISTS statements to their
        # extension when a numbered migration already created the same object.
        def identify(action, name, _other, _db, _source):
            if action in _DDL:
                owners[(_DDL[action], name)] = feature
            return sqlite3.SQLITE_OK

        try:
            _reference(memory, migrations)
            memory.set_authorizer(identify)
            for path in database.FEATURE_SCHEMA_PATHS:
                feature = path.stem
                memory.executescript(path.read_text(encoding="utf-8"))
                if feature not in owners.values():
                    block(feature, f"No schema objects found in {path.name}.")
            memory.set_authorizer(None)
            reference = memory.cursor()
            expected = _objects(reference)
        except (OSError, ValueError, sqlite3.Error):
            block(feature, "Cannot reconstruct the bundled schema. Verify the complete HomeServer package.")
            return report

        try:
            with closing(connection.cursor()) as cursor:
                cursor.row_factory = None
                actual = _objects(cursor)
                for key, ddl in expected.items():
                    kind, name = key
                    feature = owners.get(key, "core")
                    if key not in actual:
                        block(feature, f"Missing {kind} {name}.")
                    elif actual[key] != ddl:
                        if kind == "table" and not actual[key].upper().startswith("CREATE VIRTUAL"):
                            required, present = _columns(reference, name), _columns(cursor, name)
                            changed = sorted(c for c in required if required[c] != present.get(c))
                            if changed:
                                block(feature, f"Missing or changed columns on {name}: {', '.join(changed)}.")
                                continue
                        block(feature, f"Different definition for {kind} {name}.")
                    elif kind == "table":
                        # Exercise column read permissions without reading even one private row.
                        quoted = name.replace('"', '""')
                        try:
                            cursor.execute(f'SELECT * FROM main."{quoted}" LIMIT 0')
                        except sqlite3.Error:
                            block(feature, f"Read denied or unavailable for table {name}.")
                if any(kind in {"trigger", "view"} for kind, _ in actual.keys() - expected.keys()):
                    block("core", "Unexpected trigger or view. Review before activation.")
                key = ("table", "schema_migrations")
                if actual.get(key) == expected[key]:
                    applied = [v for v, in cursor.execute("SELECT version FROM main.schema_migrations ORDER BY version")]
                    report["version"] = applied[-1] if applied else None
                    if applied != versions:
                        block("core", "Applied migration history does not match this package.")
        except sqlite3.Error:
            block("core", "Schema read denied or unavailable. Check database access before recovery.")
            return report
    for status in features.values():
        status["ready"] = not status["blockers"]
    report["ready"] = not report["blockers"]
    return report
