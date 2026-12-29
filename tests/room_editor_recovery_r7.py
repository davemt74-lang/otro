"""Controlled Studio 01 editor journals through R7 checkpoints and cold replacement."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

import room_recovery_r7 as rec
from app.services import private_store as storage
from app.services.room_store_r7 import RoomStore
from app.services.room_motion_r7 import pose_layout


def step(name, field, value, at=1000, source="owner"):
    return dict(id=name, field=field, value=value, source=source, at=at)


def move(name="desk", x=200000, z=0, yaw=0, source="owner"):
    return step(name, "pose", dict(x=x, z=z, yaw=yaw), source=source)


def journal(head, *steps, choices=()):
    return dict(origin=head, choices=list(choices), steps=list(steps))


def snapshot(room):
    # Compare every support transform, note, provenance, decision and inverse.
    return {key: storage._digest(value if key == "base" else storage._json(value))
            for key, value in room.items()}


def cold_read(control):
    rooms = RoomStore(rec.reopen(control), current=rec.approved)
    access = rec.grant(rooms)
    return dict(snapshot=snapshot(rooms.read(access)), receipt=rooms.receipt(access, operation="move"))


class EditorRecovery(unittest.TestCase):
    # Reuse only the test fixture. Avoid collecting the Phase 2 tests twice.
    setUp = rec.RoomRecovery.setUp
    checkpoint = rec.RoomRecovery.checkpoint
    recovery = rec.RoomRecovery.recovery
    lose_member = rec.RoomRecovery.lose_member
    replace_member = rec.RoomRecovery.replace_member

    def submit(self, name, parent, *steps, origin=None, choices=()):
        return self.rooms.edit(self.access, operation=name, parent=parent,
                               journal=journal(origin or parent, *steps, choices=choices))

    def test_edited_room_cold_replacement_and_two_restarts(self):
        r1 = self.submit("move", self.r0["head"], move())
        self.assertEqual(self.rooms.read(self.access)["layout"], self.moved)
        self.assertEqual(self.submit("move", self.r0["head"], move()), r1)
        self.assertRaises(storage.Refused, self.submit, "move", self.r0["head"], move(x=100000))
        area = dict(label="Work", x=0, z=-1200000, w=2400000, d=1600000)
        self.submit("inspect", r1["head"], step("monitorLeft", "label", "Display A"),
                    step("monitorRight", "label", "Display B"),
                    step("monitorRight", "note", "Private edit 729"),
                    step("monitorLeft", "support", True), step("monitorRight", "support", True),
                    step("zone1", "zone", area), step("monitorRight", "lock", True))
        room = self.rooms.read(self.access)
        doc = room["document"]
        self.assertEqual(doc["zones"]["zone1"], area)
        self.assertEqual(doc["notes"], {"monitorRight": "Private edit 729"})
        self.assertTrue(doc["marks"]["monitorRight.lock"]["value"])
        for key, name, x in [("monitorLeft", "Display A", 137000), ("monitorRight", "Display B", 822000)]:
            self.assertEqual(doc["marks"][key+".label"]["value"], name)
            self.assertEqual(doc["marks"][key+".pose"]["authority"], "derived")
            self.assertEqual(doc["marks"][key+".support"]["authority"], "owner")
            self.assertEqual(room["layout"]["objects"][key]["world"]["xyzUm"][0], x)
        self.assertEqual(room["revision"], 3)
        self.checkpoint()
        self.replace_member(self.lose_member())
        self.assertRaises(rec.DENIED, self.rooms.read, self.access)
        for _ in range(2):
            expected = dict(snapshot=snapshot(room), receipt=r1)
            result = subprocess.check_output(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--cold", str(self.control)],
                env={**os.environ, "VP3_STUDIO_GLB": str(self.root / "no-installed-sample.glb")}, timeout=30)
            self.assertEqual(json.loads(result), expected)

    def test_locked_child_blocks_moves_and_raw_bypass_then_unlock_retains_identity(self):
        r1 = self.submit("label", self.r0["head"], step("monitorLeft", "label", "screen-1"),
                         step("monitorLeft", "lock", True), step("monitorLeft", "note", "Old note"))
        for source in ("owner", "suggestion", "revert", "import"):
            self.assertRaises(storage.Refused, self.submit, "advance", r1["head"], move(source=source))
        self.assertRaises(storage.Refused, self.rooms.save, self.access, operation="direct",
                          parent=r1["head"], layout=self.moved)
        self.assertEqual(self.store.status()["sequence"], 2)
        self.submit("unlock", r1["head"], step("monitorLeft", "lock", False), move(source="suggestion"))
        room = self.rooms.read(self.access)
        self.assertEqual(room["layout"], self.moved)
        self.assertEqual(room["notes"]["monitorLeft"], "Old note")
        marks = room["document"]["marks"]
        self.assertEqual(marks["monitorLeft.label"]["value"], "screen-1")
        self.assertEqual(marks["desk.pose"]["source"], "suggestion")
        self.assertEqual(marks["monitorLeft.pose"]["authority"], "derived")

    def test_conflicting_offline_steps_need_explicit_decisions(self):
        r1 = self.submit("first", self.r0["head"], move(), step("monitorLeft", "label", "Main"))
        proposal = (move(x=100000), step("monitorLeft", "label", "Other"))
        self.assertRaises(storage.Refused, self.submit, "late", self.r0["head"], *proposal)
        for choices in ([], ["mine"], ["latest", "latest"], ["unresolved", "mine"]):
            self.assertRaises(storage.Refused, self.submit, "review", r1["head"], *proposal,
                              origin=self.r0["head"], choices=choices)
        self.assertEqual(self.rooms.read(self.access)["head"], r1["head"])
        self.submit("review", r1["head"], *proposal, origin=self.r0["head"], choices=["mine", "latest"])
        room = self.rooms.read(self.access)
        self.assertEqual(room["layout"], pose_layout(self.original, {"desk": dict(x=100000, z=0, yaw=0)}))
        self.assertEqual(room["document"]["marks"]["monitorLeft.label"]["value"], "Main")
        self.assertEqual(room["history"][-1]["editor"]["choices"], ["mine", "latest"])
        self.assertEqual(room["revision"], 3)

    def test_invalid_sweep_is_atomic_and_legal_rotation_reverts_as_new_revision(self):
        r0 = self.r0["head"]
        for bad in (move(x=0, yaw=180), move("chair", 0, 0, 90), move("floorPlant", 5000000),
                    move("monitorRight", 20000), step("zone17", "zone", None),
                    step("chair", "support", True), step("desk", "label", "bad\ntext")):
            self.assertRaises(ValueError, self.submit, "reject", r0, step("chair", "note", "hidden"), bad)
            self.assertEqual(self.rooms.read(self.access)["notes"], {})
        self.assertEqual(self.store.status()["sequence"], 1)
        r1 = self.submit("rotate", r0, move("chair", 2100000), move(x=0, z=900000), move(x=0, z=900000, yaw=90))
        snapshot1 = self.rooms.read(self.access)
        self.assertEqual(snapshot1["layout"]["objects"]["keyboard"]["world"]["yawDeg"], 90)
        reverse = [step(s["id"], s["field"], s["value"], source="revert") for s in snapshot1["inverse"]]
        self.submit("revert", r1["head"], *reverse)
        reverted = self.rooms.read(self.access)
        self.assertEqual(reverted["history"][:-1], snapshot1["history"])
        self.assertEqual(reverted["layout"], self.original)
        self.assertEqual(reverted["revision"], 3)

    def test_tombstone_and_revocation_fence_delayed_edit(self):
        r1 = self.submit("first", self.r0["head"], move())
        self.rooms.delete(self.access, operation="withdraw", parent=r1["head"])
        self.assertRaises(rec.DENIED, self.submit, "stale", r1["head"], move(x=100000))
        self.assertRaises(rec.DENIED, self.rooms.read, self.access)
        self.assertEqual(set(self.checkpoint()), {"inventory.json"})
        self.replace_member(self.lose_member())
        self.rooms = RoomStore(rec.reopen(self.control), current=rec.approved)
        self.access = rec.grant(self.rooms)
        self.assertRaises(rec.DENIED, self.submit, "delayed", r1["head"], move(x=100000))
        self.assertRaises(rec.DENIED, self.rooms.receipt, self.access, operation="first")
        self.assertEqual(self.store.status()["sequence"], 3)

    def test_revoking_live_authority_denies_unpublished_edit(self):
        self.store.fence(generation=1, revoke=rec.SCOPE.profile)
        self.assertRaises(rec.DENIED, self.submit, "move", self.r0["head"], move())
        self.assertRaises(rec.DENIED, rec.grant, self.rooms)
        self.assertEqual(self.store.status()["sequence"], 1)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--cold":
        print(json.dumps(cold_read(Path(sys.argv[2]))))
    else:
        unittest.main()
