"""Construct an isolated recovery candidate. A database in a ZIP is never a live image.

Only the checkpointed installation or bundled SQL may supply schema, identity,
permissions and service state. Backup data is read as values, never as SQL.
"""
from __future__ import annotations

import json
import sqlite3
import stat
from contextlib import closing
from itertools import zip_longest
from pathlib import Path

from .. import database
from .backups import BackupError, _local_stat, _require_directory


def _read_only(path: Path) -> sqlite3.Connection:
    # The startup coordinator has stopped writers and completed a checkpoint.
    # immutable avoids mutating either input, but must never hide a pending log.
    info = _local_stat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size:
        raise BackupError("Recovery requires an intact database file.")
    for suffix in ("-wal", "-journal"):
        try:
            log = _local_stat(Path(f"{path}{suffix}"))
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(log.st_mode) or log.st_size:
            raise BackupError("A database journal is still pending. Preserve the database family.")
    con = sqlite3.connect(path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)
    con.execute("PRAGMA query_only=ON")
    con.execute("PRAGMA trusted_schema=OFF")
    return con


def _initialize(con: sqlite3.Connection) -> None:
    """Use only the bundled migrations, never the global live connection."""
    con.executescript(database.SCHEMA_PATH.read_text(encoding="utf-8"))
    con.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES (1)")
    versions = {v for v, in con.execute("SELECT version FROM schema_migrations")}
    migrations = database.migration_files()
    if (not migrations or [v for v, _ in migrations] != list(range(2, migrations[-1][0] + 1))
            or sorted(versions) != list(range(1, len(versions) + 1)) or max(versions) > migrations[-1][0]):
        raise BackupError("The recovery build cannot verify the local schema.")
    for version, path in migrations:
        if version not in versions:
            database._apply_migration(con, version, path)
    for path in database.FEATURE_SCHEMA_PATHS:
        con.executescript(path.read_text(encoding="utf-8"))
    if not con.execute("SELECT 1 FROM agents WHERE is_primary=1").fetchone():
        con.execute(
            "INSERT INTO agents(name,instructions,is_primary) VALUES (?,?,1)",
            ("HomeServer Agent", "Primary local HomeServer agent."),
        )
    con.commit()


# These are projections, not SELECT *. Never transfer source-app IDs, roles,
# secrets, provider settings, source paths, job queues or arbitrary JSON.
_FIELDS = {
    "contacts": "id,display_name,first_name,last_name,organization,email,phone,relationship,notes,created_at,updated_at",
    "agent_memory": "id,agent_id,memory_key,content,importance,created_at,updated_at,memory_type,confidence,reinforcement_count,expires_at",
    "knowledge_items": "id,title,kind,content,content_hash,metadata_json,created_at,updated_at",
    "knowledge_documents": "id,knowledge_item_id,stored_name,original_name,media_type,size_bytes,imported_at",
}
_KEYS = {
    "contacts": ("contacts", "address_book:"),
    "agent_memory": ("memory", "agent_memory:"),
    "knowledge_items": ("knowledge", "knowledge_item:"),
}
_REFERENCES = {
    "contacts": ("tasks", "contact_id"),
    "agent_memory": ("memory_candidates", "consolidated_memory_id"),
    "knowledge_items": ("knowledge_source_files", "knowledge_item_id"),
}
# Compare opaque rows locally. Neither credentials nor fingerprints are logged.
_AUTHORITY = (
    "paired_apps", "pairing_requests", "app_permissions", "app_capability_scopes",
    "app_collaboration_grants", "app_knowledge_collection_scopes", "app_agent_grants",
    "app_tool_execution_policies", "homeserver_members", "homeserver_member_app_access",
    "homeserver_apps", "remote_bridge_settings", "workspace_sync_settings",
)
_ASSET_FIELDS = ("asset_key", "stored_name", "original_name", "media_type", "size_bytes", "sha256", "created_at")


