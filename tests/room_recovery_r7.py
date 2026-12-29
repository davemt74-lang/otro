"""R5 Phase 2. Recover a lost local member using the surviving R7 witness.

Use the reviewed Studio GLB selected by tests/room_layout_r7.py. The owner kit,
history, replacement and local store are separate disposable directories on
one test volume. This rehearsal cannot certify independent physical storage.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from room_layout_r7 import asset_file
from private_store_r7 import KEY
from app.services import private_store as storage
from app.services.private_access_r7 import Scope
from app.services.private_checkpoints import CheckpointJob
from app.services.private_history import HistoryError
from app.services.private_recovery_r7 import MemberRecovery
from app.services.room_layout_r7 import STUDIO01_SHA256, studio_layout
from app.services.room_store_r7 import RoomStore


SCOPE = Scope("owner", "me", "owner", "pc", "owner", "studio1", "owner")
ACTIONS = frozenset({"room.read", "room.save", "room.delete"})
DENIED = (storage.Refused, storage.Unavailable)


def approved(scope, site, action):
    return scope == SCOPE and site == "office" and action in ACTIONS


def grant(rooms):
    return rooms.open(SCOPE, site="office", actions=ACTIONS, owner_confirmed=True)


def reopen(control):
    return storage.PrivateStore(control, SCOPE.account, KEY)


def read_in_new_process(control):
    """Read only the recovered store, with fresh grants and no installed sample."""
    store = reopen(control)
    rooms = RoomStore(store, current=approved)
    access = grant(rooms)
    version = rooms.read(access)
    return {
        "base": hashlib.sha256(version["base"]).hexdigest(),
        "layout": storage._digest(storage._json(version["layout"])),
        "history": storage._digest(storage._json(version["history"])),
        "head": version["head"],
        "receipt": rooms.receipt(access, operation="edit"),
        "sequence": store.status()["sequence"],
    }


class RoomRecovery(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.source = self.root / "source"
        self.control = self.source / "control"
        self.member = self.source / "one"
        self.history = self.root / "history"
        self.kits = self.root / "kits"
        for path in (self.control, self.member, self.history, self.kits):
            path.mkdir(parents=True)
        self.store = reopen(self.control)
        self.store.initialize([self.member], level="local", rehearsal=True)
        self.rooms = RoomStore(self.store, current=approved)
        self.access = grant(self.rooms)
        self.unlock = os.urandom(32)
        self.job = CheckpointJob(self.history, self.kits, SCOPE.account, self.unlock, rehearsal=True)
        self.base = asset_file().read_bytes()
        self.original = studio_layout(self.base)
        self.moved = studio_layout(self.base, shift_um=200_000)
        self.r0 = self.rooms.save(self.access, operation="create", parent=None,
                                  layout=self.original, base=self.base)
        self.assertEqual(self.r0["status"], "rehearsal_verified")

    def edit(self):
        saved = self.rooms.save(self.access, operation="edit", parent=self.r0["head"],
                                layout=self.moved)
        self.assertEqual(saved["status"], "rehearsal_verified")
        self.assertEqual(self.store.status()["sequence"], 2)
        return saved

    def checkpoint(self, *, initialize=True):
        info = self.job.checkpoint(self.store, source=self.source, initialize=initialize)
        self.assertFalse(info["protection_certified"])
        # Reopen using only the independent owner kit. No prior in-memory key cache.
        self.job = CheckpointJob(self.history, self.kits, SCOPE.account, self.unlock, rehearsal=True)
        return self.job.review(now=int(time.time()))

    def lose_member(self):
        if self.member.exists():
            self.member.rename(self.root / "offline")
        self.spare = self.root / "spare"
        self.spare.mkdir()
        rec = self.recovery()
        self.assertEqual(rec.step()["phase"], "restricted")
        self.assertTrue(rec.status()["writes_paused"])
        self.assertRaises(DENIED, self.rooms.read, self.access)
        return rec

    def recovery(self):
        return MemberRecovery(reopen(self.control), eligible=lambda p, level, i:
                              p == self.spare and level == "local" and i == 0)

    def replace_member(self, rec):
        preview = rec.preview(self.job)
        self.assertRaises(storage.Refused, rec.accept_point, self.job, preview=preview,
                          owner_confirmed=False)
        rec.accept_point(self.job, preview=preview, owner_confirmed=True)
        rec.approve(self.spare, generation=rec.status()["generation"], index=0, owner_confirmed=True)
        for _ in range(8):
            # Reopen the supervisor each time, including between staging and cutover.
            result = self.recovery().step(limit=1, job=self.job)
            if result["phase"] == "verified":
                self.assertEqual(result["confirmed_losses"], 0)
                self.assertFalse(result["zero_loss_certified"])
                self.assertFalse(result["writes_paused"])
                self.assertGreater(result["generation"], 1)
                self.assertFalse(self.member.exists())
                self.assertTrue(storage._database(self.spare).is_file())
                return
        self.fail("The approved replacement did not reach verified status")

    def test_clean_replacement_two_process_restarts_and_receipt_reconciliation(self):
        r1 = self.edit()
        verified = self.rooms.read(self.access)
        self.assertEqual(verified["layout"], self.moved)
        self.assertEqual([v["layout"] for v in verified["history"]], [self.original, self.moved])
        expected = {"base": STUDIO01_SHA256, "layout": storage._digest(storage._json(self.moved)),
                    "history": storage._digest(storage._json(verified["history"])),
                    "head": r1["head"], "receipt": r1, "sequence": 2}
        files = self.checkpoint()
        self.assertTrue(any(data == self.base for data in files.values()))
        self.replace_member(self.lose_member())
        self.assertRaises(DENIED, self.rooms.read, self.access)
        self.assertRaises(DENIED, self.rooms.receipt, self.access, operation="edit")
        self.assertRaises(DENIED, self.rooms.save, self.access, operation="late",
                          parent=r1["head"], layout=self.original)

        # A missing or newer installed asset cannot substitute for the archived base.
        replacement = self.root / "studio.glb"
        for installed in (False, True):
            if installed:
                replacement.write_bytes(self.base[:-1] + bytes([self.base[-1] ^ 1]))
            raw = subprocess.check_output(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--cold-read", str(self.control)],
                env={**os.environ, "VP3_STUDIO_GLB": str(replacement)}, timeout=45)
            self.assertEqual(json.loads(raw), expected)
        # Correct local authorization must still be supplied after cutover.
        revoked = RoomStore(reopen(self.control), current=lambda *_: False)
        self.assertRaises(DENIED, grant, revoked)
        fresh = RoomStore(reopen(self.control), current=approved)
        access = grant(fresh)
        self.assertEqual(fresh.receipt(access, operation="edit"), r1)
        # Generic private access and isolated member review must still omit rooms.
        record = fresh.record(access)
        now = int(time.time())
        self.assertRaises(storage.Refused, self.store.read, record, SCOPE.profile, now=now)
        anchor = self.store.recovery_anchor()
        recovered = self.store.recover_member(self.spare, anchor,
                                              trusted_sha256=storage._digest(anchor), now=now)
        self.assertNotIn(record, recovered)
        self.assertEqual(self.store.status()["sequence"], 2)
        fresh.save(access, operation="undo", parent=r1["head"], layout=self.original)
        self.assertEqual(fresh.read(access)["layout"], self.original)
        self.assertEqual(self.store.status()["sequence"], 3)

    def test_actual_checkpoint_clock_and_sequence_are_separate_from_confirmation(self):
        def status(when):
            return self.rooms.coverage(self.access, now=when)

        initial = status(int(time.time()))
        self.assertIsNone(initial["last_verified_at"])
        self.assertIsNone(initial["overdue"])
        self.assertFalse(initial["covered"])
        self.checkpoint()
        current = status(int(time.time()))
        self.assertTrue(current["covered"])
        self.assertFalse(current["overdue"])
        self.assertFalse(current["zero_loss_certified"])
        verified = current["last_verified_at"]
        earlier = status(verified-1)
        self.assertFalse(earlier["covered"])
        self.assertIsNone(earlier["age_seconds"])
        self.assertIsNone(earlier["overdue"])
        self.assertTrue(status(verified+420)["overdue"])
        self.edit()
        later = status(verified+420)
        self.assertTrue(later["overdue"])
        self.assertFalse(later["covered"])
        self.assertEqual(later["last_verified_at"], verified)
        self.assertFalse(later["zero_loss_certified"])
        self.checkpoint(initialize=False)
        self.assertTrue(status(int(time.time()))["covered"])

    def test_copied_witness_and_revoked_profile_never_authorize_recovery(self):
        self.edit()
        self.checkpoint()
        copy = shutil.copytree(self.control, self.root / "copied-control")
        self.assertRaises(storage.Unavailable, reopen(copy).status)
        self.store.fence(generation=1, revoke=SCOPE.profile)
        self.assertRaises(DENIED, grant, self.rooms)
        self.assertRaises(DENIED, self.rooms.read, self.access)
        rec = self.lose_member()
        self.assertRaises(storage.Refused, rec.preview, self.job)
        self.assertTrue(rec.status()["writes_paused"])
        self.assertFalse(any(self.spare.iterdir()))

    def test_stale_point_cannot_overwrite_a_newer_acknowledged_edit(self):
        self.checkpoint()
        self.edit()
        before = self.store.status()
        rec = self.lose_member()
        self.assertRaises(storage.Refused, rec.preview, self.job)
        self.assertTrue(rec.status()["writes_paused"])
        self.assertEqual(self.store.status()["head"], before["head"])
        self.assertEqual(self.store.status()["sequence"], 2)
        self.assertFalse(any(self.spare.iterdir()))

    def test_unacknowledged_member_write_needs_fresh_authorization_and_exact_bytes(self):
        self.checkpoint()

        def unplug(point, _index):
            if point == "before_witness":
                self.member.rename(self.root / "offline")

        request = dict(operation="edit", parent=self.r0["head"], layout=self.moved)
        with patch.object(storage, "_boundary", side_effect=unplug):
            result = self.rooms.save(self.access, **request)
        self.assertEqual(result["status"], "pending")
        self.assertEqual(self.store.status()["sequence"], 1)
        self.assertFalse(self.member.exists())
        self.replace_member(self.lose_member())
        self.assertTrue(self.store.status()["pending"])
        self.assertRaises(DENIED, self.rooms.save, self.access, **request)
        rooms = RoomStore(reopen(self.control), current=approved)
        access = grant(rooms)
        self.assertEqual(rooms.read(access)["layout"], self.original)
        self.assertRaises(DENIED, rooms.save, access,
                          **(request | {"layout": studio_layout(self.base, shift_um=-200_000)}))
        self.assertEqual(self.store.status()["sequence"], 1)
        result = rooms.save(access, **request)
        self.assertEqual(result["status"], "rehearsal_verified")
        self.assertEqual(rooms.receipt(access, operation="edit"), result)
        self.assertEqual(rooms.read(access)["layout"], self.moved)
        self.assertEqual(self.store.status()["sequence"], 2)
        self.assertFalse(self.store.status()["pending"])

    def test_missing_or_substituted_dependencies_leave_the_writer_restricted(self):
        self.edit()
        files = self.checkpoint()
        name = next(n for n, data in files.items() if data == self.base)
        rec = self.lose_member()
        # Inject corruption after authenticated review to exercise the witness
        # receipt check independently of the encrypted history integrity checks.
        record = next(n for n in files if n.startswith("records/"))
        for missing in (name, record):
            incomplete = {k: v for k, v in files.items() if k != missing}
            with patch.object(self.job, "review", return_value=incomplete):
                self.assertRaises(storage.Refused, rec.preview, self.job)
        for bad in (b"", self.base[:-1], self.base[:-1] + bytes([self.base[-1] ^ 1])):
            with patch.object(self.job, "review", return_value=files | {name: bad}):
                self.assertRaises(storage.Refused, rec.preview, self.job)
        wrong = CheckpointJob(self.history, self.kits, SCOPE.account, os.urandom(32), rehearsal=True)
        self.assertRaises(HistoryError, rec.preview, wrong)
        self.assertTrue(rec.status()["writes_paused"])
        self.assertFalse(any(self.spare.iterdir()))
        self.replace_member(rec)

    def test_tombstone_survives_replacement_and_old_backup_cannot_resurrect_room(self):
        r1 = self.edit()
        self.checkpoint()
        # Retain an authentic older kit AND its matching catalog. Rejection must
        # result from current authority, not a broken kit or malformed archive.
        old = CheckpointJob(shutil.copytree(self.history, self.root / "old-history"),
                            shutil.copytree(self.kits, self.root / "old-kits"),
                            SCOPE.account, self.unlock, rehearsal=True)
        self.assertTrue(any(d == self.base for d in old.review(now=int(time.time())).values()))
        record = self.rooms.record(self.access)
        deleted = self.rooms.delete(self.access, operation="delete", parent=r1["head"])
        self.assertTrue(deleted["deleted"])
        files = self.checkpoint(initialize=False)
        self.assertEqual(set(files), {"inventory.json"})
        self.assertIn(record, json.loads(files["inventory.json"])["withdrawn"])
        rec = self.lose_member()
        self.assertRaises(storage.Refused, rec.preview, old)
        self.replace_member(rec)
        rooms = RoomStore(reopen(self.control), current=approved)
        access = grant(rooms)
        self.assertRaises(DENIED, rooms.read, access)
        self.assertRaises(DENIED, rooms.receipt, access, operation="edit")
        self.assertEqual(rooms.receipt(access, operation="delete"), deleted)
        self.assertRaises(DENIED, rooms.save, access, operation="offline",
                          parent=r1["head"], layout=self.original)
        self.assertEqual(self.store.status()["sequence"], 3)
        self.assertEqual(set(self.store.snapshot(now=int(time.time()))[0]), {"inventory.json"})


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--cold-read":
        print(json.dumps(read_in_new_process(Path(sys.argv[2]))))
    else:
        unittest.main()
