"""R7 07. SQLite checkpoints and write exclusion on disposable installations."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager, closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SELECT = "SELECT content FROM agent_memory WHERE memory_key='wal-test'"
UPDATE = "UPDATE agent_memory SET content=? WHERE memory_key='wal-test'"


def read_record(path: Path, *, offline: bool = False):
    # A regular read-only connection to a WAL image can create side files.
    # Immutable reads are valid only on the closed, checkpointed backup copies.
    suffix = "?mode=ro&immutable=1" if offline else "?mode=ro"
    with closing(sqlite3.connect(path.absolute().as_uri() + suffix, uri=True, timeout=1)) as db:
        return db.execute(SELECT).fetchall()


def stage(archive: Path):
    with archive.open("rb") as source:
        backups.stage_restore(source, archive.name)


def startup_in_child():
    """Exercise a fresh interpreter and OS file-lock boundary without starting jobs."""
    return subprocess.run(
        [sys.executable, "-B", "-c", """
import os, sqlite3, json
from contextlib import closing
from app.config import settings
from app.services import backups, restore_runtime
assert str(settings.data_dir) == os.environ['HOMESERVER_DATA_DIR']
try:
    outcome = restore_runtime.apply_pending_restore_for_startup()
except backups.BackupError as exc:
    print(json.dumps({"status": exc.status_code, "message": str(exc)}))
else:
    with closing(sqlite3.connect(settings.db_path.as_uri() + "?mode=ro", uri=True)) as db:
        print(json.dumps({"status": "applied" if outcome else "ready",
                          "records": db.execute("SELECT content FROM agent_memory WHERE memory_key='wal-test'").fetchall(),
                          "integrity": db.execute("PRAGMA quick_check").fetchall()}))