def _schema_check(con: sqlite3.Connection, reference: sqlite3.Connection) -> None:
    # No unknown triggers (including redefinitions of a trusted name), views,
    # generated columns or virtual replacements for the tables we read.
    from .schema_readiness import _objects

    trusted, actual = _objects(reference.cursor()), _objects(con.cursor())
    for key, sql in actual.items():
        if key[0] in ("trigger", "view") and trusted.get(key) != sql:
            raise BackupError("The database has an unrecognized view or trigger.")
    for table in (*_FIELDS, "agents", "schema_migrations", "knowledge_collections", "knowledge_collection_items"):
        if actual.get(("table", table)) != trusted[("table", table)]:
            raise BackupError("The content schema requires a compatible installer or manual recovery.")


def _verify_authority(before: sqlite3.Connection, after: sqlite3.Connection) -> None:
    for table in _AUTHORITY:
        sql = f"SELECT * FROM {table} ORDER BY rowid"
        if any(a != b for a, b in zip_longest(before.execute(sql), after.execute(sql))):
            raise BackupError("Local access changed during recovery. The original must remain active.")


def _metadata(raw: str) -> str:
    # Keep local attachment edges. External owner keys, file mappings and
    # application metadata can confer access and are intentionally excluded.
    obj = json.loads(raw)
    if not isinstance(obj, dict) or not isinstance(obj.get("assets", []), list):
        raise BackupError("Invalid attachment metadata.")
    clean = []
    for asset in obj.get("assets", []):
        if not isinstance(asset, dict):
            raise BackupError("Invalid attachment record.")
        clean.append({k: asset[k] for k in _ASSET_FIELDS if isinstance(asset.get(k), (str, int))})
    return json.dumps({"assets": clean} if clean else {}, separators=(",", ":"))


def _map_memory(out: sqlite3.Connection, item: dict, old_primary: int, primary: int) -> None:
    # NULL means visible to *all* agents. Never use it as a fallback for a
    # specialist which is not present on a replacement machine.
    prior = out.execute("SELECT agent_id,expires_at FROM agent_memory WHERE id=?", (item["id"],)).fetchone()
    if prior:
        if prior[0] is None and item["agent_id"] is not None:
            raise BackupError("A memory would become visible to other agents. Review its owner first.")
        item["agent_id"] = prior[0]
        if prior[1] is not None:
            earlier = out.execute("SELECT julianday(?) <= julianday(?)", (prior[1], item["expires_at"])).fetchone()
            if item["expires_at"] is None or earlier[0]:
                item["expires_at"] = prior[1]
    elif item["agent_id"] == old_primary:
        item["agent_id"] = primary
    elif item["agent_id"] is not None:
        raise BackupError("An agent-specific memory requires a verified local owner.")
    if item["expires_at"] is not None:
        valid, = out.execute("SELECT julianday(?) > julianday('now')", (item["expires_at"],)).fetchone()
        if not valid:
            raise BackupError("Expired or unverified memory retention requires review.")


