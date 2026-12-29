"""The Studio 01 local editor protocol over disposable R7 data.

Only pass a synthetic journal to the child. An independent Python process
must use fresh authority and the original operation ID to recover the reply.
"""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from private_store_r7 import fixture
from room_editor_recovery_r7 import journal, move, step
from room_layout_r7 import asset_file, studio_layout
from room_recovery_r7 import SCOPE, approved, grant, reopen
from app.services import private_store as storage
from app.services.room_editor_r7 import RoomEditor
from app.services.room_store_r7 import RoomStore


CREATE = {"verb": "create", "operation": "create"}
READ = {"verb": "read"}
LOOKUP = {"verb": "receipt", "operation": "edit"}
MARKER = "Private screen label 439"


def edit(head, *steps, operation="edit"):
    return dict(verb="save", operation=operation, parent=head, journal=journal(head, *steps))


def interrupt(point):
    def stop(name, index):
        if name == point:
            raise OSError("Simulated interrupted reply")

    return patch.object(storage, "_boundary", side_effect=stop)


def cold(control, request):
    rooms = RoomStore(reopen(control), current=approved)
    editor = RoomEditor(rooms, grant(rooms), base=asset_file().read_bytes())
    return [editor.request(LOOKUP), editor.request(request), editor.request(READ)]


class EditorPortTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store, nodes = fixture(Path(temp.name).resolve(), "local")
        self.control = nodes[0]
        self.base = asset_file().read_bytes()
        self.clock = 10
        self.authorized = True
        self.rooms = RoomStore(self.store, current=lambda *args: self.authorized and approved(*args),
                               clock=lambda: self.clock)
        self.access = grant(self.rooms)
        self.editor = RoomEditor(self.rooms, self.access, base=self.base)
        self.ask = self.editor.request

    def seed(self):
        r0 = self.ask(CREATE)
        self.assertEqual(r0["status"], "ok")
        self.assertEqual(r0["index"], 0)
        self.assertEqual(r0["document"]["poses"], {})
        return r0["head"]

    def marked(self, parent):
        return edit(parent, move(), step("monitorLeft", "label", MARKER))

    def no_disclosure(self, answer, expected):
        self.assertEqual(answer["status"], expected)
        self.assertNotIn(MARKER, json.dumps(answer))
        for key in ("document", "layout", "base", "scope", "room", "history", "latest", "inverse",
                    "parents", "coverage", "head", "device", "index", "notes", "operation"):
            self.assertNotIn(key, answer)

    def cold_retry(self, request):
        return json.loads(subprocess.check_output(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--retry", str(self.control)],
            input=storage._json(request), timeout=45))

    def test_create_read_move_and_receipt_only_expose_the_current_view(self):
        empty = self.ask(READ)
        self.assertEqual(empty["status"], "empty")
        self.assertTrue(empty["room"])
        self.assertEqual(empty["device"], SCOPE.device)
        self.assertNotIn("document", empty)
        self.assertEqual(self.store.status()["sequence"], 0)
        parent = self.seed()
        self.assertEqual(self.ask(CREATE)["head"], parent)
        self.no_disclosure(self.ask(LOOKUP), "missing")
        request = self.marked(parent)
        answer = self.ask(request)
        self.assertEqual(answer["status"], "ok")
        self.assertEqual(answer["index"], 1)
        self.assertEqual(answer["room"], empty["room"])
        self.assertEqual(answer["device"], empty["device"])
        self.assertEqual(answer["coverage"]["status"], "saved_locally")
        self.assertFalse(answer["coverage"]["covered"])
        self.assertFalse(answer["coverage"]["zero_loss_certified"])
        saved = self.rooms.read(self.access)
        self.assertEqual(saved["layout"], studio_layout(self.base, shift_um=200000))
        self.assertEqual(answer["document"], saved["document"])
        self.assertEqual(answer["inverse"], saved["inverse"])
        self.assertEqual(answer["head"], saved["head"])
        for key in ("base", "history", "parents", "files", "scope", "layout"):
            self.assertNotIn(key, answer)
        answer["document"]["poses"].clear()
        for query in (READ, LOOKUP, request):
            self.assertEqual(self.ask(query)["document"], saved["document"])
        self.assertEqual(self.store.status()["sequence"], 2)

    def test_reject_unknown_verbs_extra_fields_and_forged_authority(self):
        parent = self.seed()
        self.assertEqual(self.ask(self.marked(parent))["status"], "ok")
        current = self.ask(READ)
        request = edit(current["head"], move(x=100000), operation="next")
        for payload in [None, [], 1, {}, {"verb": None}, {"verb": []},
                        {"verb": "delete", "parent": current["head"]}, {"verb": "receipt"},
                        {"verb": "export"}, {"verb": "save", "operation": "missing"},
                        {"verb": "create", "operation": ""}, {"verb": "receipt", "operation": True},
                        request | {"parent": "wrong"}, request | {"journal": {}},
                        request | {"journal": request["journal"] | {"owner": True}}]:
            self.no_disclosure(self.ask(payload), "refused")
        for payload in (READ, LOOKUP, CREATE, request, {"verb": "export", "head": current["head"]}):
            for key in ("room", "device", "owner", "approved", "site", "layout", "role"):
                self.no_disclosure(self.ask(payload | {key: MARKER}), "refused")
        self.assertEqual(self.ask(READ)["head"], current["head"])
        self.assertEqual(self.store.status()["sequence"], 2)

    def test_reuse_refused_but_new_stale_save_requires_explicit_conflict_choices(self):
        r0 = self.seed()
        saved = self.ask(self.marked(r0))
        stale = edit(r0, move(x=100000), step("monitorLeft", "label", "Other"), operation="other")
        self.no_disclosure(self.ask(stale | {"operation": "edit"}), "refused")
        self.no_disclosure(self.ask(CREATE | {"operation": "edit"}), "refused")
        conflict = self.ask(stale)
        self.assertEqual(conflict["status"], "conflict")
        self.assertEqual(conflict["latest"]["head"], saved["head"])
        self.assertEqual(conflict["latest"]["document"], saved["document"])
        self.assertEqual(self.store.status()["sequence"], 2)
        proposed = deepcopy(stale)
        proposed["parent"] = saved["head"]
        self.no_disclosure(self.ask(proposed), "refused")
        proposed["journal"]["choices"] = ["mine", "latest"]
        resolved = self.ask(proposed)
        self.assertEqual(resolved["status"], "ok")
        self.assertEqual(resolved["document"]["poses"]["desk"]["x"], 100000)
        self.assertEqual(resolved["document"]["marks"]["monitorLeft.label"]["value"], MARKER)
        # Looking up a superseded receipt must never rewind the UI.
        self.assertEqual(self.ask(LOOKUP)["head"], resolved["head"])
        self.assertEqual(self.store.status()["sequence"], 3)

    def test_rejected_proposals_cannot_smuggle_unvalidated_journal_data(self):
        original = self.seed()
        saved = self.ask(self.marked(original))
        valid = step("monitorRight", "label", "Display B")
        area = dict(label="Work", x=0, z=0, w=200000, d=200000)
        invalid = [
            step("desk", "label", {"approval": True, "body": MARKER}),
            step("desk", "label", "A"*49),
            step("chair", "note", "X"*1001),
            step("chair", "note", "Line\nbreak"),
            step("monitorLeft", "lock", 1),
            step("monitorRight", "support", ["desk"]),
            step("desk", "support", True),
            move("monitorRight", 100000),
            move(yaw=45), move(x=True), move(x=6000001),
            step("chair", "pose", {"x": 0, "z": 0, "yaw": 0, "url": MARKER}),
            step("zone2", "zone", area | {"label": " "}),
            step("zone2", "zone", area | {"approval": True}),
            step("zone2", "zone", area | {"x": 2940000}),
            step("zone2", "zone", area | {"w": False}),
        ]
        for index, bad in enumerate(invalid):
            with self.subTest(index=index, field=bad["field"]):
                request = edit(saved["head"], valid, bad, operation="bad"+str(index))
                request["journal"].update(origin=original, choices=["mine", "latest"])
                self.no_disclosure(self.ask(request), "refused")
                self.assertEqual(self.store.status()["sequence"], 2)
        self.assertEqual(self.ask(READ)["document"], saved["document"])

    def test_keeping_latest_pose_must_not_apply_or_unlock_an_old_proposal(self):
        original = self.seed()
        locked = self.ask(edit(original, step("monitorLeft", "lock", True)))
        request = edit(locked["head"], move(), step("chair", "note", "Seat"), operation="review")
        request["journal"].update(origin=original, choices=["latest", "mine"])
        result = self.ask(request)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["document"]["marks"]["monitorLeft.lock"]["value"])
        self.assertEqual(result["document"]["poses"], {})
        self.assertEqual(result["document"]["notes"], {"chair": "Seat"})
        self.assertEqual(result["inverse"], [dict(id="chair", field="note", value="")])

    def test_one_conflict_decision_per_object_field_across_interleaved_steps(self):
        original = self.seed()
        saved = self.ask(self.marked(original))
        request = edit(saved["head"], move(x=50000), step("desk", "label", "Work"),
                       step("chair", "label", "Seat"), move(x=100000), operation="review")
        for first, last in (("mine", "latest"), ("latest", "mine")):
            request["journal"].update(origin=original, choices=[first, "latest", "mine", last])
            self.no_disclosure(self.ask(request), "refused")
            self.assertEqual(self.store.status()["sequence"], 2)
            self.assertEqual(self.ask(READ)["document"], saved["document"])
        # Both desk moves may be accepted while a separate field on that
        # desk keeps its latest value. The chair label is independent too.
        request["journal"]["choices"] = ["mine", "latest", "mine", "mine"]
        result = self.ask(request)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["document"]["poses"]["desk"]["x"], 100000)
        self.assertNotIn("desk.label", result["document"]["marks"])
        self.assertEqual(result["document"]["marks"]["chair.label"]["value"], "Seat")
        self.assertEqual(self.store.status()["sequence"], 3)

    def test_permission_poll_overlapping_publication_cannot_block_commit(self):
        request = self.marked(self.seed())
        reading, publishing = Event(), Event()
        polls = []
        check, lease = self.store._guard_view, self.rooms._lease

        def poll(state):
            check(state)
            if state["intent"] and not publishing.is_set():
                reading.set()
                self.assertTrue(publishing.wait(5))

        def before(point, index):
            if point == "before_witness":
                polls.append(pool.submit(self.editor.current))
                self.assertTrue(reading.wait(5))

        @contextmanager
        def publish(*args):
            with lease(*args) as result:
                publishing.set()
                yield result

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(storage, "_boundary", before), \
                patch.object(self.store, "_guard_view", poll), patch.object(self.rooms, "_lease", publish):
            answer = self.ask(request)
        self.assertTrue(polls[0].result())
        self.assertEqual(answer["status"], "ok")
        self.assertEqual(self.store.status()["sequence"], 2)

    def test_lost_acknowledgement_and_cold_replay_confirm_once(self):
        request = self.marked(self.seed())
        with interrupt("after_witness"):
            self.no_disclosure(self.ask(request), "pending")
        self.clock += 961
        self.no_disclosure(self.ask(LOOKUP), "locked")
        receipt, retry, latest = self.cold_retry(request)
        self.assertEqual(receipt["status"], "ok")
        self.assertEqual(receipt["head"], latest["head"])
        self.assertEqual(retry["head"], latest["head"])
        self.assertEqual(latest["index"], 1)
        self.assertEqual(self.store.status()["sequence"], 2)

    def test_before_witness_cold_retry_needs_the_original_operation(self):
        request = self.marked(self.seed())
        with interrupt("before_witness"):
            self.no_disclosure(self.ask(request), "pending")
        self.assertTrue(self.store.status()["pending"])
        self.assertEqual(self.store.status()["sequence"], 1)
        self.no_disclosure(self.ask(edit(request["parent"], move(x=100000))), "refused")
        receipt, retry, latest = self.cold_retry(request)
        self.no_disclosure(receipt, "missing")
        self.assertEqual(retry["status"], "ok")
        self.assertEqual(retry["head"], latest["head"])
        self.assertEqual(latest["index"], 1)
        self.assertFalse(self.store.status()["pending"])
        self.assertEqual(self.store.status()["sequence"], 2)

    def test_export_is_separate_rechecked_and_head_specific(self):
        r0 = self.seed()
        saved = self.ask(self.marked(r0))
        allow = [True]
        editor = RoomEditor(self.rooms, self.access, base=self.base, allow_export=lambda: allow[0])
        export = {"verb": "export", "head": saved["head"]}
        self.no_disclosure(self.ask(export), "refused")
        self.assertEqual(editor.request(export)["status"], "ok")
        self.no_disclosure(editor.request(export | {"head": r0}), "refused")
        allow[0] = False
        self.no_disclosure(editor.request(export), "refused")
        self.assertEqual(self.store.status()["sequence"], 2)

    def test_changing_head_while_reviewing_export_does_not_release_stale_download(self):
        head = self.ask(self.marked(self.seed()))["head"]
        request = {"verb": "export", "head": head}

        def advance():
            answer = self.ask(edit(head, move(x=100000), operation="other"))
            self.assertEqual(answer["status"], "ok")
            return True

        editor = RoomEditor(self.rooms, self.access, base=self.base, allow_export=advance)
        self.no_disclosure(editor.request(request), "refused")
        self.assertNotEqual(self.ask(READ)["head"], head)
        self.assertEqual(self.store.status()["sequence"], 3)

    def test_failed_or_withdrawn_export_prompt_never_discloses_private_context(self):
        head = self.ask(self.marked(self.seed()))["head"]
        request = {"verb": "export", "head": head}

        def failed():
            raise RuntimeError(MARKER)

        def revoked():
            self.editor.close()
            return True

        for prompt, result in ((failed, "refused"), (revoked, "locked")):
            editor = RoomEditor(self.rooms, self.access, base=self.base, allow_export=prompt)
            self.no_disclosure(editor.request(request), result)
        self.assertFalse(self.editor.current())
        self.assert_locked(head)

    def assert_locked(self, head):
        for payload in (READ, LOOKUP, CREATE, self.marked(head),
                        {"verb": "export", "head": head}, {"verb": "receipt", "operation": "unknown"}):
            self.no_disclosure(self.ask(payload), "locked")

    def test_delete_blocks_reads_receipts_exports_and_late_saves(self):
        head = self.ask(self.marked(self.seed()))["head"]
        self.rooms.delete(self.access, operation="delete", parent=head)
        self.assert_locked(head)
        self.assertEqual(self.store.status()["sequence"], 3)

    def test_expired_grant_does_not_revive_on_reauthorization(self):
        head = self.ask(self.marked(self.seed()))["head"]
        self.clock += 301
        self.assert_locked(head)
        fresh = RoomEditor(self.rooms, grant(self.rooms), base=self.base)
        self.assertEqual(fresh.request(READ)["head"], head)
        self.assert_locked(head)
        self.assertEqual(self.store.status()["sequence"], 2)

    def test_current_owner_permission_withdrawal_never_discloses_prior_content(self):
        head = self.ask(self.marked(self.seed()))["head"]
        self.authorized = False
        self.assert_locked(head)
        self.authorized = True
        self.assert_locked(head)
        self.assertEqual(self.store.status()["sequence"], 2)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--retry":
        print(json.dumps(cold(Path(sys.argv[2]), json.load(sys.stdin))))
    else:
        unittest.main()
