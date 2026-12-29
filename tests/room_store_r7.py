"""Cross-repository checks for prepared edits and durable local Studio 01 receipts."""
from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from private_store_r7 import fixture, turn
from room_layout_r7 import asset_file
from room_recovery_r7 import SCOPE, ACTIONS, grant, reopen
from app.services import private_store as storage
from app.services.private_access_r7 import PURPOSE, REMOTE
from app.services.room_store_r7 import RoomStore
from app.services.room_layout_r7 import studio_layout
from app.services.room_ingress_r7 import RoomIngress


CLOUD = os.environ.get("VP3_INTEROP_CLOUD")
PREPARE = """
import fs from 'node:fs';
import {verifyStudio01} from './modules/ddd-studio-reference-v1.js';
import {prepareStudio01, studioLayout} from './modules/ddd-studio-package-v1.js';
import {reviewStudioConflict,resolveStudioConflict} from './modules/ddd-studio-conflict-v1.js';
const bytes=fs.readFileSync('assets/ddd-room-v1/studio.glb');
const {r0,r1}=await prepareStudio01(bytes);
const current=JSON.parse(fs.readFileSync(0,'utf8'));
if(current===null){
 console.log(JSON.stringify([r0,r1]));
}else{
 const base=await verifyStudio01(bytes);
 const make=(source,parent,device,timeMs,layout)=>{
  const stamp={editor:current.scope.owner,device,timeMs};
  return {source,parent,scope:current.scope,layout,fields:{shiftUm:stamp,yawDeg:stamp}};
 };
 const review=await reviewStudioConflict(base,()=>current,{
  approved:make('approved',current.head,'pc',10,r1),
  mine:make('mine',current.predecessors[0],'tablet',0,studioLayout(base,{shiftUm:100000})),
  scan:make('synthetic-scan',current.head,'pc',90000,studioLayout(base,{shiftUm:-10000,yawDeg:180}))
 });
 const decisions={'desk.shiftUm':'keep-mine','desk.yawDeg':'unresolved'};
 const pending=resolveStudioConflict(review,decisions);
 decisions['desk.yawDeg']='accept-proposed';
 const ready=resolveStudioConflict(review,decisions);
 console.log(JSON.stringify([pending,ready]));
}
"""


def from_cloud(state=None):
    return json.loads(subprocess.check_output(
        ["node", "--input-type=module", "-e", PREPARE], input=storage._json(state), cwd=CLOUD, timeout=30))


class RoomStoreTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.store, self.nodes = fixture(self.root / "data", "local")
        self.now = 100
        self.rooms = RoomStore(self.store, current=lambda *_: True, clock=lambda: self.now)
        self.access = grant(self.rooms)
        self.base = asset_file().read_bytes()
        self.r0 = studio_layout(self.base)
        self.r1 = studio_layout(self.base, shift_um=200000)

    def seed(self):
        return self.rooms.save(self.access, operation="create", parent=None, layout=self.r0,
                               base=self.base, notes={"monitorRight": "private-note-557"})

    def other(self, *, site="office", actions=ACTIONS, **kwargs):
        return self.rooms.open(replace(SCOPE, **kwargs), site=site, actions=actions, owner_confirmed=True)

    @unittest.skipUnless(CLOUD, "Set VP3_INTEROP_CLOUD for the paired release test")
    def test_real_cloud_edits_stage_restart_resolve_and_undo(self):
        root = self.root / "stage"
        root.mkdir()
        ingress = RoomIngress(self.rooms, root)
        head = None
        for i, layout in enumerate(from_cloud()):
            op = "import" + str(i)
            raw = storage._json(layout)
            scope = ingress.begin(self.access, operation=op, parent=head, size=len(raw),
                                  sha256=storage._digest(raw), expires_at=int(time.time()) + 1800)
            ingress.put(self.access, scope, "layout", raw)
            if not i:
                ingress.put(self.access, scope, "studio", self.base)
            ingress = RoomIngress(self.rooms, root)
            receipt = ingress.finish(self.access, scope, operation=op, parent=head)
            self.assertEqual(receipt["status"], "saved_locally")
            self.assertEqual(receipt["index"], i)
            self.assertEqual(self.rooms.receipt(self.access, operation=op), receipt)
            head = receipt["head"]
        self.assertEqual(self.rooms.read(self.access)["layout"], self.r1)
        self.assertEqual(list(root.rglob("*.vp3t")), [])
        tablet = self.other(device="tablet")
        pending, ready = from_cloud(self.rooms.review_state(tablet))

        def deny(proposal):
            self.assertRaises(ValueError, self.rooms.resolve, tablet, operation="reject", review=proposal)
            self.assertEqual(self.store.status()["sequence"], 2)

        deny(pending)
        for path, invalid in [
            (("scope", "generation"), 2), (("parent", "revision"), True),
            (("origins", "mine", "digest"), "0"*64), (("scope", "room"), "another"),
            (("fields", 0, "mine", "device"), "unknown"), (("fields", 0, "mine", "value"), 90000),
            (("decisions", "desk.yawDeg"), "unresolved"), (("decisions", "desk.shiftUm"), "accept-proposed"),
            (("layout", "objects", "monitorRight", "parentId"), None),
        ]:
            changed = deepcopy(ready)
            item = changed
            for step in path[:-1]:
                item = item[step]
            item[path[-1]] = invalid
            deny(changed)
        self.assertRaises(ValueError, self.rooms.resolve, self.access, operation="wrong", review=ready)
        confirmed = self.rooms.resolve(tablet, operation="review", review=ready)
        self.assertEqual(self.rooms.resolve(tablet, operation="review", review=ready), confirmed)
        self.assertRaises(ValueError, self.rooms.resolve, tablet, operation="stale", review=ready)
        room = self.rooms.read(self.access)
        self.assertEqual(room["layout"], studio_layout(self.base, shift_um=100000, yaw_deg=180))
        self.assertEqual(room["history"][-1]["resolution"], {k:v for k,v in ready.items() if k != "layout"})
        undo = self.rooms.save(self.access, operation="undo", parent=confirmed["head"], layout=self.r1)
        self.store.fence(generation=1)
        self.assertRaises(ValueError, self.rooms.read, tablet)
        cold = RoomStore(reopen(self.nodes[0]), current=lambda *_: True)
        saved = cold.read(grant(cold))
        self.assertEqual(saved["layout"], self.r1)
        self.assertEqual(saved["base"], self.base)
        self.assertEqual(saved["head"], undo["head"])
        self.assertEqual(saved["history"][:-1], room["history"])
        self.assertEqual(saved["revision"], 4)

    def test_lost_reply_over_sixteen_minutes_and_different_request(self):
        original = self.seed()
        request = dict(operation="move", parent=original["head"], layout=self.r1)

        def stop(point, index):
            if point == "after_witness":
                raise OSError("lost reply")

        with patch.object(storage, "_boundary", side_effect=stop):
            outcome = self.rooms.save(self.access, **request)
        self.assertEqual(outcome, {"status":"pending", "operation":"move", "retain_source":True})
        self.now += 961
        self.assertRaises(ValueError, self.rooms.receipt, self.access, operation="move")
        fresh = grant(self.rooms)
        receipt = self.rooms.receipt(fresh, operation="move")
        self.assertEqual(self.rooms.save(fresh, **request), receipt)
        self.assertEqual(self.rooms.read(fresh)["notes"], {"monitorRight":"private-note-557"})
        for patch_values in (dict(notes={}), dict(layout=self.r0), dict(parent="0"*64)):
            self.assertRaises(ValueError, self.rooms.save, fresh, **(request | patch_values))
        self.assertRaises(ValueError, self.rooms.save, self.other(device="second"), **request)
        self.assertEqual(self.store.status()["sequence"], 2)

    def test_permissions_and_local_only(self):
        self.seed()
        for action in ACTIONS:
            self.assertNotIn(action, REMOTE)
            self.assertFalse(SCOPE.allows(action, PURPOSE[action], local=False))
            self.assertTrue(SCOPE.allows(action, PURPOSE[action], local=True))
        self.assertRaises(ValueError, self.rooms.open, SCOPE, site="office", actions=ACTIONS, owner_confirmed=False)
        for values in [dict(account="other"), dict(role="phone"), dict(person="different")]:
            self.assertRaises(ValueError, self.other, **values)
        for values in [dict(profile="other"), dict(site="studio"), dict(record="twin"),
                       dict(person="other", subject="other")]:
            access = self.other(**values)
            self.assertRaises(ValueError, self.rooms.read, access)
            self.assertRaises(ValueError, self.rooms.receipt, access, operation="create")
        self.assertRaises(ValueError, self.rooms.read, self.access)
        fresh = self.other(actions=frozenset({"room.read"}))
        parent = self.rooms.read(fresh)["head"]
        self.assertRaises(ValueError, self.rooms.delete, fresh, operation="delete", parent=parent)
        self.assertRaises(ValueError, self.rooms.save, fresh, operation="edit", parent=parent, layout=self.r1)
        self.store.fence(generation=1, revoke="me")
        self.assertRaises(ValueError, self.rooms.read, fresh)
        self.assertRaises(ValueError, grant, self.rooms)

    def test_no_alternate_route_or_post_delete_replay(self):
        start = self.seed()
        record = self.rooms.record(self.access)
        self.assertRaises(ValueError, self.store.save, **turn(kind="room"))
        self.assertRaises(ValueError, self.store.save, **turn(record=record, prior=1))
        self.assertRaises(ValueError, self.store.read, record, "me", now=int(time.time()))
        self.assertRaises(ValueError, self.rooms.save, self.access, operation="label", parent=start["head"],
                          layout=self.r1, notes={"badObject":"marker"})
        tablet = self.other(device="tablet")
        deleted = self.rooms.delete(self.access, operation="remove", parent=start["head"])
        self.assertEqual(self.rooms.delete(self.access, operation="remove", parent=start["head"]), deleted)
        self.assertRaises(ValueError, self.rooms.save, tablet, operation="edit", parent=start["head"], layout=self.r1)
        self.assertRaises(ValueError, self.rooms.save, tablet, operation="new", parent=None, layout=self.r0, base=self.base)
        self.assertRaises(ValueError, self.rooms.read, tablet)
        self.assertRaises(ValueError, self.rooms.receipt, self.access, operation="create")
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"private-note-557", path.read_bytes())

    def test_bad_base_and_history_or_manifest_capacity_leave_head_intact(self):
        for layout, base in [(self.r1, self.base), (self.r0, self.base[:-1])]:
            self.assertRaises(ValueError, self.rooms.save, self.access, operation="start", parent=None,
                              layout=layout, base=base)
        first = self.seed()
        for setting in ("_MAX_HISTORY", "_MAX_MANIFEST"):
            with patch("app.services.room_store_r7." + setting, 1):
                self.assertRaises(ValueError, self.rooms.save, self.access, operation="edit",
                                  parent=first["head"], layout=self.r1)
        self.assertEqual(self.rooms.read(self.access)["head"], first["head"])
        self.assertEqual(self.store.status()["sequence"], 1)


if __name__ == "__main__":
    unittest.main()
