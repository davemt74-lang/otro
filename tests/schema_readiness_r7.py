"""R7 H1 Windows schema and component prerequisites. All fixtures are synthetic."""

from __future__ import annotations

import ast
import hashlib
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import database
from app.services import component_packages
from app.services.schema_readiness import verify_schema


class SchemaReadiness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="r7-schema-")
        cls.addClassCleanup(tmp.cleanup)
        cls.settings = replace(database.settings, data_dir=Path(tmp.name))
        with patch.object(database, "settings", cls.settings):
            database.initialize_database()
            database.initialize_database()

    def clone(self):
        replica = sqlite3.connect(":memory:")
        self.addCleanup(replica.close)
        with closing(self.open_read_only()) as source:
            source.backup(replica)
        return replica

    def open_read_only(self):
        return sqlite3.connect(self.settings.db_path.as_uri() + "?mode=ro&immutable=1", uri=True)

    def test_repeated_upgrade_read_only_no_side_effects(self):
        def contents():
            return {p.name: hashlib.sha256(p.read_bytes()).digest() for p in self.settings.data_dir.iterdir() if p.is_file()}

        before = contents()
        with closing(self.open_read_only()) as con:
            con.row_factory = sqlite3.Row
            sql = []
            con.set_trace_callback(sql.append)
            report = verify_schema(con)
            self.assertTrue(report["ready"], report["blockers"])
            self.assertEqual(report["version"], database.migration_files()[-1][0])
            self.assertEqual(set(report["features"]), {"core", *(p.stem for p in database.FEATURE_SCHEMA_PATHS)})
            self.assertTrue(all(v["ready"] for v in report["features"].values()))
            self.assertIs(con.row_factory, sqlite3.Row)
            self.assertFalse(con.in_transaction)
            self.assertEqual(con.total_changes, 0)
            self.assertTrue(all(s.upper().startswith(("SELECT ", "-- ")) for s in sql), sql[:5])
        self.assertEqual(contents(), before)

    def test_older_schema_needs_migration_but_is_not_migrated_by_inspection(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript(database.SCHEMA_PATH.read_text(encoding="utf-8"))
            con.execute("INSERT INTO schema_migrations(version) VALUES(1)")
            for version, path in database.migration_files()[:9]:
                database._apply_migration(con, version, path)
            old = con.serialize()
            report = verify_schema(con)
            self.assertEqual(report["version"], 10)
            self.assertFalse(report["ready"])
            self.assertEqual(old, con.serialize())

    def test_version_alone_cannot_hide_skipped_extensions(self):
        con = self.clone()
        con.executescript("""
            DROP TABLE food_monster_sync_policy;
            DROP INDEX idx_agent_voice_profiles_voice_key;
            CREATE INDEX idx_agent_voice_profiles_voice_key ON agent_voice_profiles(speaking_rate);
            ALTER TABLE agent_voice_profiles RENAME COLUMN sentence_silence TO wrong_column;
            DROP TRIGGER fm_kb5b_fts_insert;
        """)
        report = verify_schema(con)
        self.assertFalse(report["ready"])
        self.assertEqual(report["version"], report["expected_version"])
        self.assertIn("Missing table food_monster_sync_policy.", report["features"]["food_monster_sync_policy"]["blockers"])
        self.assertFalse(report["features"]["food_monster_knowledge_cache"]["ready"])
        voice = " ".join(report["features"]["agent_voice_profiles"]["blockers"])
        self.assertIn("idx_agent_voice_profiles_voice_key", voice)
        self.assertIn("sentence_silence", voice)
        self.assertTrue(report["features"]["agent_mission_chat_routes"]["ready"])

    def test_incomplete_migration_history_and_active_transaction(self):
        con = self.clone()
        con.execute("DELETE FROM schema_migrations WHERE version=52")
        report = verify_schema(con)
        self.assertTrue(con.in_transaction)
        self.assertEqual(report["version"], report["expected_version"])
        self.assertIn("history", " ".join(report["blockers"]))
        con.rollback()
        self.assertTrue(verify_schema(con)["ready"])

    def test_missing_extension_or_tail_script_blocks_healthy_database(self):
        con = self.clone()
        paths = list(database.FEATURE_SCHEMA_PATHS)
        path = paths[-1]
        paths[-1] = self.settings.data_dir / path.name
        with patch.object(database, "FEATURE_SCHEMA_PATHS", tuple(paths)):
            report = verify_schema(con)
            self.assertFalse(report["ready"])
            self.assertIn(path.name, report["features"][path.stem]["blockers"][0])
        with patch.object(database, "FEATURE_SCHEMA_PATHS", ()):
            self.assertFalse(verify_schema(con)["ready"])
        with patch.object(database, "migration_files", return_value=database.migration_files()[:-1]):
            self.assertFalse(verify_schema(con)["ready"])

    def test_denied_read_is_a_local_capability_blocker(self):
        con = self.clone()

        def policy(op, name, _col, _db, _source):
            if op == sqlite3.SQLITE_READ and name == "agent_voice_profiles":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        con.set_authorizer(policy)
        report = verify_schema(con)
        self.assertFalse(report["ready"])
        self.assertIn("Read denied", report["features"]["agent_voice_profiles"]["blockers"][0])
        with self.assertRaises(sqlite3.DatabaseError):
            con.execute("SELECT * FROM agent_voice_profiles")

    def test_package_lists_every_required_script(self):
        tree = ast.parse((ROOT / "HomeServer.spec").read_text(encoding="utf-8"))
        datas = next(keyword.value for node in ast.walk(tree) if isinstance(node, ast.Call)
                     and getattr(node.func, "id", None) == "Analysis" for keyword in node.keywords if keyword.arg == "datas")
        paths = [ast.literal_eval(node) for node in ast.walk(datas) if isinstance(node, ast.Tuple)]
        self.assertIn(("database/migrations", "database/migrations"), paths)
        for script in (database.SCHEMA_PATH, *database.FEATURE_SCHEMA_PATHS):
            self.assertTrue(script.is_file())
            self.assertEqual(paths.count((script.relative_to(ROOT).as_posix(), "database")), 1, script.name)

    def test_core_update_requires_both_runtime_fingerprints_before_replacement(self):
        with tempfile.TemporaryDirectory(prefix="r7-runtime-") as temp:
            root = Path(temp)
            files = {
                "HomeServer.exe": b"original core",
                "tools/browser/manifest.json": b'{"playwright":"1.58.0"}',
                "tools/browser/chrome.exe": b"browser",
                "tools/ffmpeg/manifest.json": b'{"version":"synthetic"}',
                "tools/ffmpeg/ffmpeg.exe": b"media",
                "tools/ffmpeg/ffprobe.exe": b"probe",
            }
            for name, data in files.items():
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(data)
            package = component_packages.inventory(root, "2.4")
            self.assertEqual(package["platform"], "windows-x64")
            component_packages.verify_runtimes(root, package)
            for name in ("tools/browser/chrome.exe", "tools/ffmpeg/ffprobe.exe"):
                (root / name).write_bytes(b"x" * len(files[name]))
                with self.assertRaisesRegex(ValueError, "complete HomeServer installer"):
                    component_packages.verify_runtimes(root, package)
                self.assertEqual((root / "HomeServer.exe").read_bytes(), files["HomeServer.exe"])
                (root / name).write_bytes(files[name])


if __name__ == "__main__":
    unittest.main(verbosity=2)
