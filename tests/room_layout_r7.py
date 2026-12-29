"""Run python -B tests/room_layout_r7.py with VP3_STUDIO_GLB set to the pinned Cloud asset.

The default looks for the adjacent vp3 or software checkout. For an interoperability
run set VP3_INTEROP_CLOUD to a Phase 2 Cloud checkout and put Node 22+ on PATH.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.services.room_layout_r7 import STUDIO01_SHA256, studio_layout, validate_layout


def asset_file():
    if "VP3_STUDIO_GLB" in os.environ:
        return Path(os.environ["VP3_STUDIO_GLB"])
    for folder in (os.environ.get("VP3_INTEROP_CLOUD"), ROOT.parent/"vp3", ROOT.parent/"software"):
        if folder and (file := Path(folder)/"assets/ddd-room-v1/studio.glb").is_file():
            return file
    raise RuntimeError("Set VP3_STUDIO_GLB to the reviewed Studio 01 GLB before running this fixture.")


def wire(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


class Studio01Layout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = asset_file().read_bytes()
        cls.r0 = studio_layout(cls.base)
        cls.r1 = studio_layout(cls.base, shift_um=200_000)
        cls.turned = studio_layout(cls.base, shift_um=200_000, yaw_deg=180)

    def test_cross_language_digests_and_exact_bytes(self):
        self.assertEqual(hashlib.sha256(self.base).hexdigest(), STUDIO01_SHA256)
        values = (self.r0, self.r1, self.turned)
        digests = ("f9d61a157fb4ba00283ecafcf4ebe541d5f18ae77ab7a36c212568342a2abbb8",
                   "bed7adbb21fe1e3f295e1ba88cf53d9cb6791e8f503179882c435d306571c1d2",
                   "b598bc1da76d540287c21af681335c831b7fdb392601bc687253caf7f73915b2")
        for layout, expected in zip(values, digests):
            raw = wire(layout)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), expected)
            self.assertIsNone(validate_layout(json.loads(raw), self.base))

        # Also exercise live JS output when both projects are explicitly selected.
        if "VP3_INTEROP_CLOUD" in os.environ:
            program = """
                import {readFileSync} from 'node:fs';
                import {verifyStudio01} from './modules/ddd-studio-reference-v1.js';
                import {studioLayout, prepareStudio01} from './modules/ddd-studio-package-v1.js';
                const base=readFileSync('assets/ddd-room-v1/studio.glb');
                const {r0,r1}=await prepareStudio01(base);
                const turned=studioLayout(await verifyStudio01(base),{shiftUm:200000,yawDeg:180});
                for(const data of [r0,r1,turned])console.log(JSON.stringify(data));
            """
            outputs = subprocess.check_output(["node", "--input-type=module", "-e", program],
                                              cwd=os.environ["VP3_INTEROP_CLOUD"], timeout=20).splitlines()
            self.assertEqual(outputs, [wire(layout) for layout in values])
            for data in outputs:
                validate_layout(json.loads(data), self.base)

    def test_local_world_rotation_identity_and_undo(self):
        original, moved, turned = (layout["objects"] for layout in (self.r0, self.r1, self.turned))
        children = {key for key, obj in original.items() if obj["parentId"]}
        self.assertEqual(children, {"drawers", "keyboard", "deskPlant", "lamp", "monitorLeft", "monitorRight"})
        self.assertEqual([moved[key]["world"]["xyzUm"][0] for key in ("monitorLeft", "monitorRight")],
                         [137_000, 822_000])
        for key in children:
            local = original[key]["local"]
            self.assertEqual(moved[key]["local"], local)
            self.assertEqual(turned[key]["local"], local)
            x, y, z = local["xyzUm"]
            self.assertEqual(turned[key]["world"]["xyzUm"], [523_000 - x, 385_750 + y, -1_770_000 - z])
            self.assertEqual(turned[key]["world"]["yawDeg"], 180)
        self.assertEqual(turned["chair"], original["chair"])
        self.assertEqual(turned["desk"]["block"]["cornersUm"],
                         [[1_558_000, -1_368_000], [-512_000, -1_368_000],
                          [-512_000, -2_172_000], [1_558_000, -2_172_000]])
        undo = studio_layout(self.base, shift_um=200_000)
        self.assertEqual(undo, self.r1)
        undo["objects"] = dict(reversed(list(undo["objects"].items())))
        prior = copy.deepcopy(undo)
        validate_layout(undo, self.base)
        self.assertEqual(undo, prior)
        self.assertEqual(wire(undo), wire(self.r1))
        self.assertEqual(studio_layout(self.base), self.r0)

    def test_no_reparenting_duplicate_children_cycles_or_derived_field_tampering(self):
        changes = [
            ("objects.monitorLeft.parentId", "chair"),
            ("objects.monitorRight.parentId", ["desk", "chair"]),
            ("objects.desk.parentId", "monitorLeft"),
            ("objects.monitorRight.id", "monitorLeft"),
            ("objects.monitorLeft.surfaceId", "studio01/monitorRight"),
            ("objects.desk.evidence.world", "sample"),
            ("objects.monitorRight.world.xyzUm", [1_022_000, 1_061_500, -1_917_048]),
            ("objects.monitorLeft.local.xyzUm", [137_000, 1_061_500, -1_917_048]),
            ("objects.monitorLeft.world.yawDeg", 180),
            ("objects.chair", self.r1["objects"]["desk"]),
            ("objects.desk.block", self.r0["objects"]["desk"]["block"]),
            ("objects.desk.world.yawDeg", False),
            ("objects.desk.local.yawDeg", 0.0),
            ("objects.desk.local.xyzUm", (523_000, 385_750, -1_770_000)),
            ("objects.desk.world.xyzUm", [float("nan"), 385_750, -1_770_000]),
            ("objects.actor", {"joints": []}),
            ("routes", []),
            ("evidence.edit.authority", "owner"),
            ("source", "measured"),
            ("baseSha256", "0"*64),
            ("edit.shiftUm", 0),
            ("edit.yawDeg", None),
            ("edit.yawDeg", True),
            ("frame.units", "m"),
            ("url", "external"),
        ]
        for path, value in changes:
            with self.subTest(field=path), self.assertRaisesRegex(ValueError, "^invalid_room_layout$"):
                layout = copy.deepcopy(self.r1)
                dest = layout
                *parents, field = path.split(".")
                for key in parents:
                    dest = dest[key]
                dest[field] = value
                validate_layout(layout, self.base)

    def test_invalid_variants_and_base_replacement(self):
        for shift in (-250_000, 0, 250_000):
            for angle in (0, 180):
                validate_layout(studio_layout(self.base, shift_um=shift, yaw_deg=angle), self.base)
        for edit in ({"shift_um": x} for x in (-250_001, 250_001, "200000", False, 0.0)):
            with self.assertRaises(ValueError):
                studio_layout(self.base, **edit)
        for angle in (90, -180, 1, True, 180.0):
            with self.assertRaises(ValueError):
                studio_layout(self.base, yaw_deg=angle)
        corrupted = self.base[:-1] + bytes([self.base[-1] ^ 1])
        for rival in (b"", corrupted, self.base[:-1], self.base+b" ", None, bytearray(self.base)):
            with self.assertRaises(ValueError):
                validate_layout(self.r1, rival)
        candidate = copy.deepcopy(self.r1)
        del candidate["objects"]["monitorRight"]
        for value in (None, [], {}, {"edit": {}}, candidate):
            with self.assertRaises(ValueError):
                validate_layout(value, self.base)
        validate_layout(self.r1, self.base)


if __name__ == "__main__":
    unittest.main(verbosity=2)