def _replace_content(source: sqlite3.Connection, out: sqlite3.Connection) -> dict:
    from .knowledge import _replace_chunks

    report = {}
    (primary,), = out.execute("SELECT id FROM agents WHERE is_primary=1 LIMIT 2")
    (old_primary,), = source.execute("SELECT id FROM agents WHERE is_primary=1 LIMIT 2")
    out.execute("CREATE TEMP TABLE incoming_ids(id INTEGER PRIMARY KEY)")
    out.execute("CREATE TEMP TABLE existing_items AS SELECT id FROM knowledge_items")
    out.execute("CREATE UNIQUE INDEX existing_items_id ON existing_items(id)")
    # Documents and derived search data are rebuilt as a single set.
    out.execute("DELETE FROM knowledge_documents")
    out.execute("DELETE FROM knowledge_chunks")
    for table, columns in _FIELDS.items():
        fields = columns.split(",")
        markers = ",".join("?" for _ in fields)
        update = ",".join(f"{key}=excluded.{key}" for key in fields[1:])
        insert = f"INSERT INTO {table}({columns}) VALUES ({markers}) ON CONFLICT(id) DO UPDATE SET {update}"
        out.execute("DELETE FROM incoming_ids")
        count = 0
        for row in source.execute(f"SELECT {columns} FROM {table} ORDER BY id"):
            item = dict(zip(fields, row))
            if type(item["id"]) is not int or item["id"] <= 0:
                raise BackupError("A restored content identifier is invalid.")
            # A local task or grant may already refer to this numeric ID.
            if table in _KEYS:
                previous = out.execute(f"SELECT created_at FROM {table} WHERE id=?", (item["id"],)).fetchone()
                if previous and previous[0] != item["created_at"]:
                    raise BackupError("A content ID belongs to a different record on this installation.")
            out.execute("INSERT INTO incoming_ids VALUES (?)", (item["id"],))
            if table == "agent_memory":
                _map_memory(out, item, old_primary, primary)
            elif table == "knowledge_items":
                item["metadata_json"] = _metadata(item["metadata_json"])
            out.execute(insert, tuple(item.values()))
            if table == "knowledge_items":
                _replace_chunks(out, item["id"], item["title"], item["content"] or "")
            count += 1
        if table in _KEYS:
            dataset, prefix = _KEYS[table]
            if out.execute(
                """SELECT 1 FROM federated_record_links AS f JOIN incoming_ids AS i
                   ON f.authority_key=? || i.id WHERE f.authority_source='homeserver'
                   AND f.dataset=? AND f.tombstoned=1 LIMIT 1""", (prefix, dataset)
            ).fetchone():
                raise BackupError("Current deletion records conflict with this restore. Review before continuing.")
            child, field = _REFERENCES[table]
            if out.execute(
                f"SELECT 1 FROM {child} WHERE {field} IS NOT NULL AND {field} NOT IN (SELECT id FROM incoming_ids) LIMIT 1"
            ).fetchone():
                raise BackupError("A current local record would lose its link. Review before restoring.")
            out.execute(f"DELETE FROM {table} WHERE id NOT IN (SELECT id FROM incoming_ids)")
        report[table] = count

    # Existing item placement and collection grants stay local. Map a missing
    # collection by key, never by the backup's numeric scope or grant rows.
    for item_id, key, name in source.execute(
        """SELECT i.knowledge_item_id,c.collection_key,c.name FROM knowledge_collection_items i
           JOIN knowledge_collections c ON c.id=i.collection_id"""
    ):
        if out.execute("SELECT 1 FROM existing_items WHERE id=?", (item_id,)).fetchone():
            continue
        out.execute("INSERT OR IGNORE INTO knowledge_collections(collection_key,name) VALUES (?,?)", (key, name))
        out.execute(
            """INSERT INTO knowledge_collection_items(knowledge_item_id,collection_id)
               VALUES (?,(SELECT id FROM knowledge_collections WHERE collection_key=?))""", (item_id, key)
        )
    # Unassigned items implicitly belong to General. A backup must not place
    # new data under an existing collection-specific grant, even by omission.
    if out.execute(
        """SELECT 1 FROM knowledge_items k
           LEFT JOIN knowledge_collection_items i ON i.knowledge_item_id=k.id
           JOIN app_knowledge_collection_scopes s ON s.collection_id=COALESCE(
              i.collection_id,(SELECT id FROM knowledge_collections WHERE collection_key='general'))
           WHERE k.id NOT IN (SELECT id FROM existing_items) LIMIT 1"""
    ).fetchone():
        raise BackupError("A recovered item would enter an existing shared collection. Review access first.")
    return report


