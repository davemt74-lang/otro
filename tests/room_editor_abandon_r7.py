"""Retire a lost local Studio 01 request without fencing the R7 writer."""
from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from private_store_r7 import fixture, turn
from room_editor_port_r7 import CREATE, LOOKUP, READ, RoomEditor, edit, interrupt, move
from room_layout_r7 import asset_file, studio_layout
from room_recovery_r7 import ACTIONS, SCOPE, approved, grant, reopen
from app.services import private_store as storage
from app.services.private_recovery_r7 import MemberRecovery
from app.services.room_ingress_r7 import RoomIngress
from app.services.room_store_r7 import RoomStore


def crash(control, verb):
    rooms = RoomStore(reopen(control), current=approved)
    editor = RoomEditor(rooms, grant(rooms), base=asset_file().read_bytes())

    def exit_before_commit(name, index):
        if name == "before_witness":
            os._exit(91)

    storage._boundary = exit_before_commit
    editor.request(CREATE if verb == "create" else edit(editor.request(READ)["head"], move()))
    raise AssertionError("did not reach the unpublished member receipt")


class EditorAbandon(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        _, nodes = fixture(self.root, "local")
        self.control, self.member = nodes[:2]
        self.base = asset_file().read_bytes()
        self.restart()

    def restart(self):
        self.store = reopen(self.control)
        self.rooms = RoomStore(self.store, current=approved)
        self.access = grant(self.rooms)
        self.ask = RoomEditor(self.rooms, self.access, base=self.base).request

    def cold_crash(self, verb):
        result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()),
                                 "--crash", str(self.control), verb], timeout=45)
        self.assertEqual(result.returncode, 91)
        self.restart()
        token = self.rooms.pending_edit(self.access)
        self.assertRegex(token, r"^[0-9a-f]{64}$")
        return token

    def refuses(self, token, rooms=None, access=None):
        self.assertRaises(storage.Refused, (rooms or self.rooms).abandon_edit,
                          access or self.access, token)

    def pending(self, request):
        with interrupt("intent"):
            self.assertEqual(self.ask(request), {"status": "pending"})
        token = self.rooms.pending_edit(self.access)
        self.assertIsInstance(token, str)
        return token

    def unrelated(self):
        self.assertTrue(self.store.status()["pending"])
        self.assertIsNone(self.rooms.pending_edit(self.access))
        self.refuses("0" * 64)
        self.assertTrue(self.store.status()["pending"])

    def test_crash_before_create_keeps_empty_room_until_new_operation(self):
        token = self.cold_crash("create")
        self.assertEqual(self.ask(READ)["status"], "empty")
        self.assertIs(self.rooms.abandon_edit(self.access, token), True)
        self.restart()
        self.assertIsNone(self.rooms.pending_edit(self.access))
        self.assertEqual(self.ask(READ)["status"], "empty")
        self.assertEqual(self.ask(CREATE), {"status": "refused"})
        self.assertEqual(self.ask(CREATE | dict(operation="new"))["index"], 0)
        self.refuses(token)

    def test_unpublished_edit_never_resurrects_after_restart_or_new_save(self):
        original = self.ask(CREATE)
        status = self.store.status()
        token = self.cold_crash("edit")
        self.assertEqual(self.ask(READ), original)
        self.assertEqual(self.ask(LOOKUP), {"status": "missing"})
        other = RoomStore(self.store, current=lambda *_: True)
        device = other.open(replace(SCOPE, device="tablet"), site="office",
                            actions=ACTIONS, owner_confirmed=True)
        self.assertIs(self.rooms.abandon_edit(self.access, token), True)
        self.assertEqual(self.store.status(), status)
        self.assertEqual(other.read(device)["head"], original["head"])
        self.restart()
        self.assertEqual(self.ask(READ), original)
        self.assertEqual(self.ask(edit(original["head"], move())), {"status": "refused"})
        updated = self.ask(edit(original["head"], move(x=100000), operation="fresh"))
        self.assertEqual(updated["index"], 1)
        self.restart()
        self.assertEqual(self.ask(READ), updated)
        self.assertEqual(self.ask(LOOKUP), {"status": "missing"})
        self.assertEqual(self.store.status()["sequence"], 2)
        self.refuses(token)

    def test_scope_device_and_both_permissions_must_match(self):
        token = self.pending(CREATE)
        other = RoomStore(self.store, current=lambda *_: True)
        for changes in (dict(device="tablet"), dict(profile="other"), dict(record="second"),
                        dict(person="other", subject="other"), dict(site="kitchen")):
            site = changes.pop("site", "office")
            session = other.open(replace(SCOPE, **changes), site=site,
                                 actions=ACTIONS, owner_confirmed=True)
            self.assertIsNone(other.pending_edit(session))
            self.refuses(token, other, session)
        for action in ("room.read", "room.save"):
            session = other.open(SCOPE, site="office", actions=frozenset({action}), owner_confirmed=True)
            self.assertRaises(storage.Refused, other.pending_edit, session)
            self.refuses(token, other, session)
        for bad in (None, False, {}, "x", token[::-1]):
            self.refuses(bad)
        self.assertEqual(self.rooms.pending_edit(self.access), token)
        self.assertEqual(self.ask(CREATE)["index"], 0)

    def test_old_confirmation_cannot_cancel_another_request_or_completed_write(self):
        token = self.pending(CREATE)
        saved = self.ask(CREATE)
        self.refuses(token)
        newer = self.pending(edit(saved["head"], move()))
        self.assertNotEqual(token, newer)
        self.refuses(token)
        self.assertEqual(self.rooms.pending_edit(self.access), newer)
        self.assertEqual(self.ask(edit(saved["head"], move()))["index"], 1)
        self.refuses(newer)

    def test_consent_withdrawn_during_verification_does_not_change_witness(self):
        token = self.pending(CREATE)
        verify = self.store._healthy

        def withdraw(state):
            verify(state)
            self.rooms.close(self.access)

        with patch.object(self.store, "_healthy", side_effect=withdraw):
            self.refuses(token)
        self.restart()
        self.assertEqual(self.rooms.pending_edit(self.access), token)
        self.assertEqual(self.ask(CREATE)["index"], 0)

    def test_storage_loss_and_recovery_cannot_be_bypassed(self):
        token = self.pending(CREATE)
        self.member.rename(self.root / "missing")
        self.assertRaises((OSError, storage.Unavailable), self.rooms.abandon_edit, self.access, token)
        self.assertTrue(self.store.status()["pending"])
        self.assertEqual(MemberRecovery(self.store).step()["phase"], "restricted")
        self.refuses(token)
        self.restart()
        self.refuses(token)
        self.assertTrue(self.store.status()["pending"])

    def test_pending_unrelated_store_and_room_writes_are_not_discardable(self):
        with interrupt("intent"):
            self.store.save(**turn())
        self.unrelated()
        self.store.save(**turn())
        head = self.ask(CREATE)["head"]
        direct = dict(operation="layout", parent=head, layout=studio_layout(self.base, shift_um=100000))
        with interrupt("intent"):
            self.rooms.save(self.access, **direct)
        self.unrelated()
        current = self.rooms.save(self.access, **direct)
        with interrupt("intent"):
            self.rooms.delete(self.access, operation="delete", parent=current["head"])
        self.unrelated()
        result = self.rooms.delete(self.access, operation="delete", parent=current["head"])
        self.assertTrue(result["deleted"])

    def test_legacy_untagged_create_is_retryable_but_never_discardable(self):
        submit = self.store._submit

        def phase_two_submit(**kwargs):
            kwargs["room_binding"].pop("editor")
            return submit(**kwargs)

        with patch.object(self.store, "_submit", side_effect=phase_two_submit), interrupt("intent"):
            self.assertEqual(self.ask(CREATE), {"status": "pending"})
        self.restart()
        self.unrelated()
        created = self.ask(CREATE)
        self.assertEqual(created["index"], 0)
        self.restart()
        self.assertEqual(self.ask(CREATE), created)
        self.assertEqual(self.store.status()["sequence"], 1)

    def test_staged_import_has_its_own_cancellation_path(self):
        spool = self.root / "spool"
        spool.mkdir()
        ingress = RoomIngress(self.rooms, spool, clock=lambda: 1000)
        raw = storage._json(studio_layout(self.base))
        scope = ingress.begin(self.access, operation="create", parent=None, size=len(raw),
                              sha256=storage._digest(raw), expires_at=1020)
        ingress.put(self.access, scope, "layout", raw)
        ingress.put(self.access, scope, "studio", self.base)
        with interrupt("intent"):
            ingress.finish(self.access, scope, operation="create", parent=None)
        self.unrelated()
        self.assertEqual(self.ask(CREATE), {"status": "refused"})
        self.unrelated()
        ingress.cancel(self.access, scope)
        self.assertFalse(self.store.status()["pending"])


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--crash":
        crash(Path(sys.argv[2]), sys.argv[3])
    else:
        unittest.main()
