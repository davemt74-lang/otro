"""Phase 4 compatibility with R7 protected confirmation and interrupted owner saves.

All directories are disposable. Only drive inventory and volume identities are
simulated. The production commit, flush, sealed SQLite and reconciliation paths run.
No physical redundancy or device certification is implied.
"""
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from private_store_r7 import KEY, NOW, turn
from protected_commits_r7 import bindings, store_at
from room_editor_recovery_r7 import journal, step
from room_layout_r7 import asset_file, studio_layout
from room_recovery_r7 import ACTIONS, SCOPE
from app.services import private_store as storage, protected_disks_r7 as disks
from app.services.room_editor_r7 import RoomEditor
from app.services.room_ingress_r7 import RoomIngress
from app.services.room_store_r7 import RoomStore


MARKER = "synthetic-private-room-4451"
REFUSED = (storage.Unavailable, storage.Refused)
OWNER = replace(SCOPE, account="local_owner", person="local_owner", subject="local_owner")


def interrupt(event, member=-1):
    def stop(name, index):
        if (name, index) == (event, member):
            raise OSError("simulated interrupted write")
    return patch.object(storage, "_boundary", stop)


class ProtectedStudio(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.object(disks, "bind", side_effect=bindings))
        stack.enter_context(patch.object(disks, "_volume", side_effect=lambda p: p.name))
        _, paths = store_at(self.root)
        self.control, self.pair = paths[0], paths[1:3]
        self.base = asset_file().read_bytes()
        self.original = dict(operation="create", base=self.base, layout=studio_layout(self.base), parent=None)
        self.restart()

    def restart(self):
        self.store = storage.PrivateStore(self.control, OWNER.account, KEY)
        self.rooms = RoomStore(self.store, current=lambda scope, site, action:
                               scope == OWNER and site == "office" and action in ACTIONS)
        self.access = self.rooms.open(OWNER, site="office", actions=ACTIONS, owner_confirmed=True)
        self.editor = RoomEditor(self.rooms, self.access, base=self.base)

    def assert_due(self, op):
        status = self.store.status()
        self.assertTrue(status["pending"] and status["read_only"])
        self.assertFalse(status["write_available"])
        self.assertNotIn(MARKER, repr(status))
        self.assertRaises(storage.PendingSave, self.store.snapshot, now=NOW)
        self.assertRaises(REFUSED, self.rooms.read, self.access)
        self.assertRaises(REFUSED, self.rooms.receipt, self.access, operation=op)
        self.assertRaises(REFUSED, self.rooms.coverage, self.access, now=NOW)
        self.assertRaises(REFUSED, self.rooms.review_state, self.access)
        self.assertRaises(REFUSED, self.rooms.pending_edit, self.access)
        self.assertRaises(REFUSED, self.store.read, self.rooms.record(self.access), "me", now=NOW)
        for request in (dict(verb="read"), dict(verb="receipt", operation=op),
                        dict(verb="export", head=status["head"])):
            self.assertEqual(self.editor.request(request), {"status": "locked"})
        self.assertRaises(REFUSED, self.rooms.abandon_edit, self.access, status["head"])
        self.assertTrue(self.store.status()["pending"])
        return status

    def test_create_after_witness_is_not_a_discardable_intent(self):
        with interrupt("after_witness"):
            result = self.rooms.save(self.access, **self.original)
        self.assertEqual(result, dict(status="pending", operation="create", retain_source=True))
        prior = self.assert_due("create")
        self.restart()
        self.assertEqual(self.assert_due("create"), prior)
        self.assertFalse(self.store.reconcile()["pending"])
        committed = self.rooms.receipt(self.access, operation="create")
        self.assertEqual(committed["status"], "saved_protected")
        self.assertEqual(committed["head"], prior["head"])
        self.assertEqual(self.rooms.save(self.access, **self.original), committed)
        self.assertEqual(self.store.status()["sequence"], 1)

    def test_lost_confirmation_and_reconcile_preserves_single_private_edit(self):
        original = self.rooms.save(self.access, **self.original)
        self.assertEqual(original["status"], "saved_protected")
        head = original["head"]
        req = dict(operation="edit", parent=head, journal=journal(head, step("desk", "note", MARKER)))
        with interrupt("after_flush", 0):
            result = self.rooms.edit(self.access, **req)
        self.assertEqual(result, dict(status="pending", operation="edit", retain_source=True))
        prior = self.assert_due("edit")
        self.assertRaises(REFUSED, self.rooms.receipt, self.access, operation="create")
        self.assertEqual(self.store.save(**turn(actor=OWNER.account, required_level="protected"))["status"],
                         "pending")
        self.restart()
        with interrupt("before_confirmation"):
            self.assertRaises(OSError, self.store.reconcile)
        self.assertEqual(self.assert_due("edit"), prior)
        self.assertFalse(self.store.reconcile()["pending"])
        self.assertRaises(storage.Refused, self.store.reconcile)
        self.restart()
        self.assertEqual(self.store.status()["sequence"], 2)
        receipt = self.rooms.receipt(self.access, operation="edit")
        self.assertEqual(receipt, self.rooms.edit(self.access, **req))
        altered = req | dict(journal=journal(head, step("desk", "note", "different")))
        self.assertRaises(storage.Refused, self.rooms.edit, self.access, **altered)
        self.assertEqual(receipt["head"], prior["head"])
        self.assertEqual(receipt["status"], "saved_protected")
        room = self.rooms.read(self.access)
        self.assertEqual(room["document"]["notes"]["desk"], MARKER)
        self.assertEqual(len(room["history"]), 2)
        self.assertEqual(disks.verify_pair(*self.pair, KEY)["head"], receipt["head"])
        self.assertRaises(REFUSED, self.store.read, self.rooms.record(self.access), "me", now=NOW)
        self.assertEqual(self.store.status()["sequence"], 2)

    def test_generic_budget_and_level_cannot_downgrade_or_open_room(self):
        request = turn(actor=OWNER.account)
        for opts in [dict(required_level="local"),
                     dict(required_level="protected", deadline=time.monotonic() - 1)]:
            result = self.store.save(**request, **opts)
            self.assertTrue(result["retain_source"])
            self.assertEqual(result["status"], "pending")
        self.assertEqual(self.store.status()["sequence"], 0)
        self.assertFalse(self.store.status()["pending"])
        self.assertRaises(storage.Refused, self.store.save, **(request | {"kind": "room"}))
        receipt = self.store.save(**request, required_level="protected", deadline=time.monotonic()+20)
        self.assertEqual(receipt["status"], "saved_protected")
        self.assertEqual(self.store.save(**request, required_level="protected"), receipt)
        self.assertEqual(self.rooms.save(self.access, **self.original)["status"], "saved_protected")
        self.assertEqual(self.store.status()["sequence"], 2)
        self.assertEqual(self.store.read("msg1", "me", now=NOW)[1], receipt)

    def test_canceling_a_staged_source_cannot_retire_a_committed_view(self):
        spool = self.root / "spool"
        spool.mkdir()
        ingress = RoomIngress(self.rooms, spool)
        raw = storage._json(self.original["layout"])
        scope = ingress.begin(self.access, operation="create", parent=None, size=len(raw),
                              sha256=storage._digest(raw), expires_at=int(time.time())+60)
        ingress.put(self.access, scope, "studio", self.base)
        ingress.put(self.access, scope, "layout", raw)
        with interrupt("before_confirmation"):
            result = ingress.finish(self.access, scope, operation="create", parent=None)
        self.assertEqual(result["status"], "pending")
        prior = self.assert_due("create")
        ingress.cancel(self.access, scope)
        self.restart()
        self.assertEqual(self.assert_due("create"), prior)
        self.assertFalse(self.store.reconcile()["pending"])
        self.assertEqual(self.rooms.receipt(self.access, operation="create")["head"], prior["head"])
        self.assertEqual(self.store.status()["sequence"], 1)

    def test_reconciliation_never_renews_revoked_room_authority(self):
        with interrupt("after_flush", 1):
            result = self.rooms.save(self.access, **self.original)
        self.assertEqual(result["status"], "pending")
        self.assert_due("create")
        self.store.fence(generation=1, revoke=OWNER.profile)
        self.assertFalse(self.store.reconcile()["pending"])
        self.assertRaises(storage.Refused, self.rooms.read, self.access)
        self.assertRaises(storage.Refused, self.rooms.receipt, self.access, operation="create")
        self.assertEqual(self.editor.request(dict(verb="read")), {"status": "locked"})
        self.assertRaises(storage.Refused, self.restart)

    def test_old_discard_token_invalid_once_witness_commits(self):
        with interrupt("intent"):
            self.assertEqual(self.rooms.save(self.access, **self.original)["status"], "pending")
        token = self.rooms.pending_edit(self.access)
        self.assertIsInstance(token, str)
        self.assertRaises(storage.Refused, self.store.reconcile)
        with interrupt("after_witness"):
            self.assertEqual(self.rooms.save(self.access, **self.original)["status"], "pending")
        prior = self.assert_due("create")
        self.assertRaises(storage.Refused, self.rooms.abandon_edit, self.access, token)
        self.assertFalse(self.store.reconcile()["pending"])
        self.assertRaises(storage.Refused, self.rooms.abandon_edit, self.access, token)
        self.assertEqual(self.rooms.receipt(self.access, operation="create")["head"], prior["head"])
        self.assertEqual(self.store.status()["sequence"], 1)

    def test_wrong_inventory_and_missing_member_cannot_confirm(self):
        with interrupt("after_flush", 1):
            self.assertEqual(self.rooms.save(self.access, **self.original)["status"], "pending")
        prior = self.assert_due("create")
        with patch.object(disks, "bind", return_value=bindings(self.control, self.pair[::-1])):
            self.assertRaises(storage.Unavailable, self.store.reconcile)
        for path in self.pair:
            missing = self.root / "withheld"
            path.rename(missing)
            try:
                self.assertRaises((*REFUSED, OSError), self.store.reconcile)
                self.assertEqual(self.assert_due("create")["head"], prior["head"])
            finally:
                missing.rename(path)
        self.restart()
        self.assertEqual(self.store.reconcile()["head"], prior["head"])
        self.assertEqual(self.rooms.receipt(self.access, operation="create")["status"], "saved_protected")

    def test_generic_deadline_expiring_during_confirmation_preserves_room(self):
        room = self.rooms.save(self.access, **self.original)
        request = turn(actor=OWNER.account, required_level="protected")
        clock = [100.]

        def expire(event, member):
            if event == "before_confirmation":
                clock[0] = 101.

        with patch.object(storage, "_boundary", expire), patch.object(
                storage.time, "monotonic", side_effect=lambda: clock[0]):
            self.assertEqual(self.store.save(**request, deadline=101.)["status"], "pending")
        self.assertTrue(self.store.status()["pending"])
        self.assertRaises(storage.PendingSave, self.store.read, "msg1", "me", now=NOW)
        self.assertEqual(self.rooms.receipt(self.access, operation="create"), room)
        self.assertFalse(self.store.reconcile()["pending"])
        self.assertEqual(self.store.save(**request)["sequence"], 2)
        self.assertEqual(self.rooms.read(self.access)["head"], room["head"])
        self.assertEqual(self.store.status()["sequence"], 2)


if __name__ == "__main__":
    unittest.main()
