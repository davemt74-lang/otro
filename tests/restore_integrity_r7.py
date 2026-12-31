"""Validate failures that can produce a plausible but incomplete generation."""
from __future__ import annotations

import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class IntegrityTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="r7-integrity-")
        self.addCleanup(work.cleanup)
        root = Path(work.name).resolve()
        object.__setattr__(settings, "data_dir", root)
        os.environ["HOMESERVER_DATA_DIR"] = str(root)
        database.initialize_database()
        prebuilt.install("vp3.notes")
        resources.write_file("vp3.notes", "entry.txt", b"backup")
        settings.knowledge_files_dir.mkdir(parents=True, exist_ok=True)
        (settings.knowledge_files_dir / "entry.txt").write_bytes(b"backup")
        source = Path(backups.create_backup()["path"])
        resources.write_file("vp3.notes", "entry.txt", b"current")
        (settings.knowledge_files_dir / "entry.txt").write_bytes(b"current")
        backups.stage_restore(io.BytesIO(source.read_bytes()))
        self.original = runtime._inventory(root, runtime._stores(True))

    def assert_original(self):
        self.assertEqual(self.original, runtime._inventory(settings.data_dir, runtime._stores(True)))

    def test_app_copy_changed_during_copy(self):
        original = shutil.copytree

        def damaged(src, dst, *args, **kwargs):
            result = original(src, dst, *args, **kwargs)
            if src == settings.pending_restore_dir / "app-data":
                next(Path(dst).rglob("entry.txt")).write_bytes(b"broken")
            return result

        with patch.object(shutil, "copytree", damaged), self.assertRaisesRegex(backups.BackupError, "Copied restore"):
            runtime.apply_pending_restore_for_startup()
        self.assert_original()
        held, = settings.restore_dir.glob("held-*")
        self.assertEqual(next((held / "app-data").rglob("entry.txt")).read_bytes(), b"backup")
        for _ in range(2):
            self.assertIsNone(runtime.apply_pending_restore_for_startup())
        self.assertEqual(len(list(settings.restore_dir.glob("operation-*"))), 1)
        self.assertEqual(len(list(settings.backups_dir.glob("*.zip"))), 1)
        self.assert_original()

    def test_interrupted_record_with_missing_metadata(self):
        path = settings.restore_dir / runtime.ACTIVE
        path.write_bytes(b'{"state":')
        for _ in range(2):
            with self.assertRaises(backups.BackupError):
                runtime.apply_pending_restore_for_startup()
            with self.assertRaises(backups.BackupError):
                runtime.guard_normal_start()
            self.assert_original()
            self.assertEqual(path.read_bytes(), b'{"state":')

    def test_record_limit_enforced_before_publication(self):
        target = settings.restore_dir / "local.json"
        runtime.write_json(target, {"note": "é" * 512000})
        self.assertEqual(runtime._read(target.name)["note"], "é" * 512000)
        with self.assertRaises(backups.BackupError):
            runtime.write_json(target, {"note": "é" * 1100000})
        self.assertEqual(runtime._read(target.name)["note"], "é" * 512000)

    def test_empty_disk_never_reinitialized_when_old_data_remains(self):
        backups.cancel_pending_restore()
        settings.db_path.rename(settings.data_dir / "retained")
        for _ in range(2):
            with self.assertRaises(backups.BackupError):
                runtime.apply_pending_restore_for_startup()
            self.assertFalse(settings.db_path.exists())

    def test_damaged_linked_installation_keeps_its_credentials_and_files(self):
        secret = settings.remote_https_session_path
        secret.parent.mkdir(parents=True, exist_ok=True)
        secret.write_bytes(b"synthetic-session")
        settings.db_path.write_bytes(b"unreadable-original")
        for _ in range(2):
            with self.assertRaises(backups.BackupError):
                runtime.apply_pending_restore_for_startup()
            self.assertEqual(settings.db_path.read_bytes(), b"unreadable-original")
            self.assertEqual(secret.read_bytes(), b"synthetic-session")
            self.assertFalse(list(settings.restore_dir.glob("operation-*")))

    def test_unknown_bytes_in_live_store_block_rollback(self):
        def stop(name):
            if name == "after:new:knowledge/files":
                (settings.knowledge_files_dir / "entry.txt").write_bytes(b"unverified")
                raise OSError("interrupted write")

        with patch.object(runtime, "_boundary", stop), self.assertRaises(backups.BackupError):
            runtime.apply_pending_restore_for_startup()
        for _ in range(2):
            with self.assertRaises(backups.BackupError):
                runtime.apply_pending_restore_for_startup()
            state = runtime._active()
            work, old, _ = runtime._paths(state)
            for path, data in [(settings.data_dir, b"unverified"), (old, b"current"), (work / "request", b"backup")]:
                self.assertEqual((path / "knowledge/files/entry.txt").read_bytes(), data)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        os.environ["HOMESERVER_DATA_DIR"] = temp
        from app import database
        from app.config import settings
        from app.services import backups, restore_runtime as runtime
        from app.services import homeserver_app_prebuilt as prebuilt, homeserver_app_resources as resources
        unittest.main(verbosity=2)
