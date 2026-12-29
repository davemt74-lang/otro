"""Crash, authorization and concurrent writer checks on disposable R7 room stores."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import time
import unittest
from unittest.mock import patch

from room_recovery_r7 import ACTIONS, SCOPE, approved, grant, reopen
from room_layout_r7 import asset_file
from private_store_r7 import turn
from app.services import private_store as storage
from app.services.room_layout_r7 import studio_layout
from app.services.room_store_r7 import RoomStore


BOUNDARIES = {"intent": -1, "before_value": 0, "after_value": 0,
              "before_receipt": 0, "after_receipt": 0,
              "before_witness": -1, "after_witness": -1}


def edit(base, parent):
    return dict(operation="edit", parent=parent, layout=studio_layout(base, shift_um=200_000))


def interrupt(control, point):
    rooms = RoomStore(reopen(control), current=approved)
    access = grant(rooms)
    original = rooms.read(access)

    def stop(name, index):
        if name == point and index == BOUNDARIES[point]:
            os._exit(91)  # No finally blocks, connection cleanup or SQLite rollback.

    with patch.object(storage, "_boundary", side_effect=stop):
        rooms.save(access, **edit(original["base"], original["head"]))
    raise AssertionError("Save did not reach the selected interruption")


class RoomInterruption(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.base = asset_file().read_bytes()
        self.original = studio_layout(self.base)

    def seed(self, name):
        control, member = self.root / name / "control", self.root / name / "member"
        control.mkdir(parents=True)
        member.mkdir()
        store = reopen(control)
        store.initialize([member], level="local", rehearsal=True)
        rooms = RoomStore(store, current=approved)
        r0 = rooms.save(grant(rooms), operation="create", parent=None,
                        layout=self.original, base=self.base)
        self.assertEqual(r0["status"], "rehearsal_verified")
        return control, r0["head"]

    def test_abrupt_exit_and_exact_replay(self):
        for point in BOUNDARIES:
            with self.subTest(point=point):
                control, parent = self.seed(point)
                child = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()),
                                        "--interrupt", str(control), point], timeout=45)
                self.assertEqual(child.returncode, 91)
                # Discard all grants and adapters. The writer never returned a result.
                store = reopen(control)
                rooms = RoomStore(store, current=approved)
                access = grant(rooms)
                request = edit(self.base, parent)
                visible = rooms.read(access)
                status = store.status()
                self.assertEqual(visible["base"], self.base)
                if point == "after_witness":
                    self.assertFalse(status["pending"])
                    self.assertEqual(status["sequence"], 2)
                    previous = rooms.receipt(access, operation="edit")
                    self.assertEqual(visible["head"], previous["head"])
                    self.assertEqual(visible["layout"], request["layout"])
                else:
                    self.assertTrue(status["pending"])
                    self.assertEqual(status["sequence"], 1)
                    self.assertEqual(visible["head"], parent)
                    self.assertEqual(visible["layout"], self.original)
                    self.assertEqual(len(visible["history"]), 1)
                    self.assertRaises(storage.Refused, rooms.receipt, access, operation="edit")
                for changed in ({"operation": "replacement"}, {"layout": self.original}):
                    self.assertRaises(storage.Refused, rooms.save, access, **(request | changed))
                result = rooms.save(access, **request)
                self.assertEqual(result["status"], "rehearsal_verified")
                self.assertEqual((result["revision"], result["index"]), (2, 1))
                if point == "after_witness":
                    self.assertEqual(result, previous)
                self.assertEqual(rooms.save(access, **request), result)
                self.assertEqual(rooms.receipt(access, operation="edit"), result)
                room = rooms.read(access)
                self.assertEqual(room["head"], result["head"])
                self.assertEqual([v["layout"] for v in room["history"]],
                                 [self.original, request["layout"]])
                self.assertEqual(room["history"][-1]["parent"], parent)
                self.assertEqual(store.status()["sequence"], 2)
                self.assertFalse(store.status()["pending"])

    def test_permission_withdrawn_before_witness_does_not_block_chat(self):
        control, parent = self.seed("withdrawn")
        original_snapshot = reopen(control).snapshot(now=int(time.time()))[1]
        permitted = True

        def withdraw(point, index):
            nonlocal permitted
            if point == "before_witness":
                permitted = False

        rooms = RoomStore(reopen(control), current=lambda *args: permitted and approved(*args))
        access = grant(rooms)
        request = edit(self.base, parent)
        with patch.object(storage, "_boundary", side_effect=withdraw):
            result = rooms.save(access, **request)
        self.assertFalse(permitted)
        self.assertEqual(result, dict(status="pending", operation="edit", retain_source=True))
        self.assertRaises(storage.Refused, rooms.read, access)
        store = reopen(control)
        fresh = RoomStore(store, current=approved)
        owner = grant(fresh)
        self.assertEqual(store.status()["sequence"], 1)
        self.assertFalse(store.status()["pending"])
        self.assertTrue(store.status()["write_available"])
        self.assertEqual(store.snapshot(now=int(time.time()))[1], original_snapshot)
        self.assertRaises(storage.Refused, fresh.receipt, owner, operation="edit")
        self.assertRaises(storage.Refused, fresh.save, owner, **request)
        self.assertEqual(fresh.read(owner)["layout"], self.original)
        message = turn()
        saved = store.save(**message)
        self.assertEqual(saved["status"], "rehearsal_verified")
        self.assertEqual(store.read(message["record"], SCOPE.profile, now=int(time.time()))[1], saved)
        self.assertEqual(store.status()["sequence"], 2)
        visible = fresh.read(owner)
        self.assertEqual(visible["head"], parent)
        self.assertEqual([v["layout"] for v in visible["history"]], [self.original])

    def test_competing_devices_share_one_parent(self):
        control, parent = self.seed("concurrent")
        scopes = [SCOPE, replace(SCOPE, device="tablet")]
        rooms = [RoomStore(reopen(control), current=lambda s, site, action:
                           s in scopes and site == "office" and action in ACTIONS) for _ in scopes]
        grants = [adapter.open(scope, site="office", actions=ACTIONS, owner_confirmed=True)
                  for adapter, scope in zip(rooms, scopes)]
        requests = [dict(operation="edit_" + scope.device, parent=parent,
                         layout=studio_layout(self.base, shift_um=shift))
                    for scope, shift in zip(scopes, (200_000, -200_000))]
        # Both requests must finish validating R0 before either enters the real
        # SQLite write path. A check only in the room adapter cannot win this race.
        ready = Barrier(2, timeout=15)
        submit = storage.PrivateStore._submit

        def simultaneous(store, **kwargs):
            ready.wait()
            return submit(store, **kwargs)

        def compete(i):
            try:
                return rooms[i].save(grants[i], **requests[i])
            except storage.Refused:
                return None

        with patch.object(storage.PrivateStore, "_submit", simultaneous):
            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(compete, (0, 1)))
        self.assertEqual(outcomes.count(None), 1)
        loser = outcomes.index(None)
        winner = 1 - loser
        result = outcomes[winner]
        self.assertEqual(result["status"], "rehearsal_verified")
        operation = requests[winner]["operation"]
        self.assertEqual(rooms[winner].receipt(grants[winner], operation=operation), result)
        for request in requests:
            self.assertRaises(storage.Refused, rooms[loser].receipt, grants[loser],
                              operation=request["operation"])
        self.assertRaises(storage.Refused, rooms[loser].save, grants[loser], **requests[loser])
        for adapter, access in zip(rooms, grants):
            view = adapter.read(access)
            self.assertEqual(view["head"], result["head"])
            self.assertEqual(view["layout"], requests[winner]["layout"])
            self.assertEqual(len(view["history"]), 2)
            self.assertEqual(view["history"][-1]["device"], scopes[winner].device)
        self.assertEqual(reopen(control).status()["sequence"], 2)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--interrupt":
        interrupt(Path(sys.argv[2]), sys.argv[3])
    else:
        unittest.main()