"""], cwd=ROOT, check=True, capture_output=True, text=True, timeout=45,
    ).stdout


class WalRestoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="r7-checkpoint-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        os.environ["HOMESERVER_DATA_DIR"] = str(root)
        # Bind the same test settings instance used by all service modules.
        object.__setattr__(settings, "data_dir", root)
        database.initialize_database()
        with database.db() as db:
            db.execute("INSERT INTO agent_memory(memory_key,content) VALUES('wal-test','older')")
        self.backup = Path(backups.create_backup("manual")["path"])

    def untouched(self):
        self.assertTrue(settings.pending_restore_dir.is_dir())
        self.assertFalse((settings.restore_dir / restore.ACTIVE).exists())
        self.assertFalse((settings.restore_dir / restore.COMMIT).exists())
        self.assertFalse((settings.restore_dir / restore.RESTRICTED).exists())
        self.assertFalse(backups.last_restore_result())
        self.assertIsNone(restore.latest_unreadable_snapshot())
        self.assertFalse(list(settings.restore_dir.glob("operation-*/old/homeserver.db*")))
        self.assertTrue(settings.db_path.is_file())

    def test_reader_holds_last_commit_in_wal_and_recovery_copy_survives(self):
        stage(self.backup)
        with closing(sqlite3.connect(settings.db_path)) as reader, closing(sqlite3.connect(settings.db_path)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode").fetchone(), ("wal",))
            writer.execute("PRAGMA synchronous=FULL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            reader.execute("BEGIN")
            self.assertEqual(reader.execute(SELECT).fetchall(), [("older",)])
            writer.execute(UPDATE, ("confirmed",))
            writer.commit()
            with self.assertRaisesRegex(backups.BackupError, "checkpoint incomplete") as blocked:
                restore.apply_pending_restore_for_startup()
            self.assertEqual(blocked.exception.status_code, 409)
            self.untouched()
            self.assertGreater(Path(str(settings.db_path) + "-wal").stat().st_size, 0)
            self.assertEqual(reader.execute(SELECT).fetchall(), [("older",)])
            self.assertEqual(read_record(settings.db_path), [("confirmed",)])
            reader.rollback()

        result = restore.apply_pending_restore_for_startup()
        self.assertEqual(result["status"], "applied")
        self.assertEqual(read_record(settings.db_path), [("older",)])
        operation = settings.restore_dir / ("operation-" + result["operation_id"])
        decision = json.loads((operation / "decision.json").read_text())["state"]
        evidence = decision["checkpoint"]
        self.assertEqual(evidence["checkpoint"], [0, 0, 0])
        self.assertEqual(evidence["engine"], sqlite3.sqlite_version)
        self.assertEqual(evidence["synchronous"], 2)
        self.assertTrue(evidence["compile_options"])
        self.assertEqual(read_record(operation / "old" / "homeserver.db", offline=True), [("confirmed",)])
        previous = settings.backups_dir / result["pre_restore_backup"]
        stage(previous)
        self.assertEqual(read_record(settings.pending_restore_dir / "database" / "homeserver.db", offline=True), [("confirmed",)])
        for expected in ("applied", "ready", "ready"):
            self.assertEqual(json.loads(startup_in_child()), {
                "status": expected, "records": [["confirmed"]], "integrity": [["ok"]]
            })

    def test_uncommitted_writer_or_exclusive_lock_is_not_damage(self):
        stage(self.backup)
        for mode, statement in (("wal", "BEGIN IMMEDIATE"), ("delete", "BEGIN EXCLUSIVE")):
            with self.subTest(mode=mode), closing(sqlite3.connect(settings.db_path)) as db:
                self.assertEqual(db.execute("PRAGMA journal_mode=" + mode).fetchone(), (mode,))
                db.execute(statement)
                db.execute(UPDATE, ("uncommitted",))
                with self.assertRaises(backups.BackupError) as blocked:
                    restore.apply_pending_restore_for_startup()
                self.assertEqual(blocked.exception.status_code, 409)
                self.untouched()
                db.rollback()
                self.assertEqual(db.execute(SELECT).fetchall(), [("older",)])

    def test_permission_denial_never_qualifies_for_quarantine(self):
        stage(self.backup)
        original = Path.open

        def deny_database(path, *args, **kwargs):
            if path == settings.db_path:
                raise PermissionError("simulated denial")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", deny_database), self.assertRaises(backups.BackupError):
            restore.apply_pending_restore_for_startup()
        self.untouched()
        self.assertEqual(read_record(settings.db_path), [("older",)])

    def test_version_boundaries_and_backports(self):
        for version in ((3, 51, 2), (3, 50, 6), (3, 49, 7), (3, 44, 5)):
            with self.subTest(version=version), patch.object(sqlite3, "sqlite_version_info", version), \
                    patch.object(sqlite3, "connect") as connect, self.assertRaisesRegex(backups.BackupError, "WAL reset"):
                try:
                    backups._checkpoint_live_database()
                finally:
                    connect.assert_not_called()
        for version in ((3, 51, 3), (3, 50, 7), (3, 44, 6)):
            with self.subTest(version=version), patch.object(sqlite3, "sqlite_version_info", version):
                self.assertEqual(backups._checkpoint_live_database()["checkpoint"], [0, 0, 0])
        stage(self.backup)
        with patch.object(sqlite3, "sqlite_version_info", (3, 51, 2)), self.assertRaisesRegex(backups.BackupError, "WAL reset"):
            restore.apply_pending_restore_for_startup()
        self.untouched()

    def test_incomplete_checkpoint_tuples(self):
        for row in (None, (1, 0, 0), (0, 3, 2), (0, 3, 3), (0, -1, -1)):
            with self.subTest(row=row), patch.object(sqlite3, "connect") as connect:
                db = connect.return_value
                db.execute.return_value.fetchone.side_effect = [("wal",), row]
                with self.assertRaisesRegex(backups.BackupError, "checkpoint incomplete"):
                    backups._checkpoint_live_database()
                db.close.assert_called_once()

    def test_asgi_blocks_restore_and_restore_blocks_asgi(self):
        from fastapi.testclient import TestClient
        from app import main

        entered = []

        @asynccontextmanager
        async def no_jobs(_app):
            entered.append(True)
            yield

        with patch.object(main, "_running_services", no_jobs):
            with TestClient(main.app):
                stage(self.backup)
                blocked = json.loads(startup_in_child())
                self.assertEqual(blocked["status"], 409)
                self.assertIn("still active", blocked["message"])
                self.untouched()
            with self.assertRaises(backups.BackupError), TestClient(main.app):
                self.fail("ASGI startup admitted a pending restore")
            self.assertEqual(entered, [True])
            self.assertEqual(json.loads(startup_in_child())["status"], "applied")

    def test_lease_precedes_pending_validation_and_launcher_database_writes(self):
        from desktop import launcher
        with writer_lease():
            with patch.object(database, "initialize_database", side_effect=AssertionError("unauthorized write")) as init:
                _, restricted, _ = launcher._select_runtime_app()
                self.assertTrue(restricted)
                init.assert_not_called()
            settings.pending_restore_dir.mkdir(parents=True)
            (settings.pending_restore_dir / "restore-state.json").write_bytes(b"malformed")
            blocked = json.loads(startup_in_child())
            self.assertEqual(blocked["status"], 409)
            self.assertIn("still active", blocked["message"])
            self.untouched()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="r7-lease-fixture-") as initial:
        os.environ["HOMESERVER_DATA_DIR"] = initial
        from app.config import settings
        from app import database
        from app.services import backups, restore_runtime as restore
        from app.services.restore_io import writer_lease
        unittest.main(verbosity=2)
