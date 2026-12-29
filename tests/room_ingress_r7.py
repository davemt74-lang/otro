"""Local owner imports through the encrypted spool and the R7 save boundary."""
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from room_layout_r7 import asset_file
from private_store_r7 import turn
from app.services import private_store as storage
from app.services.private_access_r7 import Scope
from app.services.room_ingress_r7 import RoomIngress
from app.services.room_layout_r7 import studio_layout
from app.services.room_store_r7 import RoomStore


SCOPE = Scope("owner", "me", "owner", "pc", "owner", "studio1", "owner")
ACTIONS = frozenset({"room.read", "room.save", "room.delete"})


def interrupt(point):
    def stop(name, index):
        if name == point:
            raise OSError("interrupted save")
    return patch.object(storage, "_boundary", side_effect=stop)


class RoomIngressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = asset_file().read_bytes()
        cls.original = studio_layout(cls.base)
        cls.moved = studio_layout(cls.base, shift_um=200_000)
        cls.r0, cls.r1 = map(storage._json, (cls.original, cls.moved))

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.control, member, self.spool = [root / s for s in ("control", "member", "spool")]
        for folder in self.control, member, self.spool:
            folder.mkdir()
        self.key = os.urandom(32)
        storage.PrivateStore(self.control, "owner", self.key).initialize([member])
        self.now, self.mono, self.allowed = 1_900_000_000, 100, True
        self.restart()
        self.access = self.grant()

    def restart(self):
        self.store = storage.PrivateStore(self.control, "owner", self.key)
        self.rooms = RoomStore(self.store, current=lambda *args: self.allowed, clock=lambda: self.mono)
        self.ingress = RoomIngress(self.rooms, self.spool, clock=lambda: self.now)

    def grant(self, scope=SCOPE, actions=ACTIONS):
        return self.rooms.open(scope, site="office", actions=actions, owner_confirmed=True)

    def parts(self):
        return list(self.spool.rglob("*.vp3t"))

    def request(self, op, parent, raw):
        return dict(operation=op, parent=parent, size=len(raw),
                    sha256=storage._digest(raw), expires_at=self.now + 20)

    def stage(self, op, parent=None, raw=None):
        if raw is None:
            raw = self.r1 if parent else self.r0
        scope = self.ingress.begin(self.access, **self.request(op, parent, raw))
        self.ingress.put(self.access, scope, "layout", raw)
        if parent is None:
            self.ingress.put(self.access, scope, "studio", self.base)
        return scope

    def finish(self, scope, op, parent=None):
        return self.ingress.finish(self.access, scope, operation=op, parent=parent)

    def seed(self):
        return self.finish(self.stage("create"), "create")["head"]

    def test_out_of_order_create_resume_exact_edit_and_receipts(self):
        begin = self.request("create", None, self.r0)
        scope = self.ingress.begin(self.access, **begin)
        self.ingress.put(self.access, scope, "studio", self.base)
        self.assertRaises(storage.Unavailable, self.finish, scope, "create")
        self.assertFalse(self.store.status()["pending"])
        self.restart()
        self.assertRaises(storage.Refused, self.ingress.put, self.access, scope, "layout", self.r0)
        self.access = self.grant()
        self.assertEqual(self.ingress.begin(self.access, **begin), scope)
        for bad in ({"expires_at": self.now + 30}, {"sha256": "0"*64}):
            self.assertRaises(storage.Refused, self.ingress.begin, self.access, **(begin | bad))
        self.assertRaises(storage.Refused, self.ingress.put, self.access, scope, "studio", self.base[::-1])
        for _ in range(2):
            self.ingress.put(self.access, scope, "layout", self.r0)
        self.assertRaises(storage.Refused, self.finish, scope, "substitute")
        self.assertRaises(storage.Refused, self.finish, scope, "create", "0"*64)
        created = self.finish(scope, "create")
        self.assertEqual((created["index"], created["revision"], created["status"]), (0, 1, "saved_locally"))
        self.assertEqual(self.parts(), [])
        self.assertRaises(storage.Refused, self.finish, scope, "create")
        parent = created["head"]
        scope = self.stage("edit", parent)
        self.assertRaises(storage.Refused, self.ingress.put, self.access, scope, "studio", self.base)
        edited = self.finish(scope, "edit", parent)
        self.assertEqual((edited["index"], edited["revision"]), (1, 2))
        self.restart()
        access = self.grant()
        for result in created, edited:
            self.assertEqual(self.rooms.receipt(access, operation=result["operation"]), result)
        room = self.rooms.read(access)
        self.assertEqual(room["base"], self.base)
        self.assertEqual([row["layout"] for row in room["history"]], [self.original, self.moved])
        self.assertEqual(room["history"][-1]["parent"], parent)
        self.assertEqual(self.parts(), [])

    def test_bad_request_bodies_and_missing_or_wrong_grants(self):
        request = self.request("create", None, self.r0)
        for bad in ({"size": True}, {"size": 0}, {"size": 32769}, {"operation": None},
                    {"parent": []}, {"sha256": b"x"}, {"sha256": "\ud800"}, {"sha256": "F"*64},
                    {"expires_at": True}, {"expires_at": self.now}):
            self.assertRaises(storage.Refused, self.ingress.begin, self.access, **(request | bad))
        scope = self.stage("create")
        tablet = self.grant(replace(SCOPE, device="tablet"))
        read = self.grant(replace(SCOPE, device="viewer"), frozenset({"room.read"}))
        for bad in (None, object(), read, tablet):
            self.assertRaises(storage.Refused, self.ingress.put, bad, scope, "layout", self.r0)
            self.assertRaises(storage.Refused, self.ingress.cancel, bad, scope)
            self.assertRaises(storage.Refused, self.ingress.finish, bad, scope, operation="create", parent=None)
        self.assertRaises(storage.Refused, self.ingress.begin, None, **request)
        for bad in (None, {}, replace(scope, site="elsewhere"), replace(scope, intent="f"*64)):
            self.assertRaises(storage.Refused, self.finish, bad, "create")
        self.assertEqual(self.store.status()["sequence"], 0)
        self.ingress.cancel(self.access, scope)
        self.assertRaises(storage.Refused, self.ingress.begin, self.access, **request)
        self.assertEqual(self.parts(), [])

    def test_reject_invalid_and_noncanonical_layouts_without_publishing(self):
        self.assertRaises(storage.Refused, self.finish, self.stage("moved", raw=self.r1), "moved")
        head = self.seed()
        invalid = [b"null", b"[]", b"NaN", b"\xff", b'{"key":"\\ud800"}', b'{"edit":null}',
                   b"["*1200 + b"]"*1200, b'{"baseSha256":null,' + self.r1[1:], self.r1 + b"\n",
                   storage._json(self.moved | {"edit": {"shiftUm": True, "yawDeg": 0}}),
                   storage._json(self.moved | {"extra": 1})]
        for index, raw in enumerate(invalid):
            with self.subTest(index=index):
                op = f"bad{index}"
                scope = self.stage(op, head, raw)
                self.assertRaises(storage.Refused, self.finish, scope, op, head)
                self.assertEqual(self.parts(), [])
        self.assertEqual(self.store.status()["sequence"], 1)
        self.assertEqual(self.rooms.read(self.access)["head"], head)

    def test_unexpected_inventory_and_corrupt_ciphertext(self):
        head = self.seed()
        # Even a lower-level local caller cannot promote a frame as a room.
        for name, files in (("missing", {"frame": b"x"}), ("extra", {"layout": self.r1, "frame": b"x"})):
            scope = self.ingress._bind(self.access, name, head, 1, storage._digest(self.r1),
                                       len(self.r1), self.now + 20)
            parts = {k: (len(v), storage._digest(v)) for k, v in files.items()}
            self.ingress._stage.begin(scope, parts, expires_at=self.now + 20)
            for key, data in files.items():
                self.ingress.put(self.access, scope, key, data)
            self.assertRaises(storage.Refused, self.finish, scope, name, head)
            self.ingress.cancel(self.access, scope)
        scope = self.stage("edit", head)
        part, = self.parts()
        sealed = part.read_bytes()
        part.write_bytes(sealed[:-1] + bytes([sealed[-1] ^ 1]))
        self.assertRaises(storage.Unavailable, self.finish, scope, "edit", head)
        self.assertRaises(storage.Unavailable, self.ingress.put, self.access, scope, "layout", self.r1)
        self.ingress.cancel(self.access, scope)
        self.assertEqual(self.parts(), [])
        self.assertEqual(self.rooms.read(self.access)["head"], head)

    def test_expired_grant_changed_writer_and_removed_profile(self):
        head = self.seed()
        for reason in ("timeout", "local", "writer", "profile"):
            scope = self.stage(reason, head)
            if reason == "timeout":
                self.mono += 300
            elif reason == "local":
                self.allowed = False
            else:
                self.store.fence(generation=scope.generation, revoke="me" if reason == "profile" else None)
            self.assertRaises(storage.Refused, self.finish, scope, reason, head)
            self.ingress.sweep()
            self.assertEqual(self.parts(), [])
            self.allowed = True
            if reason != "profile":
                self.access = self.grant()
                self.assertRaises(storage.Refused, self.finish, scope, reason, head)
        self.assertRaises(storage.Refused, self.grant)
        self.assertEqual(self.store.status()["sequence"], 1)

    def test_cancel_superseded_and_sweep_deleted_room(self):
        head = self.seed()
        scope = self.stage("stale", head)
        other = self.rooms.save(self.access, operation="other", parent=head, layout=self.moved)
        self.assertRaises(storage.Refused, self.finish, scope, "stale", head)
        self.ingress.cancel(self.access, scope)
        scope = self.stage("removed", other["head"])
        self.rooms.delete(self.access, operation="remove", parent=other["head"])
        self.assertRaises(storage.Refused, self.finish, scope, "removed", other["head"])
        self.ingress.sweep()
        self.assertEqual(self.parts(), [])
        self.assertEqual(self.store.status()["sequence"], 3)

    def test_expiry_or_cancel_of_pending_save_releases_chat_and_snapshot(self):
        head = self.seed()
        for point in ("intent", "before_witness"):
            for action in ("expire", "cancel"):
                with self.subTest(point=point, action=action):
                    op = f"{point}_{action}"
                    before = self.store.snapshot(now=self.now)
                    scope = self.stage(op, head)
                    with interrupt(point):
                        result = self.finish(scope, op, head)
                    self.assertEqual(result, dict(status="pending", operation=op, retain_source=True))
                    self.assertTrue(self.store.status()["pending"])
                    self.assertRaises(storage.PendingSave, self.store.snapshot, now=self.now)
                    self.restart()
                    self.access = self.grant()
                    direct = dict(operation=op, parent=head, layout=self.moved)
                    self.assertRaises(storage.Refused, self.rooms.save, self.access, **direct)
                    if action == "expire":
                        self.now += 20
                        self.assertRaises(storage.Refused, self.finish, scope, op, head)
                        self.ingress.sweep()
                    else:
                        self.ingress.cancel(self.access, scope)
                    self.assertTrue(self.store.status()["write_available"])
                    self.assertEqual(self.store.snapshot(now=self.now), before)
                    self.assertEqual(self.parts(), [])
                    self.assertRaises(storage.Refused, self.rooms.save, self.access, **direct)
                    chat = self.store.save(**turn(operation="chat_" + op, record="msg_" + op))
                    self.assertEqual(chat["status"], "saved_locally")
                    self.assertEqual(self.rooms.read(self.access)["head"], head)

    def test_pending_retry_before_expiry_and_receipt_after_lost_ack(self):
        head = self.seed()
        scope = self.stage("edit", head)
        with interrupt("before_witness"):
            self.assertEqual(self.finish(scope, "edit", head)["status"], "pending")
        self.restart()
        self.access = self.grant()
        saved = self.finish(scope, "edit", head)
        self.assertEqual(saved["revision"], 2)
        scope = self.stage("again", saved["head"], self.r0)
        with interrupt("after_witness"):
            self.assertEqual(self.finish(scope, "again", saved["head"])["status"], "pending")
        self.now += 20
        self.ingress.sweep()
        self.assertEqual(self.parts(), [])
        self.assertEqual(self.rooms.receipt(self.access, operation="again")["revision"], 3)
        self.assertEqual(self.rooms.read(self.access)["layout"], self.original)

    def test_expiry_at_publication_abandons_unconfirmed_write(self):
        head = self.seed()
        scope = self.stage("edit", head)

        def expire(point, index):
            if point == "before_witness":
                self.now += 20

        with patch.object(storage, "_boundary", side_effect=expire):
            self.assertEqual(self.finish(scope, "edit", head)["status"], "pending")
        self.assertTrue(self.store.status()["write_available"])
        self.ingress.sweep()
        self.assertEqual(self.parts(), [])
        self.assertEqual(self.rooms.read(self.access)["head"], head)
        self.assertEqual(self.store.save(**turn())["status"], "saved_locally")

    def test_sweep_after_publication_cannot_turn_success_into_refusal(self):
        cancel = self.ingress._stage.cancel

        def sweep_first(scope, **kwargs):
            self.ingress.sweep()
            self.assertEqual(self.parts(), [])
            cancel(scope, **kwargs)

        with patch.object(self.ingress._stage, "cancel", side_effect=sweep_first):
            head = self.seed()
        self.assertEqual(self.rooms.receipt(self.access, operation="create")["head"], head)

    def test_cancel_cannot_abandon_a_direct_pending_save_with_same_operation(self):
        head = self.seed()
        scope = self.stage("edit", head)
        direct = dict(operation="edit", parent=head, layout=self.moved)
        with interrupt("intent"):
            self.assertEqual(self.rooms.save(self.access, **direct)["status"], "pending")
        self.ingress.cancel(self.access, scope)
        self.assertEqual(self.parts(), [])
        self.assertTrue(self.store.status()["pending"])
        self.assertEqual(self.rooms.save(self.access, **direct)["revision"], 2)

    def test_failed_retirement_preserves_ledger_for_later_sweep(self):
        head = self.seed()
        scope = self.stage("edit", head)
        self.stage("unrelated", head)
        self.assertEqual(len(self.parts()), 2)
        with interrupt("intent"):
            self.assertEqual(self.finish(scope, "edit", head)["status"], "pending")
        self.now += 20
        with patch.object(self.store, "_healthy", side_effect=storage.Unavailable("offline")):
            self.assertRaises(storage.Unavailable, self.ingress.sweep)
        self.assertEqual(len(self.parts()), 1)
        self.assertTrue(self.store.status()["pending"])
        self.restart()
        self.ingress.sweep()
        self.assertEqual(self.parts(), [])
        self.assertTrue(self.store.status()["write_available"])
        self.assertEqual(self.rooms.read(self.grant())["head"], head)


if __name__ == "__main__":
    unittest.main()