def prepare_content(staged_db: Path, current_db: Path | None, destination: Path) -> dict:
    """Create a standalone database in a *new*, inactive operation directory."""
    try:
        if current_db is not None and staged_db.samefile(current_db):
            raise BackupError("A backup cannot serve as proof of local authority.")
        if any(Path(f"{destination}{s}").exists() for s in ("-wal", "-shm", "-journal")):
            raise BackupError("The restore candidate path is already in use.")
        with closing(_read_only(staged_db)) as source, closing(sqlite3.connect(":memory:")) as schema:
            _initialize(schema)
            _schema_check(source, schema)
            destination.touch(exist_ok=False, mode=0o600)
            with closing(sqlite3.connect(destination)) as out:
                if current_db is None:
                    schema.backup(out)
                else:
                    with closing(_read_only(current_db)) as live:
                        _schema_check(live, schema)
                        live.backup(out)
                    _initialize(out)
                # Always hand the coordinator a complete, closed single file.
                if out.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                    raise BackupError("Recovery candidate journal is not closed.")
                out.execute("PRAGMA synchronous=FULL")
                out.execute("PRAGMA foreign_keys=ON")
                out.execute("BEGIN IMMEDIATE")
                report = _replace_content(source, out)
                report["authority"] = "current" if current_db is not None else "none"
                # Existing v2 restore policy expires member browser sessions.
                # Device pairing, owner secrets and approved grants are separate.
                report["member_sessions_invalidated"] = out.execute("DELETE FROM homeserver_member_sessions").rowcount
                out.execute(
                    """INSERT INTO activity_log(actor_type,actor_key,action,resource_type,metadata_json)
                       VALUES ('system','restore','backup.restored','backup',?)""",
                    (json.dumps(report, separators=(",", ":")),),
                )
                if out.execute("PRAGMA foreign_key_check").fetchone() or out.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise BackupError("The restored content could not be verified.")
                if current_db is None:
                    _verify_authority(schema, out)
                else:
                    with closing(_read_only(current_db)) as live:
                        _verify_authority(live, out)
                out.commit()
        return report
    except (sqlite3.Error, OSError, ValueError, TypeError, RecursionError) as exc:
        raise BackupError("Content restore stopped before activation. Keep both original databases.") from exc


def _check_live_apps(root: Path, declared: set[str]) -> None:
    # V2 swaps the whole app tree. Refuse to wipe a post-backup installation.
    # Empty application scaffolds are not represented by regular file entries.
    if not _require_directory(root, optional=True):
        return
    for entry in root.iterdir():
        _require_directory(entry)
        if entry.name in declared:
            continue
        pending = [entry]
        while pending:
            for child in pending.pop().iterdir():
                if not stat.S_ISDIR(_local_stat(child).st_mode):
                    raise BackupError("This backup omits current app files. Preserve them before restoring.")
                pending.append(child)


def verify_app_authority(destination: Path, manifest: dict, *, live_app_data: Path | None = None) -> None:
    """A backed-up app registration cannot authorize files on this installation."""
    try:
        apps = manifest.get("apps", [])
        if not isinstance(apps, list):
            raise BackupError("Invalid app restore inventory.")
        declared = {
            entry["path"].split("/")[1] for entry in manifest.get("files", [])
            if entry["path"].startswith("app-data/")
        }
        seen = set()
        with closing(_read_only(destination)) as con:
            for app in apps:
                if int(app["files"]) == 0:
                    continue
                app_id = app["app_id"]
                row = con.execute(
                    """SELECT app_key,installed_version,metadata_json FROM homeserver_apps
                       WHERE app_id=? AND lifecycle_state IN ('installed','running','stopped')""", (app_id,)
                ).fetchone()
                if (not row or app_id in seen or row[0] != app["app_key"] or not row[1]
                        or row[1] != app["installed_version"]
                        or str(json.loads(row[2]).get("data_schema_version") or "1") != app["data_schema_version"]):
                    raise BackupError("App data needs a matching local installation and schema. Files were not activated.")
                seen.add(app_id)
        if seen != declared:
            raise BackupError("The local app inventory does not match the requested files.")
        if (live_app_data is not None and manifest.get("format_version", 1) >= 2
                and manifest.get("coverage", {}).get("app_data")):
            _check_live_apps(live_app_data, declared)
    except (sqlite3.Error, OSError, TypeError, KeyError, IndexError, AttributeError, ValueError) as exc:
        raise BackupError("Could not verify the current app installation.") from exc
