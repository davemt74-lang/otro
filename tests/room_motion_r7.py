"""Exact storage geometry and sweep parity with the paired Studio 01 editor."""
from copy import deepcopy
import hashlib
import json
import os
import random
import subprocess
import unittest

from room_layout_r7 import asset_file, studio_layout, wire
from app.services.room_motion_r7 import check_move, check_placement, pose_layout


def p(x=0, z=0, yaw=0):
    return dict(x=x, z=z, yaw=yaw)


class StudioMotion(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = asset_file().read_bytes()
        cls.r0 = studio_layout(cls.base)

    def test_exact_layout_reconstruction_and_undo(self):
        for x in (-250000, 0, 200000, 250000):
            for yaw in (0, 180):
                layout = pose_layout(self.r0, {"desk": p(x, 0, yaw)})
                self.assertEqual(wire(layout), wire(studio_layout(self.base, shift_um=x, yaw_deg=yaw)))
        moved = {"desk": p(200000)}
        self.assertTrue(check_move(self.r0, {}, moved))
        self.assertTrue(check_move(self.r0, moved, {}))
        self.assertEqual(self.r0, studio_layout(self.base))

    def test_swept_translations_turns_and_combined_paths(self):
        for target in ({"desk": p(yaw=180)}, {"chair": p(yaw=90)}, {"floorPlant": p(5000000)},
                       {"chair": p(0, 240000, 180)}):
            self.assertTrue(check_placement(pose_layout(self.r0, target)))
            self.assertRaises(ValueError, check_move, self.r0, {}, target)
        staged = {"chair": p(0, 240000)}
        self.assertTrue(check_move(self.r0, {}, staged))
        self.assertTrue(check_move(self.r0, staged, {"chair": p(0, 240000, 180)}))
        chair = {"chair": p(2100000)}
        self.assertTrue(check_move(self.r0, {}, chair))
        before = chair | {"desk": p(0, 900000)}
        after = chair | {"desk": p(0, 900000, 90)}
        self.assertTrue(check_move(self.r0, chair, before))
        self.assertTrue(check_move(self.r0, before, after))
        self.assertTrue(check_move(self.r0, after, before))
        self.assertRaises(ValueError, check_move, self.r0, {}, before)
        self.assertRaises(ValueError, check_move, self.r0, {}, chair, [2100000, -1700000, 7])
        self.assertRaises(ValueError, check_move, self.r0, {}, {"chair": p(2000000, 500000)})

    def test_pose_shape_and_support_identity(self):
        for bad in ({"monitorLeft": p()}, {"desk": p(True)}, {"chair": p(0.0)}, {"chair": p(yaw=360)},
                    {"desk": p() | {"lock": True}}, {"actor": p()}, {"desk": p(yaw=float("nan"))}):
            self.assertRaises(ValueError, pose_layout, self.r0, bad)
        fake = deepcopy(self.r0)
        fake["objects"]["desk"]["parentId"] = "monitorLeft"
        self.assertRaises(ValueError, pose_layout, fake, {})

    @unittest.skipUnless(os.environ.get("VP3_INTEROP_CLOUD"), "Requires paired Cloud checkout")
    def test_client_and_host_match_on_deterministic_motion_corpus(self):
        rng = random.Random(203)
        cases = [({}, {"desk": p(200000)}), ({}, {"floorPlant": p(5000000)}),
                 ({"chair": p(2100000), "desk": p(0, 900000)},
                  {"chair": p(2100000), "desk": p(0, 900000, 90)})]
        for key in ("desk", "chair", "sofa", "coffeeTable", "floorPlant", "bookcase"):
            for i in range(32):
                cases.append(({}, {key: p(rng.randint(-800000, 800000), rng.randint(-800000, 800000),
                                          i % 4 * 90)}))
        program = """
import fs from 'node:fs';
import {createHash} from 'node:crypto';
import {poseLayout,checkMove} from './modules/ddd-studio-motion-v1.js';
import {prepareStudio01} from './modules/ddd-studio-package-v1.js';
const {r0}=await prepareStudio01(fs.readFileSync('assets/ddd-room-v1/studio.glb'));
console.log(JSON.stringify(JSON.parse(fs.readFileSync(0,'utf8')).map(([a,b])=>{
 const hash=createHash('sha256').update(JSON.stringify(poseLayout(r0,b))).digest('hex');
 try{return [hash,checkMove(r0,a,b)]}catch{return [hash,false]}
})));
"""
        result = json.loads(subprocess.check_output(["node", "--input-type=module", "-e", program],
                            input=wire(cases), cwd=os.environ["VP3_INTEROP_CLOUD"], timeout=45))
        self.assertEqual(len(result), len(cases))
        for (a, b), (digest, accepted) in zip(cases, result):
            self.assertEqual(hashlib.sha256(wire(pose_layout(self.r0, b))).hexdigest(), digest, b)
            try:
                allowed = check_move(self.r0, a, b)
            except ValueError:
                allowed = False
            self.assertEqual(allowed, accepted, b)


if __name__ == "__main__":
    unittest.main()
