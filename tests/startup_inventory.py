"""R7 H1/01. All data locations and prior-installation markers are disposable."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from desktop import bootstrap, inventory  # noqa: E402


def snapshot(root: Path) -> dict:
    return {
        p.relative_to(root): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None)
        for p in root.rglob("*")
    }


class InventoryTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="homeserver-inventory-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.local = self.home / "AppData" / "Local"
        self.local.mkdir(parents=True)
        self.preferred = self.local / "HomeServer" / "Data"
        self.legacy = self.home / ".homeserver"
        self.env = {}
        self.options = dict(home=self.home, local_app_data=self.local, platform_name="nt", environ=self.env)
        disks = patch.object(inventory, "_windows_disks", return_value=None)
        disks.start()
        self.addCleanup(disks.stop)

    def assert_stopped(self):
        before = snapshot(self.root)
        prior = self.env.copy()
        report = inventory.inspect_installation(**self.options)
        self.assertEqual(report["decision"], "review")
        self.assertIsNone(report["data_dir"])
        with self.assertRaises(inventory.InventoryError):
            bootstrap.prepare_data_directory(**self.options)
        self.assertEqual(before, snapshot(self.root))
        self.assertEqual(prior, self.env)

    def test_legacy_and_schema(self):
        self.legacy.mkdir()
        with closing(sqlite3.connect(self.legacy / "homeserver.db")) as db:
            db.executescript("CREATE TABLE schema_migrations(version INTEGER); INSERT INTO schema_migrations VALUES (31);")
        before = snapshot(self.root)
        report = inventory.inspect_installation(**self.options)
        self.assertEqual(report["decision"], "select")
        self.assertEqual(report["roots"][0]["schema_version"], 31)
        self.assertEqual(report["sqlite"]["version"], sqlite3.sqlite_version)
        self.assertTrue(report["sqlite"]["source_id"])
        self.assertEqual(report["data_dir"], str(self.legacy))
        self.assertEqual(before, snapshot(self.root))

    def test_wal_does_not_get_opened(self):
        self.preferred.mkdir(parents=True)
        with closing(sqlite3.connect(self.preferred / "homeserver.db")) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("CREATE TABLE schema_migrations(version INTEGER); INSERT INTO schema_migrations VALUES (31);")
            before = snapshot(self.root)
            item = inventory.inspect_installation(**self.options)["roots"][1]
            self.assertIn("homeserver.db-wal", item["database_files"])
            self.assertIsNone(item["schema_version"])
            self.assertEqual(before, snapshot(self.root))

    def test_denied_and_unknown_owner(self):
        self.legacy.mkdir()
        (self.legacy / "homeserver.db").write_bytes(b"locked")
        with patch.object(inventory, "_owned", return_value=False):
            self.assert_stopped()
        with patch.object(Path, "iterdir", side_effect=PermissionError("synthetic read denial")):
            self.assert_stopped()

    def test_missing_disk_and_empty_root(self):
        self.env["HOMESERVER_DATA_DIR"] = str(self.root / "unmounted" / "data")
        self.assert_stopped()
        self.preferred.mkdir(parents=True)
        self.env.clear()
        self.assert_stopped()
        self.env["HOMESERVER_DATA_DIR"] = str(self.preferred)
        self.assert_stopped()

    def test_override_does_not_hide_conflict(self):
        self.legacy.mkdir()
        (self.legacy / "homeserver.db").write_bytes(b"legacy")
        self.env["HOMESERVER_DATA_DIR"] = str(self.home / "custom")
        self.assert_stopped()
        self.preferred.mkdir(parents=True)
        (self.preferred / "homeserver.db").write_bytes(b"modern")
        self.env["HOMESERVER_DATA_DIR"] = str(self.preferred)
        self.assert_stopped()

    def test_replaced_or_missing_drive_even_after_reboot(self):
        with self.assertRaises(inventory.InventoryError):
            bootstrap.prepare_data_directory(allow_new=False, **self.options)
        state = bootstrap.prepare_data_directory(**self.options)
        bootstrap.confirm_data_directory(state)
        (self.preferred / "homeserver.db").write_bytes(b"original")
        self.env.clear()
        self.assertEqual(inventory.inspect_installation(**self.options)["decision"], "select")
        self.preferred.rename(self.root / "offline")
        self.assert_stopped()
        self.preferred.mkdir()
        (self.preferred / "homeserver.db").write_bytes(b"replacement")
        self.assert_stopped()
        with self.assertRaises(inventory.InventoryError):
            bootstrap.confirm_data_directory(state)

    def test_bootstrap_records_and_authority_do_not_move_with_copied_content(self):
        runtime = self.preferred / "runtime"
        runtime.mkdir(parents=True)
        (runtime / "bootstrap-state.json").write_text(json.dumps({"data_dir": str(self.legacy)}))
        self.assert_stopped()

    def test_shared_database_is_not_a_distinct_installation(self):
        self.preferred.mkdir(parents=True)
        source = self.root / "only-copy.db"
        source.write_bytes(b"fixture")
        (self.preferred / "homeserver.db").hardlink_to(source)
        self.assert_stopped()

    def test_missing_custom_override_must_not_create_default_data(self):
        self.env["HOMESERVER_DATA_DIR"] = str(self.root / "custom-data")
        state = bootstrap.prepare_data_directory(**self.options)
        bootstrap.confirm_data_directory(state)
        (self.root / "custom-data" / "homeserver.db").write_bytes(b"private")
        self.env.clear()
        self.assert_stopped()
        self.assertFalse(self.preferred.exists())

    def test_explicit_fresh_directory_is_not_an_empty_mount(self):
        custom = self.root / "disposable"
        custom.mkdir()
        self.env["HOMESERVER_DATA_DIR"] = str(custom)
        with patch.object(Path, "is_mount", return_value=True):
            self.assert_stopped()
        state = bootstrap.prepare_data_directory(**self.options)
        self.assertEqual(Path(state["data_dir"]), custom)
        self.assertFalse(list(custom.iterdir()))
        bootstrap.confirm_data_directory(state)
        # A previously selected location must never be initialized again.
        self.assert_stopped()

    def test_commit_is_not_an_independent_restore_or_a_status_report(self):
        restore = self.preferred / "restore"
        restore.mkdir(parents=True)
        commit = {"operation_id": "7" * 32, "status": "applied", "applied_at": "2026-12-28T11:00:00Z",
                  "schema_version": 31, "independent_verified": False}
        (restore / "last-commit.json").write_text(json.dumps(commit))
        (restore / "restore-result.json").write_text('{"status":"failed","error":"synthetic-secret"}')
        report = inventory.inspect_installation(**self.options)["roots"][1]
        self.assertEqual(report["last_committed_recovery"]["operation_id"], commit["operation_id"])
        self.assertIsNone(report["last_verified_recovery"])
        self.assertEqual(report["last_restore_report"]["status"], "failed")
        self.assertNotIn("synthetic-secret", str(report))

    def test_interrupted_swap_keeps_the_selected_root(self):
        (self.preferred / "restore").mkdir(parents=True)
        (self.preferred / "restore" / "active-restore.json").write_text("{}")
        before = snapshot(self.root)
        state = bootstrap.prepare_data_directory(**self.options)
        self.assertEqual(state["data_dir"], str(self.preferred))
        self.assertEqual(before, snapshot(self.root))
        bootstrap.confirm_data_directory(state)
        for _ in range(2):
            resumed = bootstrap.prepare_data_directory(**self.options, allow_new=False)
            self.assertEqual(resumed["directory_id"], state["directory_id"])

    def test_inventory_only_cli_never_imports_application(self):
        self.legacy.mkdir()
        (self.legacy / "homeserver.db").write_bytes(b"synthetic-personal-data")
        before = snapshot(self.home)
        output = self.root / "external.json"
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home), LOCALAPPDATA=str(self.local),
                   HOMESERVER_DATA_DIR=str(self.legacy))
        def invoke(*args):
            return subprocess.run([sys.executable, "-B", "desktop/launcher.py", *args], env=env,
                                  cwd=ROOT, capture_output=True,
                                  timeout=inventory.OFFLINE_DISK_TIMEOUT_SECONDS + 30 if "--inventory" in args else 80)
        check = invoke("--inventory", "--output", str(output))
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertEqual(json.loads(output.read_text())["decision"], "select")
        self.assertNotIn("synthetic-personal-data", output.read_text())
        self.assertNotEqual(invoke("--inventory", "--output", str(self.legacy / "result.json")).returncode, 0)
        self.assertEqual(before, snapshot(self.home))
        env["HOMESERVER_DATA_DIR"] = str(self.root / "absent-volume" / "Data")
        self.assertEqual(invoke("--headless").returncode, 25)
        self.assertFalse((self.root / "absent-volume").exists())
        self.assertEqual(before, snapshot(self.home))


if __name__ == "__main__":
    unittest.main(verbosity=2)
