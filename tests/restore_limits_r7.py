"""Disposable archive-boundary and rollback rehearsal for Revision 7 (6.1).

The 2 GiB zero recording is streamed into DEFLATE once. Its full bytes are
decoded and verified with sparse, disposable output. The large recording
uses simulated free space. Smaller archives also exercise upload and staging.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import restore_preflight_r7 as seed

MIB = 1024**2
MANIFEST = "manifest.json"
RECORDING = "app-data/synthetic/recording.raw"


def sparse(handle):
    """Windows requires an explicit request for sparse temporary storage."""
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes
        device = wintypes.HANDLE(msvcrt.get_osfhandle(handle.fileno()))
        returned = wintypes.DWORD()
        # FSCTL_SET_SPARSE on this disposable file only.
        if not ctypes.windll.kernel32.DeviceIoControl(
                device, 0x900C4, None, 0, None, 0, ctypes.byref(returned), None):
            raise ctypes.WinError()


class ZeroRecording(io.FileIO):
    """Only the test recording can use holes. Every accepted byte must be zero."""
    zeros = bytes(MIB)

    def __init__(self, path):
        super().__init__(path, "xb")
        sparse(self)

    def write(self, data):
        if data != self.zeros[:len(data)]:
            raise AssertionError("Unexpected bytes in the zero recording")
        self.seek(len(data), os.SEEK_CUR)
        return len(data)

    def flush(self):
        self.truncate(self.tell())
        super().flush()



def fill_archive(archive, contents, metadata_size=None, entries=None):
    for name, body in contents.items():
        archive.writestr(name, body.ljust(metadata_size) if name == MANIFEST and metadata_size else body)
    # Directory entries count toward the ZIP ceiling independently of the
    # manifest's byte ceiling. No directory entries are materialized on disk.
    for i in range((entries or len(contents)) - len(contents)):
        archive.writestr(f"dirs/{i}/", b"")


def add_record(manifest, path, size, digest):
    manifest["files"].append({"path": path, "size": size, "sha256": digest})
    manifest["apps"][0]["files"] += 1
    manifest["apps"][0]["bytes"] += size
    manifest["app_data_files"] += 1
    manifest["app_data_bytes"] += size


class Limits(unittest.TestCase):
    def setUp(self):
        self.archive = settings.data_dir / "boundary.zip"
        self.addCleanup(self.archive.unlink, missing_ok=True)
        self.live = seed.digest(settings.db_path.read_bytes())
        backups.stage_restore(io.BytesIO(original))
        self.old = seed.inventory(settings.pending_restore_dir)
        self.addCleanup(backups.cancel_pending_restore)

    def tearDown(self):
        self.assertEqual(seed.digest(settings.db_path.read_bytes()), self.live)
        self.assertFalse(list(settings.restore_dir.glob(".candidate-*")))
        self.assertFalse(list(settings.restore_dir.glob(".upload-*")))

    def reject(self, data):
        with self.assertRaises(backups.BackupError) as exc:
            backups.stage_restore(io.BytesIO(data))
        self.assertEqual(seed.inventory(settings.pending_restore_dir), self.old)
        return exc.exception

    def qualify(self, key, delta):
        """Exercise the catalog and restore reader independently."""
        target = limits[key] + delta
        with tempfile.TemporaryDirectory(dir=settings.data_dir) as scratch:
            out = Path(scratch)
            if delta > 0:
                with self.assertRaises(backups.BackupError):
                    backups._backup_summary(self.archive)
                with self.assertRaises(backups.BackupError) as err:
                    backups._extract_and_validate_archive(self.archive, out)
                self.assertFalse(list(out.iterdir()))
                status = f"rejected, {err.exception}"
            else:
                report = backups._backup_summary(self.archive)
                self.assertEqual(report["archive_sizes"][key], target)
                self.assertEqual(report["verification"], "inventory_only")
                if key == "expanded_bytes":
                    # Even on a large host never allocate a 2 GiB output fixture.
                    with patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=target)), \
                            self.assertRaises(backups.BackupError) as err:
                        backups._extract_and_validate_archive(self.archive, out)
                    self.assertEqual(err.exception.status_code, 507)
                    self.assertFalse(list(out.iterdir()))
                    real_open = Path.open

                    def open_output(path, *args, **kwargs):
                        if path == out / RECORDING and args == ("xb",):
                            return ZeroRecording(path)
                        return real_open(path, *args, **kwargs)

                    with patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=target+8*MIB)), \
                            patch.object(Path, "open", open_output):
                        restored = backups._extract_and_validate_archive(self.archive, out)
                    expected = next(r for r in restored["manifest"]["files"] if r["path"] == RECORDING)
                    self.assertEqual((out / RECORDING).stat().st_size, expected["size"])
                    self.assertEqual(backups._sha256_path(out / RECORDING), expected["sha256"])
                    status = "verified sparse extraction, low-space extraction refused"
                else:
                    restored = backups._extract_and_validate_archive(self.archive, out)
                    self.assertTrue(restored["file_count"])
                    status = "verified extraction"
            print(f"R7 boundary {key}={target} {status}", flush=True)

    def test_limits_and_zip_bytes(self):
        self.assertEqual(limits, dict(zip_bytes=512*MIB, expanded_bytes=2048*MIB,
                                      entries=10000, manifest_bytes=MIB))
        for delta in (-1, 0, 1):
            # ZIP permits a prefix. Seek across a hole to keep the payload small.
            with self.archive.open("wb") as handle:
                sparse(handle)
                handle.seek(limits["zip_bytes"] + delta - len(original))
                handle.write(original)
            self.qualify("zip_bytes", delta)

    def test_entries_and_manifest_bytes(self):
        for key in ("entries", "manifest_bytes"):
            for delta in (-1, 0, 1):
                target = limits[key] + delta
                with zipfile.ZipFile(self.archive, "w", zipfile.ZIP_DEFLATED) as archive:
                    fill_archive(archive, contents, target if key == "manifest_bytes" else None,
                                 target if key == "entries" else None)
                self.qualify(key, delta)

    def test_expanded_bytes_with_streamed_recording(self):
        base = settings.data_dir / "recording.zip"
        self.addCleanup(base.unlink, missing_ok=True)
        path = RECORDING
        metadata_size = 128 * 1024
        payload = {k: v for k, v in contents.items() if k != MANIFEST}
        size = limits["expanded_bytes"] - metadata_size - sum(map(len, payload.values()))
        digest = hashlib.sha256()
        block = bytes(MIB)
        with zipfile.ZipFile(base, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
            with archive.open(path, "w", force_zip64=True) as recording:
                for i in range(0, size, len(block)):
                    part = block[:size-i]
                    recording.write(part)
                    digest.update(part)
            fill_archive(archive, payload)
        manifest = json.loads(contents[MANIFEST])
        add_record(manifest, path, size, digest.hexdigest())
        data = json.dumps(manifest).encode()
        self.assertLess(len(data), metadata_size - 1)
        for delta in (-1, 0, 1):
            shutil.copyfile(base, self.archive)
            with zipfile.ZipFile(self.archive, "a", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(MANIFEST, data.ljust(metadata_size + delta))
            self.qualify("expanded_bytes", delta)

    def test_tiny_files_and_incompressible_recording(self):
        payload = dict(contents)
        manifest = json.loads(payload.pop(MANIFEST))
        for i in range(129):
            name = f"app-data/synthetic/recording-{i}.raw"
            data = payload[name] = os.urandom(512 * 1024 if not i else 1)
            add_record(manifest, name, len(data), seed.digest(data))
        payload[MANIFEST] = json.dumps(manifest).encode()
        with zipfile.ZipFile(self.archive, "w", zipfile.ZIP_DEFLATED) as archive:
            fill_archive(archive, payload)
        data = self.archive.read_bytes()
        self.assertGreater(len(data), 512 * 1024)
        for name, size in (("max_backup_upload_bytes", len(data)),
                           ("max_backup_uncompressed_bytes", sum(map(len, payload.values())))):
            with patch.object(backups, "settings", replace(settings, **{name: size-1})):
                self.reject(data)
            for capacity in (size, size+1):
                with patch.object(backups, "settings", replace(settings, **{name: capacity})):
                    backups.stage_restore(io.BytesIO(data))
                    self.assertTrue(backups.pending_restore_info()["valid"])
                    self.old = seed.inventory(settings.pending_restore_dir)
            with patch.object(backups, "settings", replace(settings, **{name: size-1})):
                self.assertFalse(backups.pending_restore_info()["valid"])

    def test_encrypted_payload_is_never_listed_as_usable(self):
        # Set both directory and local flags on a non-manifest member.
        data = bytearray(original)
        with zipfile.ZipFile(io.BytesIO(original)) as archive:
            name = b"database/homeserver.db"
            local = archive.getinfo(name.decode()).header_offset
            central = data.index(name, archive.start_dir) - 46
        self.assertEqual(data[central:central+4], b"PK\x01\x02")
        data[local+6] |= 1
        data[central+8] |= 1
        self.assertIn("Encrypted", str(self.reject(data)))
        path = settings.backups_dir / "HomeServer-Backup-unsupported.zip"
        self.addCleanup(path.unlink, missing_ok=True)
        path.write_bytes(data)
        row = next(r for r in backups.list_backups() if r["name"] == path.name)
        self.assertTrue(row["invalid"])

    def test_no_pruning_on_failed_completed_archive_verification(self):
        before = seed.inventory(settings.backups_dir)
        with patch.object(backups, "_extract_and_validate_archive", side_effect=backups.BackupError("full", 507)), \
                patch.object(backup_protection, "prune_backups") as prune, self.assertRaises(backups.BackupError):
            backups.create_backup()
        prune.assert_not_called()
        self.assertEqual(before, seed.inventory(settings.backups_dir))

    def test_insufficient_rollback_keeps_prior_staging(self):
        enough_to_unpack = sum(map(len, contents.values())) + 4096*len(contents) + backups._STAGE_RESERVE
        with patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=enough_to_unpack)):
            error = self.reject(original)
        self.assertEqual(error.status_code, 507)
        self.assertIn("rollback", str(error))
        self.assertTrue(backups.pending_restore_info()["valid"])

    def test_retention_does_not_count_corrupt_or_replaced_archives(self):
        # The damaged payload still has a valid ZIP CRC and correct sizes.
        with tempfile.TemporaryDirectory(dir=settings.data_dir) as root:
            location = Path(root)
            old, new = [location / f"HomeServer-Backup-{part}.zip" for part in ("old", "new")]
            old.write_bytes(original)
            broken = dict(contents)
            broken[seed.DOC] = bytes(len(broken[seed.DOC]))
            with zipfile.ZipFile(new, "w") as bundle:
                for key, payload in broken.items():
                    bundle.writestr(key, payload)
            rules = dict(retain_manual=1, retain_automatic=1, retain_pre_restore=1)
            # Redirect backup lookup only. All destructive callbacks are
            # restricted to this test directory.
            with patch.object(backup_protection, "policy", return_value=rules), \
                    patch.object(backups, "backup_path", side_effect=lambda n: location/n):
                def prune():
                    inventory = [backups._backup_summary(path) for path in (new, old)]
                    return backup_protection.prune_backups(inventory, backups.delete_backup)
                self.assertEqual(prune()["held"], ["manual"])
                self.assertEqual(old.read_bytes(), original)
                new.write_bytes(original)
                extract = backups._extract_and_validate_archive
                def swap(*args):
                    report = extract(*args)
                    new.write_bytes(b"replaced")
                    return report
                with patch.object(backups, "_extract_and_validate_archive", side_effect=swap):
                    self.assertEqual(prune()["held"], ["manual"])
                self.assertEqual(old.read_bytes(), original)
                new.write_bytes(original)
                self.assertEqual(prune()["deleted"], [old.name])
                self.assertEqual(new.read_bytes(), original)

    def test_live_app_rollback_reserve_even_without_incoming_apps(self):
        from app.services import restore_runtime
        # Isolate the budget from archive validation. An earlier version
        # of the backup did not cover the current app-data tree.
        path = settings.data_dir / "app-data" / "synthetic" / "extra"
        path.write_bytes(bytes(8*MIB))
        self.addCleanup(path.unlink)
        data = {"app_data":{"included":False}, "manifest":{"files":[]}}
        with patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=36*MIB)), \
                self.assertRaisesRegex(backups.BackupError, "rollback"):
            restore_runtime.check_rollback_space(data)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="hs-r7-archive-") as root:
        os.environ["HOMESERVER_DATA_DIR"] = root
        from app.config import settings
        from app.services import backup_protection, backups

        assert settings.data_dir == Path(root)
        seed.settings, seed.backups = settings, backups
        limits = backups.restore_limits()
        original = seed.fixture()
        with zipfile.ZipFile(io.BytesIO(original)) as fixture:
            contents = {key: fixture.read(key) for key in fixture.namelist()}
        unittest.main(verbosity=2)
