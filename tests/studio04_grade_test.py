"""Small synthetic controls for the independent grader. No fitting or reference asset."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

import cv2
import numpy as np

from studio04_grade import CASES, CONTROLS, SURFACES, TARGETS, compare, grade, qualify, qualify_set


def _fixture(case, *, changed=False, hidden=False):
    public, private = case / "inputs", case / "private"
    public.mkdir(parents=True)
    private.mkdir()
    h, w = 256, 320
    k = np.array([[245., 0, 159.5], [0., 245, 127.5], [0., 0., 1.]])
    targets = {
        "desk": [[.3 if changed else 0., .65, -.9], [1.15, .26, .65]],
        "monitorLeft": [[-.6, 1.62 if changed else 1.44, -.9], [.5, .5, .08]],
        "monitorRight": [[.6, 1.44, -.9], [.5, .5, .08]],
        "coffeeTable": [[-1.5, .35, .6], [.65, .65, .6]],
        "chair": [[1.5, .55, .6], [.38, .7, .54]],
    }
    objects = {key: dict(id=key, index=i+1, center=c, size=s,
                         yaw=90 if key == "chair" and changed else 0)
               for i, (key, (c, s)) in enumerate(targets.items())}
    candidate = dict(shell=[8., 3., 9.], shellCenter=[0., 1.5, 0.],
                     objects=[o | dict(views=[0, 1]) for key, o in objects.items()
                              if not (hidden and key == "monitorRight")],
                     poses=[], unknown=["monitorRight"] if hidden else [])
    for key in SURFACES:
        objects[key] = dict(index=len(objects)+1)
    ref = dict(points=[[-.5, 0., -.5], [.5, 0., -.5], [.5, 0., .5], [-.5, 0., .5]],
               rgb=[[255, 0, 0], [0, 255, 0], [0, 0, 255], [255, 0, 255]])
    truth = dict(shell=candidate["shell"], shellCenter=candidate["shellCenter"],
                 objects=objects, fixed="coffeeTable", rotated="chair", raised="monitorLeft",
                 hidden="monitorRight" if hidden else None, frames=[], reserved=[])
    capture = dict(height=h, width=w, K=k.tolist(), frames=[], reference=ref)
    for i, theta in enumerate(np.deg2rad([-29., 29., -15., 0., 15.])):
        eye = np.array([5 * np.sin(theta), 2., 5 * np.cos(theta)])
        aim = np.array([0., .8, 0.]) - eye
        z = aim / np.linalg.norm(aim)
        x = np.cross(z, [0., 1., 0.])
        x /= np.linalg.norm(x)
        pose = np.eye(4)
        pose[:3, :3] = np.stack((x, np.cross(z, x), z))
        pose[:3, 3] = -pose[:3, :3] @ eye

        def project(v):
            p = (pose[:3, :3] @ v + pose[:3, 3]) @ k.T
            return np.rint(p[:2] / p[2]).astype(np.int32)

        labels = np.fromfunction(lambda y, x: (x // 50) % len(SURFACES)+6, (h, w)).astype(np.uint8)
        masks = dict(labels=labels, depth=np.full((h, w), 8., np.float32))
        for key in (*TARGETS, *CONTROLS):
            obj = objects[key]
            size = obj["size"][::-1] if obj["yaw"] else obj["size"]
            verts = [project(obj["center"] + (np.array(index) - .5)*size)
                     for index in np.ndindex(2, 2, 2)]
            masks[key] = np.zeros((h, w), np.uint8)
            cv2.fillConvexPoly(masks[key], cv2.convexHull(np.array(verts)), 1)
            if not (hidden and key == "monitorRight"):
                labels[masks[key] == 1] = obj["index"]
                masks["depth"][masks[key] == 1] = np.linalg.norm(obj["center"] - eye)
        frame = dict(image=f"{i}.png", pose=pose.tolist(), masks=f"{i}.npz")
        rgb = cv2.cvtColor(labels * 15, cv2.COLOR_GRAY2BGR)
        for xyz, color in zip(ref["points"], ref["rgb"]):
            cv2.circle(rgb, project(xyz), 4, color[::-1], -1)
        cv2.imwrite(str((public if i < 2 else private) / frame["image"]), rgb)
        np.savez(private / frame["masks"], **masks)
        if i < 2:
            capture["frames"].append(dict(image=frame["image"], pose=frame["pose"]))
            candidate["poses"].append(frame["pose"])
            truth["frames"].append(frame)
        else:
            truth["reserved"].append(frame)
    (public / "capture.json").write_text(json.dumps(capture))
    (private / "truth.json").write_text(json.dumps(truth))
    return candidate


class GradeTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.all = {k: _fixture(self.root/k, changed=k == "changed", hidden=k == "hidden") for k in CASES}
        self.data = self.all["base"]
        self.case = self.root / "base"

    def test_synthetic_controls_pass_without_fit_and_hash_public_and_private_evidence(self):
        before = qualify_set(self.root)
        self.assertEqual(before["status"], "passed", before)
        overlay = self.root / "comparison.png"
        scored = grade(self.case, self.data, overlay=overlay)
        self.assertEqual(scored["status"], "passed", scored)
        self.assertTrue(overlay.is_file())
        report = compare(self.root, self.all)
        self.assertEqual(report["status"], "passed", report)
        self.assertEqual(before["planSha256"], report["planSha256"])
        path = self.case / "private" / "truth.json"
        original = json.loads(path.read_text())
        original["objects"]["chair"]["center"][0] += .02
        path.write_text(json.dumps(original))
        self.assertNotEqual(qualify_set(self.root)["planSha256"], before["planSha256"])

    def test_empty_midpoint_and_single_miss_are_not_passes(self):
        self.assertEqual(grade(self.case, {})["status"], "failed")
        self.assertEqual(grade(self.case, None)["status"], "unsupported")
        self.assertEqual(compare(self.root, {})["status"], "failed")
        for key in ("base", "changed"):
            self.all[key]["objects"][0]["center"][0] = .15
        report = compare(self.root, self.all)
        self.assertAlmostEqual(report["signedChangeErrorM"], .30)
        self.assertIn("signedChangeErrorM", report["reasons"])
        self.data["objects"].pop(1)
        r = grade(self.case, self.data)
        self.assertIn("missing_required", r["reasons"])
        self.assertEqual(r["minIoU"], 0.)
        self.assertIn("monitorLeft", r["missing"])

    def test_no_mirror_scale_reassignment_or_shadow_entry(self):
        for bad in ("rotation", "translation", "scale", "anchors", "missing", "ids", "extra",
                    "duplicate", "reversed", "incomplete", "nan", "support"):
            with self.subTest(bad=bad):
                c = deepcopy(self.data)
                obj = c["objects"]
                if bad == "rotation":
                    c["poses"][0][0] = [-n for n in c["poses"][0][0]]
                if bad == "translation":
                    c["poses"][1][0][3] += .5
                if bad == "scale":
                    c["shell"][0] += .06
                if bad == "anchors":
                    c["shellCenter"][0] += .11
                if bad == "missing":
                    c["poses"][1] = None
                if bad == "ids":
                    obj[1]["id"] = obj[2]["id"]
                if bad == "extra":
                    obj.append(obj[0] | {"id": "desk2"})
                if bad == "duplicate":
                    c["unknown"] = ["desk"]
                if bad == "reversed":
                    obj[1]["id"], obj[2]["id"] = obj[2]["id"], obj[1]["id"]
                if bad == "incomplete":
                    c["shell"][1] = None
                if bad == "nan":
                    obj[1]["center"][0] = float("nan")
                if bad == "support":
                    obj[0]["views"] = [0, 0]
                self.assertEqual(grade(self.case, c)["status"], "failed")

    def test_heldout_shape_and_unknown(self):
        self.data["objects"][0]["size"][2] = .1
        score = grade(self.case, self.data)
        self.assertIn("silhouette:desk", score["reasons"])
        self.assertTrue(any(x["scored"] and x["missingPixels"] for x in score["views"]))
        hidden = self.all["hidden"]
        hidden["unknown"] = []
        result = grade(self.root / "hidden", hidden)
        self.assertIn("hidden_not_unknown", result["reasons"])

    def test_unchanged_turn_and_rise_and_moving_control_fail(self):
        changed = self.all["changed"]["objects"]
        changed[-1]["yaw"] = 0
        changed[1]["center"][1] -= .18
        changed[-2]["center"][0] += .07
        r = compare(self.root, self.all)
        for key in ("turnErrorDeg", "riseErrorM", "fixedDriftM"):
            self.assertIn(key, r["reasons"])

    def test_insufficient_reserved_views_neighbors_and_exposure_fail_preflight(self):
        t = self.case / "private" / "truth.json"
        obj = json.loads(t.read_bytes())
        obj["reserved"][0]["pose"] = obj["frames"][0]["pose"]
        t.write_text(json.dumps(obj))
        self.assertIn("neighboring_direction", qualify(self.case)["reasons"])
        obj["reserved"].pop(0)
        t.write_text(json.dumps(obj))
        self.assertEqual(qualify(self.case)["status"], "inconclusive")
        self.assertEqual(grade(self.root / "hidden", self.data)["status"], "failed")

    def test_insufficient_visibility_and_invalid_depth_never_qualify(self):
        private = self.case / "private"
        for file in private.glob("*.npz"):
            with np.load(file) as arrays:
                data = dict(arrays)
            data["labels"][data["labels"] == 2] = 6
            np.savez(file, **data)
        self.assertIn("held_coverage:monitorLeft", qualify(self.case)["reasons"])
        data["depth"][0][0] = np.nan
        np.savez(file, **data)
        self.assertIn("invalid_depth", qualify(self.case)["reasons"])

    def test_unlisted_input_or_bad_scale_reference_invalidates_evidence(self):
        directory = self.case / "inputs"
        leak = directory / "mask.npz"
        leak.write_bytes(b"withheld")
        self.assertIn("unexpected_input", qualify(self.case)["reasons"])
        leak.unlink()
        path = directory / "capture.json"
        cap = json.loads(path.read_bytes())
        cap["reference"]["points"][1][0] = 1.
        path.write_text(json.dumps(cap))
        self.assertIn("wrong_calibration", qualify(self.case)["reasons"])

    def test_multipart_bounds_must_follow_visible_geometry(self):
        desk = self.data["objects"][0]
        desk["parts"] = [deepcopy(desk)]
        self.assertEqual(grade(self.case, self.data)["status"], "passed")
        desk["center"][0] += .06
        self.assertIn("inconsistent_parts:desk", grade(self.case, self.data)["reasons"])


if __name__ == "__main__":
    unittest.main()
