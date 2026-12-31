"""R7 independent H2 checkpoint and clean-machine recovery rehearsal."""
from __future__ import annotations

import json
from pathlib import Path
import secrets
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import private_history as archive

History = archive.PrivateHistory
Error = archive.HistoryError
START = 1_735_689_600
RECORD, BLOB = "records/fit-42.json", "files/fit-42/body.bin"
OTHER = "records/quiet.json"
PROJECTION = {RECORD: b'{"approved":"record-marker"}', BLOB: b"private-attachment", OTHER: b"kept"}


class PrivateHistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="r7-history-")
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.source = base / "source"
        self.target = base / "separate"
        self.source.mkdir()
        self.target.mkdir()
        self.keys = {1: secrets.token_bytes(32), 2: secrets.token_bytes(32)}
        self.store = History(self.target, "home42", self.keys, rehearsal=True)

    def save(self, at=START, files=None, version=1, **kwargs):
        return self.store.capture(PROJECTION if files is None else files, str(at), key_version=version,
                                  covered_at=at, now=at, source=self.source, **kwargs)

    def test_full_window_rotation_and_clean_restore(self):
        points = []
        for i in range(291):
            at = START + 300 * i
            points.append(self.save(at, {OTHER: f"record-{i}".encode()}, 1 if i < 200 else 2))
        latest = points[-1]
        before = self.store.status(latest=latest, now=at)
        self.assertEqual(before["usable_points"], 291)
        self.assertEqual(before["required_key_versions"], [1, 2])
        self.assertFalse(before["protection_certified"])
        self.assertRaises(Error, self.store.consolidate, latest=latest, now=at)
        expected = {OTHER: b"record-290"}
        self.store.verify_restore(latest, latest=latest, now=at, expected=expected)
        self.assertEqual(self.store.consolidate(latest=latest, now=at), 2)
        self.assertEqual(self.store.status(latest=latest, now=at)["usable_points"], 289)
        unlock = secrets.token_bytes(32)
        kit = self.store.export_kit(latest=latest, unlock=unlock)
        self.assertNotIn(self.keys[1], kit)
        self.assertNotIn(self.keys[2], kit)
        self.assertNotIn(unlock, kit)
        self.assertNotIn(b"home42", kit)
        self.assertRaises(Error, History.from_kit, self.target, "home43", kit, unlock, rehearsal=True)
        self.assertRaises(Error, History.from_kit, self.target, "home42", kit, secrets.token_bytes(32), rehearsal=True)
        shutil.rmtree(self.source)
        clean, anchor = History.from_kit(self.target, "home42", kit, unlock, rehearsal=True)
        self.assertEqual(clean.recover(points[2], latest=anchor, now=at), {OTHER: b"record-2"})
        self.assertEqual(clean.recover(latest, latest=anchor, now=at), expected)
        self.assertRaises(Error, clean.recover, points[0], latest=anchor, now=at)
        current_only = History(self.target, "home42", {2: self.keys[2]}, rehearsal=True)
        self.assertRaises(Error, current_only.recover, points[2], latest=latest, now=at)
        self.assertEqual(current_only.recover(latest, latest=latest, now=at), expected)
        self.assertRaises(Error, current_only.consolidate, latest=latest, now=at)
        self.assertTrue(clean._path(points[2]).exists())
        print("PASS 291 full recovery points, 289 retained across the 24-hour boundary, rotated keys")

    def test_calendar_tiers(self):
        now = START + 420 * 86400
        points = []
        for i, seconds in enumerate([0, 60, 600, 6*86400, 23*86400, 63*86400, 364*86400, 400*86400]):
            points.append(dict(id=str(i), sequence=i, covered_at=now-seconds))
        self.assertEqual(archive.retained_ids(points, now), {"0", "1", "2", "3", "4", "5", "6"})

    def test_old_versions_do_not_restore_deleted_or_revoked_items(self):
        original = self.save()
        deleted = self.save(START+20, {OTHER: b"newer"})
        recreated = self.save(START+21)
        self.assertEqual(self.store.recover(original, latest=recreated, now=START+23), {OTHER: b"kept"})
        self.assertEqual(self.store.recover(deleted, latest=recreated, now=START+23), {OTHER: b"newer"})
        self.assertEqual(self.store.recover(recreated, latest=recreated, now=START+23, revoked=("fit-42",)), {OTHER: b"kept"})
        self.assertRaises(Error, self.store.recover, original, latest=original, now=START+23)
        self.assertRaises(Error, self.save, START+25, previous=deleted)

    def test_expiry_filters_entire_record_and_cannot_be_extended(self):
        point = self.save(expires_at={BLOB: START+60})
        latest = self.save(START+20, expires_at={BLOB: START+600})
        for item in (point, latest):
            self.assertEqual(self.store.recover(item, latest=latest, now=START+59), PROJECTION)
            self.assertEqual(self.store.recover(item, latest=latest, now=START+60), {OTHER:b"kept"})
        self.assertRaises(Error, self.save, START+60)
        self.assertRaises(Error, self.store.recover, latest, latest=latest, now=None)

    def test_interrupted_cleanup_and_copy_leave_last_recovery_intact(self):
        first = self.save()
        with patch.object(self.store, "_publish", side_effect=OSError("interrupted at catalog")):
            self.assertRaises(OSError, self.save, START+1)
        self.assertEqual(self.store.recover(first, latest=first, now=START+2), PROJECTION)
        latest = self.save(START+2)
        self.assertRaises(Error, self.store.verify_restore, latest, latest=latest, now=START+3, expected={})
        self.store.verify_restore(latest, latest=latest, now=START+3, expected=PROJECTION)
        with patch.object(self.store, "_publish", side_effect=OSError("interrupted during consolidation")):
            self.assertRaises(OSError, self.store.consolidate, latest=latest, now=START+3)
        self.assertEqual(self.store.recover(first, latest=latest, now=START+4), PROJECTION)
        with patch.object(archive.shutil, "disk_usage") as capacity:
            capacity.return_value.free = 1024
            self.assertRaises(Error, self.save, START+4)
        self.assertEqual(self.store.recover(latest, latest=latest, now=START+5), PROJECTION)
        self.assertEqual(self.store.status(latest=latest, now=START+5)["verified_restore"]["id"], latest["id"])

    def test_rollback_tamper_and_wrong_owner(self):
        first = self.save()
        original = (self.target / "history.vp3h").read_bytes()
        other = History(self.target, "home43", self.keys, rehearsal=True)
        self.assertRaises(Error, other.recover, first, latest=first, now=START)
        latest = self.save(START+10)
        for item in self.target.iterdir():
            raw = item.read_bytes()
            for marker in (b"private-attachment", b"record-marker", b"fit-42", b"home42", self.keys[1]):
                self.assertNotIn(marker, raw)
        self.store._path(latest).write_bytes(self.store._path(first).read_bytes())
        self.assertRaises(Error, self.store.recover, latest, latest=latest, now=START+15)
        self.assertEqual(self.store.recover(first, latest=latest, now=START+15), PROJECTION)
        status = self.store.status(latest=latest, now=START+15)
        self.assertEqual((status["age_seconds"],status["unavailable"]), (15,[latest["id"]]))
        (self.target / "history.vp3h").write_bytes(original)
        self.assertRaises(Error, self.store.recover, first, latest=latest, now=START+15)

    def test_trusted_source_time_and_durable_missed_window(self):
        first = self.save()
        for now in (None, START-1):
            self.assertIsNone(self.store.status(latest=first, now=now)["age_seconds"])
        self.assertRaises(Error, self.save, START-1)
        late = self.store.capture(PROJECTION, first["head"], key_version=1, source=self.source,
                                  covered_at=START, now=START+420)
        status = self.store.status(latest=late, now=START+420)
        self.assertEqual(status["age_seconds"], 420)
        self.assertTrue(status["overdue"])
        fresh = self.save(START+430, version=2)
        self.assertGreater(self.store.status(latest=fresh, now=START+430)["missed_windows"],0)
        self.assertRaises(Error, self.save, START+440, version=1)
        self.assertRaises(Error, self.save, START+430, {}, version=2)

    def test_no_implicit_volume_or_unsafe_projection(self):
        for files in ({BLOB:b"orphan"}, {"records/../owner":b"bad"}, {"security/owner.dat":b"bad"}):
            self.assertRaises(Error, self.save, START, files)
        self.assertFalse(list(self.target.iterdir()))
        real = History(self.target, "home42", self.keys)
        self.assertRaises(Error, real.capture, PROJECTION, "id", key_version=1, source=self.source,
                          now=START, covered_at=START)
        self.assertRaises(Error, real.capture, PROJECTION, "id", key_version=1, source=self.target,
                          now=START, covered_at=START)

    def test_competing_writer(self):
        with self.store._writer():
            self.assertRaises(Error, self.save)
        checkpoint = self.save()
        self.assertEqual(self.store.recover(checkpoint, latest=checkpoint, now=START), PROJECTION)


if __name__ == "__main__":
    unittest.main(verbosity=2)
