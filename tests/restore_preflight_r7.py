"""Exercise restore preflight using only synthetic, isolated HomeServer snapshots."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

DOC = "knowledge/files/document.txt"
AUDIO = "knowledge/files/attachments/" + "a" * 32 + ".wav"
APP = "app-data/synthetic/sqlite/data.db"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def inventory(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): digest(p.read_bytes()) for p in root.rglob("*") if p.is_file()}


def fixture() -> bytes:
    from app.database import db, initialize_database

    initialize_database()
    document, audio = b"synthetic document", b"synthetic attachment"
    (settings.knowledge_files_dir / "attachments").mkdir(parents=True)
    (settings.data_dir / DOC).write_bytes(document)
    (settings.data_dir / AUDIO).write_bytes(audio)
    transient = settings.knowledge_files_dir / ".incoming"
    transient.mkdir()
    (transient / "partial.part").write_bytes(b"not yet confirmed")
    with db() as con:
        item = con.execute(
            "INSERT INTO knowledge_items(title,kind,content_hash) VALUES('Test','document',?)",
            (digest(document),),
        ).lastrowid
        con.execute(
            "INSERT INTO knowledge_documents(knowledge_item_id,stored_name,original_name,size_bytes) VALUES(?,?,?,?)",
            (item, "document.txt", "document.txt", len(document)),
        )
        asset = {"stored_name": AUDIO.removeprefix("knowledge/files/"), "sha256": digest(audio), "size_bytes": len(audio)}
        con.execute("INSERT INTO knowledge_items(title,metadata_json) VALUES('Test',?)", (json.dumps({"assets": [asset]}),))
        con.execute(
            """INSERT INTO homeserver_apps(app_id,app_key,name,app_class,source_type,lifecycle_state)
               VALUES('synthetic','vp3.notes','Test','system','vp3_system','installed')"""
        )
    app_db = settings.data_dir / APP
    app_db.parent.mkdir(parents=True)
    with sqlite3.connect(app_db) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE example(value)")
        con.execute("INSERT INTO example VALUES('known')")
    con.close()
    return Path(backups.create_backup()["path"]).read_bytes()


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.state = backups.stage_restore(io.BytesIO(original))
        self.pending = settings.pending_restore_dir
        self.baseline = inventory(self.pending)
        self.live = digest(settings.db_path.read_bytes())

    def tearDown(self):
        self.assertEqual(digest(settings.db_path.read_bytes()), self.live)
        backups.cancel_pending_restore()

    def rejected(self, data=None):
        with self.assertRaises(backups.BackupError) as failure:
            backups.stage_restore(io.BytesIO(original if data is None else data))
        self.assertEqual(inventory(self.pending), self.baseline)
        return failure.exception.status_code

    def test_unambiguous_portable_paths(self):
        for path in ("a//b", "./a", "a/../b", "a/CON .txt", "a/NUL", "a/LPT¹.txt", "a/b:stream", "a/b."):
            with self.subTest(path=path), self.assertRaises(backups.BackupError):
                backups._safe_member_name("knowledge/files/" + path)

    def test_incomplete_backup_never_displaces_a_recovery_point(self):
        from app.services import backup_protection

        with patch.object(backup_protection, "prune_backups") as prune:
            backups.create_backup("pre-restore")
            before = inventory(settings.backups_dir)
            live_audio = settings.data_dir / AUDIO
            moved = live_audio.rename(settings.data_dir / "outside.wav")
            try:
                with self.assertRaisesRegex(backups.BackupError, "document or attachment"):
                    backups.create_backup("manual")
                self.assertEqual(inventory(settings.backups_dir), before)
                prune.assert_not_called()
            finally:
                moved.rename(live_audio)

    def test_payload_matches_database_rows_and_app_coverage(self):
        with zipfile.ZipFile(io.BytesIO(original)) as archive:
            payload = {name: archive.read(name) for name in archive.namelist()}
        self.assertFalse(any(".incoming" in key for key in payload))
        for issue in ("doc", "audio", "missing", "coverage", "app-totals", "wrong-app", "duplicate", "bad-size"):
            with self.subTest(issue=issue):
                contents = payload.copy()
                manifest = json.loads(contents.pop("manifest.json"))
                entries = manifest["files"]
                if issue in ("doc", "audio"):
                    path = AUDIO if issue == "audio" else DOC
                    changed = contents[path] = b"!" + contents[path][1:]
                    next(item for item in entries if item["path"] == path)["sha256"] = digest(changed)
                elif issue == "missing":
                    del contents[AUDIO]
                    manifest["files"] = [item for item in entries if item["path"] != AUDIO]
                elif issue == "coverage":
                    manifest["coverage"]["app_data"] = False
                elif issue == "app-totals":
                    manifest["apps"][0]["bytes"] += 1
                elif issue == "wrong-app":
                    manifest["apps"][0]["app_key"] = "another"
                elif issue == "bad-size":
                    entries[0]["size"] += 0.25
                metadata = json.dumps(manifest)
                if issue == "duplicate":
                    metadata = '{"format_version": 2,' + metadata[1:]
                binary = io.BytesIO()
                with zipfile.ZipFile(binary, "w", zipfile.ZIP_DEFLATED) as output:
                    output.writestr("manifest.json", metadata)
                    for path, data in contents.items():
                        output.writestr(path, data)
                self.rejected(binary.getvalue())

    def test_space_and_expansion_limits_apply_before_extraction(self):
        with patch.object(backups.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            self.assertEqual(self.rejected(), 507)
        with patch.object(backups.shutil, "disk_usage", return_value=SimpleNamespace(free=len(original) + 2 * 1024**2)):
            self.assertEqual(self.rejected(), 507)
        declared = sum(row["size"] for row in json.loads((self.pending / "manifest.json").read_bytes())["files"])
        for config in (replace(settings, max_backup_entries=3), replace(settings, max_backup_uncompressed_bytes=declared - 1)):
            with patch.object(backups, "settings", config):
                self.rejected()
                self.assertFalse(backups.pending_restore_info()["valid"])

    def test_recheck_all_staged_files_and_metadata(self):
        self.assertTrue(backups.pending_restore_info()["valid"])
        self.assertEqual(inventory(self.pending), self.baseline)
        for extra in ("database/homeserver.db-wal", "knowledge/files/other", APP + "-shm", APP + "-wal", APP + "-journal"):
            path = self.pending / extra
            path.touch()
            self.assertFalse(backups.pending_restore_info()["valid"])
            path.unlink()
        manifest = self.pending / "manifest.json"
        manifest.write_bytes(manifest.read_bytes() + b" ")
        self.assertFalse(backups.pending_restore_info()["valid"])

    def test_declared_app_journal_rejected_even_with_matching_digest_and_totals(self):
        with zipfile.ZipFile(io.BytesIO(original)) as archive:
            payload = {name: archive.read(name) for name in archive.namelist()}
        manifest = json.loads(payload.pop("manifest.json"))
        journal = b"synthetic sidecar"
        payload[APP + "-wal"] = journal
        manifest["files"].append({"path": APP + "-wal", "size": len(journal), "sha256": digest(journal)})
        manifest["app_data_files"] += 1
        manifest["app_data_bytes"] += len(journal)
        manifest["apps"][0]["files"] += 1
        manifest["apps"][0]["bytes"] += len(journal)
        binary = io.BytesIO()
        with zipfile.ZipFile(binary, "w", zipfile.ZIP_DEFLATED) as output:
            output.writestr("manifest.json", json.dumps(manifest))
            for path, data in payload.items():
                output.writestr(path, data)
        self.rejected(binary.getvalue())

    def test_older_state_cannot_inherit_a_different_manifest(self):
        path = self.pending / "restore-state.json"
        stale = dict(self.state, file_count=self.state["file_count"] + 1)
        path.write_text(json.dumps(stale), encoding="utf-8")
        self.assertFalse(backups.pending_restore_info()["valid"])
        stale.pop("manifest_sha256")
        path.write_text(json.dumps(stale), encoding="utf-8")
        self.assertFalse(backups.pending_restore_info()["valid"])

    def test_hardlink_with_identical_bytes_is_rejected(self):
        path = self.pending / DOC
        path.unlink()
        os.link(settings.data_dir / DOC, path)
        self.assertFalse(backups.pending_restore_info()["valid"])

    def test_interrupted_publication_preserves_previous_even_when_rollback_fails(self):
        previous = settings.restore_dir / ".pending-before-stage"
        rename = os.replace

        def blocked(source, destination):
            if destination == self.pending:
                raise PermissionError("synthetic file lock")
            rename(source, destination)

        with patch.object(backups.os, "replace", side_effect=blocked), self.assertRaises(backups.BackupError):
            backups.stage_restore(io.BytesIO(original))
        self.assertEqual(inventory(previous), self.baseline)
        for _ in range(2):
            backups.recover_interrupted_stage()
            self.assertEqual(inventory(self.pending), self.baseline)
        self.assertTrue(backups.pending_restore_info()["valid"])

    def test_active_operation_blocks_stage_and_cancel(self):
        journal = settings.restore_dir / "active-restore.json"
        journal.touch()
        try:
            self.assertEqual(self.rejected(), 409)
            with self.assertRaises(backups.BackupError):
                backups.cancel_pending_restore()
            self.assertEqual(inventory(self.pending), self.baseline)
        finally:
            journal.unlink()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="homeserver-r7-preflight-") as data_dir:
        os.environ["HOMESERVER_DATA_DIR"] = data_dir
        from app.config import settings
        from app.services import backups

        assert settings.data_dir == Path(data_dir)
        original = fixture()
        unittest.main(verbosity=2)
