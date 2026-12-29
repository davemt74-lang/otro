"""R5 capacity boundaries for two separate paths. ZIP backups do not back up rooms.

Private history tests sizing only. Upload and 2 GiB expansion use simulated I/O.
Entry and metadata tests extract actual small ZIPs into disposable directories.
Nothing is promoted to a live database.
"""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import database
from app.services import backups, private_history

MIB = 1024 * 1024
UPLOAD = 512 * MIB
EXPANDED = 2048 * MIB
ENTRIES = 10_000
DB = "database/homeserver.db"
DELTA = (-1, 0, 1)


class Capacity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.root = Path(scratch.name).resolve()
        local = replace(database.settings, data_dir=cls.root / "source")
        with patch.object(database, "settings", local):
            database.initialize_database()
        cls.db = local.db_path.read_bytes()
        cls.manifest = dict(format=backups.BACKUP_FORMAT, format_version=2,
                            schema_version=backups._validate_sqlite_database(local.db_path)["schema_version"],
                            coverage=dict(database=True, knowledge_files=True, app_data=False),
                            apps=[], app_data_bytes=0, app_data_files=0,
                            files=[dict(path=DB, size=len(cls.db), sha256=hashlib.sha256(cls.db).hexdigest())])

    def test_history_projection_size_only(self):
        chunk = bytes(MIB)
        files = {"inventory.json": b"{}", "records/studio.json": b"{}"}
        files.update({f"files/studio/part{i}.bin": chunk for i in range(511)})
        for delta in DELTA:
            with self.subTest(delta=delta):
                files["files/studio/end.bin"] = chunk[:MIB - 4 + delta]
                self.assertEqual(sum(map(len, files.values())), UPLOAD + delta)
                if delta > 0:
                    with self.assertRaisesRegex(private_history.HistoryError, "exceeds the supported size"):
                        private_history._check_files(files)
                else:
                    private_history._check_files(files)

    def test_upload_stream_counter_simulated_io(self):
        self.assertEqual(backups.settings.max_backup_upload_bytes, UPLOAD)
        chunk = bytes(MIB)
        for delta in DELTA:
            with self.subTest(delta=delta):
                full, tail = divmod(UPLOAD + delta, MIB)
                source, target = MagicMock(), MagicMock()
                source.read.side_effect = [chunk] * full + [chunk[:tail], b""]
                # Exercise the production byte counter without hashing or writing 1.5 GiB.
                with patch.object(backups, "_check_space"), patch.object(backups, "os"), \
                        patch.object(backups, "hashlib"):
                    if delta > 0:
                        with self.assertRaisesRegex(backups.BackupError, "upload exceeds") as err:
                            backups._sha256_stream_to_file(source, target, UPLOAD)
                        self.assertEqual(err.exception.status_code, 413)
                    else:
                        size, _ = backups._sha256_stream_to_file(source, target, UPLOAD)
                        self.assertEqual(size, UPLOAD + delta)
                    writes = target.open.return_value.__enter__.return_value.write.call_args_list
                    self.assertEqual(sum(len(call.args[0]) for call in writes), min(UPLOAD, UPLOAD + delta))

    def test_zip_size_preflight(self):
        class PreflightPassed(Exception):
            pass

        for limit in ("upload", "expanded"):
            for delta in DELTA:
                with self.subTest(limit=limit, delta=delta):
                    archive = MagicMock()
                    archive.stat.return_value.st_size = UPLOAD + delta if limit == "upload" else 1024
                    meta, payload = zipfile.ZipInfo(backups.MANIFEST_NAME), zipfile.ZipInfo(DB)
                    meta.file_size = 4096
                    payload.file_size = EXPANDED + delta - meta.file_size if limit == "expanded" else len(self.db)
                    manifest = self.manifest | {"files": [self.manifest["files"][0] | {"size": payload.file_size}]}
                    with patch.object(backups.zipfile, "ZipFile") as reader, \
                            patch.object(backups, "_check_space", side_effect=PreflightPassed) as space:
                        source = reader.return_value.__enter__.return_value
                        source.infolist.return_value = [meta, payload]
                        source.read.return_value = json.dumps(manifest).encode().ljust(meta.file_size)
                        target = self.root / "preflight"
                        if delta > 0:
                            reason = "restore-upload safety limit" if limit == "upload" else "expands beyond"
                            with self.assertRaisesRegex(backups.BackupError, reason):
                                backups._extract_and_validate_archive(archive, target)
                            space.assert_not_called()
                        else:
                            with self.assertRaises(PreflightPassed):
                                backups._extract_and_validate_archive(archive, target)
                            space.assert_called_once_with(target, meta.file_size + payload.file_size + 4096)
                        source.open.assert_not_called()

    def test_real_zip_entry_and_manifest_limits(self):
        for limit in ("entries", "manifest"):
            for delta in DELTA:
                with self.subTest(limit=limit, delta=delta):
                    raw = json.dumps(self.manifest).encode()
                    if limit == "manifest":
                        raw = raw.ljust(MIB + delta)
                    path = self.root / "small.zip"
                    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
                        archive.writestr(backups.MANIFEST_NAME, raw)
                        archive.writestr(DB, self.db)
                        # Directories count as entries without growing the metadata inventory.
                        if limit == "entries":
                            for i in range(ENTRIES + delta - 2):
                                archive.writestr(f"dir{i}/", b"")
                    target = self.root / f"{limit}{delta}"
                    if delta > 0:
                        reason = "too many entries" if limit == "entries" else "valid manifest"
                        with self.assertRaisesRegex(backups.BackupError, reason):
                            backups._extract_and_validate_archive(path, target)
                        self.assertFalse(target.exists())
                    else:
                        result = backups._extract_and_validate_archive(path, target)
                        self.assertEqual(result["manifest"], self.manifest)
                        self.assertEqual((target / DB).read_bytes(), self.db)
                        self.assertEqual((target / backups.MANIFEST_NAME).read_bytes(), raw)

    def test_payload_count_preflight_is_also_constrained_by_manifest_size(self):
        for delta in DELTA:
            with self.subTest(delta=delta):
                files = self.manifest["files"] + [
                    dict(path=f"knowledge/files/{i}", size=0, sha256=hashlib.sha256(b"").hexdigest())
                    for i in range(ENTRIES + delta - 2)]
                manifest = self.manifest | {"files": files}
                if delta > 0:
                    with self.assertRaisesRegex(backups.BackupError, "too many entries"):
                        backups._validate_manifest_shape(manifest)
                else:
                    self.assertEqual(len(backups._validate_manifest_shape(manifest)), ENTRIES + delta - 1)
                    self.assertGreater(len(json.dumps(manifest, separators=(",", ":")).encode()), MIB)


if __name__ == "__main__":
    unittest.main()
