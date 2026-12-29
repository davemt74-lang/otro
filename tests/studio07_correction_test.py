"""R7 dual-member commits using a disposable owner and simulated disk IDs."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from room_layout_r7 import asset_file, studio_layout
from room_editor_recovery_r7 import journal, step
from studio04_protected_test import interrupt
from studio05_lab import disposable_store, reopen, OWNER
from studio07_roles_test import approved
from app.services import private_store as storage
from app.services.private_access_r7 import Locked
from app.services.private_recovery_r7 import MemberRecovery
from app.services.studio07_correction import Corrections, Prior


class Identity(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.control = self.enterContext(disposable_store(self.root))
        self.rooms, self.access = reopen(self.control)
        self.addCleanup(self.rooms.reset)
        base = asset_file().read_bytes()
        self.notes = {"chair": "Original chair note", "monitorLeft": "Existing owner's note"}
        first = self.rooms.save(self.access, operation="create", base=base, layout=studio_layout(base),
                                notes=self.notes, parent=None)
        self.now = 1200
        self.scope = approved(room=self.rooms.record(self.access), revision=first["head"],
                              role="ob1", task="identity", fields=frozenset({"correction"}))
        self.prior = Prior(self.scope.room, self.scope.revision, "canary_screen_event_74")
        self.client = self.reviewer()

    def reviewer(self):
        return Corrections(self.rooms, self.access, current=lambda: self.scope,
                           prior=lambda: self.prior, clock=lambda: self.now)

    def regrant(self, head, task="identity"):
        self.now += 100
        self.scope = replace(self.scope, revision=head, task=task, issued_ms=self.now, until_ms=self.now+30000,
                             session="review"+str(self.now), grant="permission"+str(self.now))

    def restart(self):
        self.rooms.reset()
        self.rooms, self.access = reopen(self.control)
        self.addCleanup(self.rooms.reset)
        self.client = self.reviewer()
        self.regrant(self.rooms.read(self.access)["head"])

    def apply(self, target="monitorLeft"):
        self.regrant(self.scope.revision, "correct")
        response = self.client.approve(self.scope, target, approved=True)
        self.assertEqual(response["status"], "saved_protected")
        self.regrant(response["head"])
        self.assertEqual(self.client.read(self.scope), target)

    def withdraw(self):
        self.regrant(self.scope.revision, "retire")
        result = self.client.retire(self.scope, approved=True)
        self.assertEqual(result["status"], "saved_protected")
        self.regrant(result["head"])
        self.assertIsNone(self.client.read(self.scope))

    def test_visible_label_durable_with_fresh_grant_no_note_or_observation_copy(self):
        self.assertIsNone(self.client.read(self.scope))
        original = self.rooms.read(self.access)
        self.apply()
        self.restart()
        corrected = self.rooms.read(self.access)
        self.assertEqual(corrected["revision"], 2)
        self.assertEqual(corrected["layout"], original["layout"])
        self.assertEqual(corrected["notes"], self.notes)
        self.assertEqual(corrected["document"]["marks"]["monitorLeft.label"]["value"], "Left monitor")
        self.assertNotIn("monitorRight.label", corrected["document"]["marks"])
        self.assertNotIn(self.prior.event.encode(), storage._json(corrected["history"]))
        for _ in range(3):
            self.assertEqual(self.client.read(self.scope), "monitorLeft")
        self.assertEqual(self.rooms.store.status()["sequence"], 2)
        self.regrant(self.scope.revision, "correct")
        self.assertRaises(Locked, self.client.approve, self.scope, "monitorRight", approved=True)
        self.regrant(self.scope.revision, "retire")
        self.assertRaises(Locked, self.client.retire, self.scope, approved=False)
        self.assertEqual(self.rooms.store.status()["sequence"], 2)

    def test_exact_prior_event_identity_and_source(self):
        self.apply("monitorRight")
        original = self.prior
        for change in [dict(event="another"), dict(revision="stale"), dict(room="differentSite"),
                       dict(item="chair"), dict(field="location")]:
            self.prior = replace(original, **change)
            self.assertRaises(Locked, self.client.read, self.scope)
            if set(change) <= {"event", "revision"}:
                another = self.reviewer()
                self.assertIsNone(another.read(self.scope))
                self.regrant(self.scope.revision, "retire")
                self.assertRaises(Locked, another.retire, self.scope, approved=True)
                self.regrant(self.scope.revision)
        self.prior = original
        self.assertEqual(self.client.read(self.scope), "monitorRight")
        self.assertEqual(self.rooms.store.status()["sequence"], 2)

    def test_unrelated_advice_voice_and_wrong_grants_cannot_correct(self):
        self.regrant(self.scope.revision, "correct")
        for yes in [False, "yes", 1, None]:
            self.assertRaises(Locked, self.client.approve, self.scope, "monitorLeft", approved=yes)
        for wrong in ["desk", "camera", "monitorLeft.label", None]:
            self.assertRaises(Locked, self.client.approve, self.scope, wrong, approved=True)
        original = self.scope
        for change in [dict(role="eyes"), dict(chat_open=False), dict(speaker="visitor"),
                       dict(fields=frozenset({"count"})), dict(provisional=True),
                       dict(room="differentSite"), dict(device="other"), dict(profile="other")]:
            self.scope = replace(original, **change)
            self.assertRaises(Locked, self.client.approve, self.scope, "monitorLeft", approved=True)
        self.assertEqual(self.rooms.store.status()["sequence"], 1)

    def test_edited_owner_label_and_locked_monitor_preserved(self):
        changed = self.rooms.edit(self.access, operation="ordinaryEdit", parent=self.scope.revision,
                                  journal=journal(self.scope.revision,
                                                  step("monitorLeft", "label", "My label"),
                                                  step("monitorRight", "lock", True)))
        self.regrant(changed["head"], "correct")
        self.prior = replace(self.prior, revision=changed["head"])
        before = self.rooms.read(self.access)
        for target in ["monitorLeft", "monitorRight"]:
            self.assertRaises(Locked, self.reviewer().approve, self.scope, target, approved=True)
        self.assertEqual(self.rooms.read(self.access), before)

    def test_retirement_is_terminal_even_if_the_ordinary_editor_restores_display_text(self):
        self.apply()
        active = self.scope
        self.withdraw()
        self.assertRaises(Locked, self.client.read, active)
        self.restart()
        room = self.rooms.read(self.access)
        self.assertIsNone(self.client.read(self.scope))
        self.assertEqual(room["document"]["marks"]["monitorLeft.label"]["value"], "")
        undo = [dict(row, at=self.now, source="revert") for row in room["inverse"]]
        reverted = self.rooms.edit(self.access, operation="manualUndo", parent=self.scope.revision,
                                   journal=journal(self.scope.revision, *undo))
        self.regrant(reverted["head"])
        self.restart()
        restored = self.rooms.read(self.access)
        self.assertEqual(restored["document"]["marks"]["monitorLeft.label"]["value"], "Left monitor")
        self.assertIsNone(self.client.read(self.scope))
        self.regrant(self.scope.revision, "retire")
        self.assertRaises(Locked, self.client.retire, self.scope, approved=True)
        self.regrant(self.scope.revision, "correct")
        self.assertRaises(Locked, self.client.approve, self.scope, "monitorLeft", approved=True)
        self.assertEqual(restored["notes"], self.notes)

    def test_revoke_at_final_lease_leaves_original_revision(self):
        self.regrant(self.scope.revision, "correct")
        def revoke(name, index):
            if name == "before_witness":
                self.scope = replace(self.scope, generation=2)
        with patch.object(storage, "_boundary", side_effect=revoke):
            self.assertRaises(Locked, self.client.approve, self.scope, "monitorLeft", approved=True)
        self.assertEqual(self.scope.generation, 2)
        self.assertEqual(self.rooms.store.status()["sequence"], 1)
        self.assertEqual(self.rooms.read(self.access)["head"], self.prior.revision)
        self.regrant(self.scope.revision)
        self.assertIsNone(self.client.read(self.scope))

    def test_withdraw_permission_between_read_and_display(self):
        self.apply()
        actual = self.rooms.read
        def revoke(access):
            result = actual(access)
            self.scope = replace(self.scope, fields=frozenset())
            return result
        with patch.object(self.rooms, "read", side_effect=revoke):
            self.assertRaises(Locked, self.client.read, self.scope)
        self.assertEqual(self.rooms.store.status()["sequence"], 2)

    def test_lost_retirement_receipt_suppresses_old_result_through_reconciliation(self):
        self.apply()
        self.regrant(self.scope.revision, "retire")
        with interrupt("after_witness"):
            held = self.client.retire(self.scope, approved=True)
        self.assertEqual(held["status"], "pending")
        self.regrant(self.scope.revision)
        self.assertRaises(Locked, self.client.read, self.scope)
        self.assertFalse(self.rooms.store.reconcile()["pending"])
        self.assertRaises(Locked, self.client.read, self.scope)
        self.restart()
        self.assertIsNone(self.client.read(self.scope))
        self.assertEqual(self.rooms.store.status()["sequence"], 3)

    def test_room_read_grant_without_save_cannot_commit(self):
        self.regrant(self.scope.revision, "correct")
        self.access = self.rooms.open(OWNER, site="office", actions=frozenset({"room.read"}),
                                      owner_confirmed=True)
        self.assertRaises(Locked, self.reviewer().approve, self.scope, "monitorLeft", approved=True)
        self.assertEqual(self.rooms.store.status()["sequence"], 1)

    def test_read_correct_retire_grants_are_not_interchangeable(self):
        self.assertRaises(Locked, self.client.approve, self.scope, "monitorLeft", approved=True)
        self.regrant(self.scope.revision, "retire")
        self.assertRaises(Locked, self.client.approve, self.scope, "monitorLeft", approved=True)
        self.apply()
        self.assertRaises(Locked, self.client.retire, self.scope, approved=True)
        self.regrant(self.scope.revision, "correct")
        self.assertRaises(Locked, self.client.retire, self.scope, approved=True)
        self.assertRaises(Locked, self.client.read, self.scope)
        self.regrant(self.scope.revision, "retire")
        self.assertRaises(Locked, self.client.read, self.scope)
        self.assertEqual(self.rooms.store.status()["sequence"], 2)

    def replace_member(self):
        # Exercise the same real SQLite recovery path as protected_commits_r7.
        # Only the test disk inventory and device number are simulated.
        worker = MemberRecovery(self.rooms.store)
        spare = self.root / "spare"
        original = storage._safe
        def identity(path, *, directory):
            device, inode = original(path, directory=directory)
            return [device+1 if directory and path == spare else device, inode]
        (self.root/"two").rename(self.root/"lost")
        self.assertEqual(worker.step()["phase"], "degraded")
        self.assertRaises(Locked, self.client.read, self.scope)
        with patch.object(storage, "_safe", side_effect=identity):
            worker.approve(spare, generation=worker.status()["generation"], index=1, owner_confirmed=True)
            for _ in range(10):
                if worker.step(limit=1)["phase"] == "verified":
                    break
            else:
                self.fail("Protected replacement did not verify")
            self.assertRaises(Locked, self.client.read, self.scope)
            self.restart()
            self.assertIsNone(self.client.read(self.scope))

    def test_recovered_active_label_is_not_authority_under_new_writer(self):
        self.apply()
        self.replace_member()

    def test_retired_correction_cannot_reactivate_after_survivor_rebuild(self):
        self.apply()
        self.withdraw()
        self.replace_member()


if __name__ == "__main__":
    unittest.main()
