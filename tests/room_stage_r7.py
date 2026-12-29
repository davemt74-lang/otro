"""R5 P2 temporary inputs, real R7 writes and a separate backup. Disposable only."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import errno
import hashlib
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import private_store as storage
from app.services import room_stage_r7 as stage
from app.services.private_history import PrivateHistory
from app.services.private_media_policy import private_media_bytes, private_media_path, public_file
from app.services.private_store import PrivateStore, Refused, Unavailable
from app.services.room_stage_r7 import RoomStage, StageScope


def digest(payload):
    return hashlib.sha256(payload).hexdigest()


def describe(files):
    return {name: (len(content), digest(content)) for name, content in files.items()}


class StageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.control, self.member, self.spool, self.backup = [
            self.base / name for name in ("control", "member", "spool", "backup")]
        for directory in self.base / "outside", self.control, self.member, self.spool, self.backup:
            directory.mkdir()
        self.key = os.urandom(32)
        self.store = PrivateStore(self.control, "owner", self.key)
        self.store.initialize([self.member])
        with storage._open(self.control) as db:
            vault = self.store._state(db)["vault"]
        self.scope = StageScope("owner", "profile", "site", "device", "room", "offered",
                                1, 1, 0, digest(b"manifest"), vault)
        self.now = 1_900_000_000
        self.expires = self.now + 1800
        self.allowed = True
        self.stage = self.open()
        self.files = {"left": b"synthetic private label 5151", "right": b"second monitor"}

    def open(self):
        return RoomStage(PrivateStore(self.control, "owner", self.key), self.spool,
                         authorize=lambda scope: self.allowed, clock=lambda: self.now,
                         excluded=(self.backup,))

    def prepare(self, scope=None, files=None):
        scope = scope or self.scope
        files = files or self.files
        expected = self.stage.begin(scope, describe(files), expires_at=self.expires)
        for name, data in reversed(list(files.items())):
            self.stage.put(scope, name, data)
        return expected

    def parts(self):
        return list(self.stage.root.glob("*.vp3t"))

    def save(self, name, kind, payload):
        value = self.store.save(operation="write_" + name, record=name, kind=kind, profile="profile",
                                actor="owner", generation=1, permission=1, prior=0, data=payload)
        self.assertEqual(value["status"], "saved_locally")
        return value

    def test_pause_at_79_of_80_and_real_backup_while_blocked(self):
        # One repeated 2 MiB value in RAM, 80 different authenticated parts on disk.
        raw = b"private synthetic frame" + os.urandom(2 * 1024**2 - 23)
        self.assertEqual(len(raw), 2 * 1024**2)
        spec = (len(raw), digest(raw))
        manifest = {f"frame{i}": spec for i in range(1, 81)}
        scope = self.scope
        expected = self.stage.begin(scope, manifest, expires_at=self.expires)
        for i in range(1, 79):
            self.stage.put(scope, f"frame{i}", raw)
        self.assertFalse(self.store.status()["pending"])
        self.assertRaises(Unavailable, self.stage.verify, scope)
        free = SimpleNamespace(free=1)
        with patch.object(stage.shutil, "disk_usage", return_value=free):
            self.assertRaises(Unavailable, self.stage.put, scope, "frame79", raw)
        self.assertEqual(len(self.parts()), 78)
        # Reopen after interruption and hold a real write *inside* part 79.
        from threading import Event
        entered, release = Event(), Event()
        install = stage._install

        def paused(path, sealed):
            entered.set()
            self.assertTrue(release.wait(timeout=20))
            install(path, sealed)

        resumed = self.open()
        with ThreadPoolExecutor(max_workers=1) as executor, patch.object(stage, "_install", paused):
            future = executor.submit(resumed.put, scope, "frame79", raw)
            try:
                self.assertTrue(entered.wait(timeout=5))
                turn = self.save("chat", "turn", {"thread":"chat", "turn":"one", "content":"ok"})
                pose = self.save("avatar", "pose", {"rig":"body", "pose":"neutral"})
                files, head, expiry = self.store.snapshot(now=self.now)
                self.assertFalse(any("room" in name or raw[:40] in value for name, value in files.items()))
                history = PrivateHistory(self.backup, "owner", {1: os.urandom(32)}, rehearsal=True)
                point = history.capture(files, head, key_version=1, covered_at=self.now,
                                        now=self.now, source=self.member, expires_at=expiry)
                self.assertEqual(history.recover(point, latest=point, now=self.now), files)
            finally:
                release.set()
            future.result(timeout=10)
        resumed = self.open()
        self.assertEqual(len(self.parts()), 79)
        resumed.put(scope, "frame80", raw)
        self.assertEqual(resumed.verify(scope), expected)
        self.assertRaisesRegex(Refused, "exceeds_local", resumed.collect, scope)
        self.assertEqual(self.store.status()["sequence"], 2)
        resumed.cancel(scope)
        self.assertEqual(self.parts(), [])
        for receipt in turn, pose:
            self.assertEqual(self.store.read(receipt["record"], "profile", now=self.now)[1], receipt)
        self.assertEqual(self.store.snapshot(now=self.now), (files, head, expiry))

    def test_order_retry_scope_and_rejection(self):
        expected = self.prepare()
        scope = self.scope
        reopened = self.open()
        self.assertEqual(reopened.begin(scope, describe(self.files), expires_at=self.expires), expected)
        reopened.put(scope, "left", self.files["left"])
        self.assertEqual(reopened.verify(scope), expected)
        self.assertEqual(reopened.collect(scope), self.files)
        self.assertEqual(list(reopened.collect(scope)), list(self.files))
        self.assertRaises(Refused, reopened.put, scope, "left", b"x" * len(self.files["left"]))
        self.assertRaises(Refused, reopened.put, scope, "other", b"other")
        self.assertRaises(Refused, reopened.begin, scope, describe(self.files), expires_at=self.expires + 1)
        other = dict(reversed(list(self.files.items())))
        self.assertRaises(Refused, reopened.begin, scope, describe(other), expires_at=self.expires)
        for name in vars(scope):
            old = getattr(scope, name)
            val = digest(b"changed") if name == "intent" else old + 1 if type(old) is int else "other"
            wrong = replace(scope, **{name: val})
            self.assertRaises(Refused, reopened.put, wrong, "left", self.files["left"])
            self.assertRaises(Refused, reopened.collect, wrong)
            self.assertRaises(Refused, reopened.cancel, wrong)
        self.assertEqual(reopened.collect(scope), self.files)
        self.now += 16 * 60
        self.assertEqual(reopened.verify(scope), expected)
        self.save("room", "project", {"title":"newer"})
        self.assertRaises(Refused, reopened.collect, scope)
        reopened.cancel(scope)
        self.assertEqual(self.parts(), [])

    def test_ciphertext_renamed_media_and_replaced_part(self):
        self.prepare()
        a, b = self.parts()
        for path in self.stage.root.iterdir():
            self.assertTrue(private_media_path(path))
            self.assertFalse(public_file(path))
            self.assertNotIn(self.files["left"], path.read_bytes())
            self.assertNotIn(self.scope.operation.encode(), path.read_bytes())
        renamed = self.base / "renamed.jpg"
        renamed.write_bytes(a.read_bytes())
        self.assertTrue(private_media_bytes(renamed.read_bytes()[:4]))
        self.assertFalse(public_file(renamed))
        a.write_bytes(b.read_bytes())
        self.assertRaises(Unavailable, self.stage.collect, self.scope)
        self.stage.cancel(self.scope)
        self.assertEqual(self.parts(), [])
        self.assertTrue(renamed.exists())

    def test_limits_and_complete_inventory(self):
        small = {f"id{i}": str(i).encode() for i in range(65)}
        for count in (63, 64, 65):
            scope = replace(self.scope, operation=f"set{count}")
            files = dict(list(small.items())[:count])
            self.prepare(scope, files)
            if count <= 64:
                self.assertEqual(self.stage.collect(scope), files)
            else:
                self.assertRaises(Refused, self.stage.collect, scope)
            self.stage.cancel(scope)
        for delta in (-1, 0, 1):
            scope = replace(self.scope, operation=f"size{delta}")
            data = {"a": b"x" * (storage.MAX_ITEM - 1), "b": b"z" * (1 + delta)}
            if delta == -1:
                del data["b"]
            self.prepare(scope, data)
            if delta <= 0:
                self.assertEqual(self.stage.collect(scope), data)
            else:
                self.assertRaises(Refused, self.stage.collect, scope)
            self.stage.cancel(scope)

    def test_expiry_revocation_cancel_partial_io_and_sweep(self):
        self.prepare()
        with patch.object(self.stage, "_reclaim", side_effect=OSError("power lost")):
            self.assertRaises(OSError, self.stage.cancel, self.scope)
        self.assertRaises(Refused, self.open().collect, self.scope)
        self.open().sweep()
        self.assertEqual(self.parts(), [])
        self.assertRaises(Refused, self.prepare)
        timed = replace(self.scope, operation="second")
        self.prepare(timed)
        self.now = self.expires
        self.assertRaises(Refused, self.stage.collect, timed)
        self.open().sweep()
        self.assertEqual(self.parts(), [])
        revoked = replace(self.scope, operation="third")
        self.expires += 10
        self.prepare(revoked)
        self.allowed = False
        self.assertRaises(Refused, self.stage.collect, revoked)
        self.open().sweep()
        self.assertEqual(self.parts(), [])
        self.allowed = True
        self.assertRaises(Refused, self.stage.verify, revoked)

    def test_full_disk_preflight_and_midwrite(self):
        with patch.object(stage.shutil, "disk_usage", return_value=SimpleNamespace(free=1)):
            self.assertRaises(Unavailable, self.prepare)
        self.stage.begin(self.scope, describe(self.files), expires_at=self.expires)
        with patch.object(stage, "_install", side_effect=OSError(errno.ENOSPC, "full")):
            self.assertRaises(OSError, self.stage.put, self.scope, "left", self.files["left"])
        self.assertRaises(Unavailable, self.stage.collect, self.scope)
        self.assertFalse(self.store.status()["pending"])
        self.open().cancel(self.scope)
        self.assertEqual(self.parts(), [])

    def test_reserve_across_operations_and_release_on_cancel(self):
        parts = describe(self.files)
        payload = sum(map(len, self.files.values()))
        # Source, working copy, output, rollback and two budgets for one member.
        free = SimpleNamespace(free=stage._HEADROOM + 6 * payload)
        other = replace(self.scope, operation="overlap")
        with patch.object(stage.shutil, "disk_usage", return_value=free):
            self.stage.begin(self.scope, parts, expires_at=self.expires)
            self.assertRaises(Unavailable, self.stage.begin, other, parts, expires_at=self.expires)
            self.stage.cancel(self.scope)
            self.stage.begin(other, parts, expires_at=self.expires)
            self.assertFalse(self.store.status()["pending"])

    def test_grant_lost_during_read_never_releases_bytes(self):
        self.prepare()
        original = self.stage._part
        read = []

        def revoke_after_one(row, index):
            data = original(row, index)
            self.allowed = False
            read.append(index)
            return data

        with patch.object(self.stage, "_part", revoke_after_one):
            self.assertRaises(Refused, self.stage.collect, self.scope)
        self.assertEqual(read, [0])
        self.open().sweep()
        self.assertEqual(self.parts(), [])
        self.assertEqual(self.store.status()["sequence"], 0)

    def test_interrupted_install_never_becomes_a_part_or_turn(self):
        self.stage.begin(self.scope, describe(self.files), expires_at=self.expires)
        with patch("app.services.private_history.move", side_effect=OSError(errno.ENOSPC, "full")):
            self.assertRaises(OSError, self.stage.put, self.scope, "left", self.files["left"])
        orphan = next(self.stage.root.glob("*.staging"))
        self.assertTrue(private_media_bytes(orphan.read_bytes()[:4]))
        self.open().sweep()
        self.assertFalse(orphan.exists())
        self.assertRaises(Unavailable, self.stage.verify, self.scope)
        self.assertEqual(self.store.status()["sequence"], 0)
        self.assertFalse(self.store.status()["pending"])

    def test_vault_grant_fence_and_member_loss(self):
        self.assertRaises(Refused, self.prepare, replace(self.scope, vault="stale"))
        self.assertRaises(Refused, self.prepare, replace(self.scope, parent=1))
        self.assertRaises(Refused, self.prepare, replace(self.scope, owner="other"))
        self.prepare()
        self.member.rename(self.base / "gone")
        self.assertRaises((Unavailable, OSError), self.stage.collect, self.scope)
        (self.base / "gone").rename(self.member)
        self.store.fence(generation=1, pause=True)
        self.assertRaises(Refused, self.open().collect, self.scope)
        self.store.fence(generation=2)
        self.assertRaises(Refused, self.open().collect, self.scope)
        self.open().sweep()
        self.assertEqual(self.parts(), [])
        current = replace(self.scope, generation=3, operation="current")
        self.prepare(current)
        self.store.fence(generation=3, revoke="profile")
        self.assertRaises(Refused, self.open().verify, current)

    def test_no_overlap_redirected_storage_or_source_replacement(self):
        for root in (self.control, self.member, self.base, self.backup):
            self.assertRaises(Refused, RoomStage, self.store, root, authorize=lambda _: True,
                              excluded=(self.backup,))
        with self.assertRaises(Refused):
            self.prepare(files={"../outside": b"data"})
        self.assertRaises(Refused, self.prepare, None, {"id": b"x", "ID": b"y"})
        self.prepare()
        part = self.parts()[0]
        os.link(part, self.base / "link")
        self.assertRaises(Unavailable, self.stage.collect, self.scope)
        self.assertRaises(Unavailable, self.stage.cancel, self.scope)
        self.assertTrue((self.base / "link").exists())
        self.assertTrue(self.store.status()["write_available"])


if __name__ == "__main__":
    unittest.main()
