"""Run python -B tests/studio06_fixture_test.py against the pinned Studio 01 GLB.

Set VP3_INTEROP_CLOUD to the matching Cloud checkout to verify both JS transforms.
"""
from itertools import combinations, product
from math import atan2, degrees, dist
import json
import os
import subprocess
import unittest

import numpy as np

from room_layout_r7 import asset_file, studio_layout
from studio06_fixture import ddd_box, evaluate, floor, pixel
from app.services.studio04_jobs import _corners


def cloud(program, data):
    raw = subprocess.check_output(["node", "--input-type=module", "-e", program],
                                  input=json.dumps(data, allow_nan=False).encode(), timeout=20,
                                  cwd=os.environ["VP3_INTEROP_CLOUD"])
    return json.loads(raw)


class Measurements(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.room = studio_layout(asset_file().read_bytes())

    def test_independent_survey_matches_studio01(self):
        spec = floor()
        frame = self.room["frame"]
        self.assertEqual((frame["units"], frame["origin"], frame["up"], frame["north"]),
                         ("um", "floor center", "Y", "-Z"))
        x, z = [(m // 2 - 40_000) / 1e6 for m in self.room["placementUm"]]
        self.assertEqual([p["xz"] for p in spec["corners"]],
                         [[-x, z], [x, z], [x, -z], [-x, -z]])
        checks = spec["checks"]
        self.assertGreaterEqual(len(checks), 8)
        self.assertEqual(len({(u > 0, v > 0) for u, v in (p["xz"] for p in checks)}), 4)
        marks = spec["corners"] + checks
        self.assertEqual(len(set(m["id"] for m in marks)), len(marks))
        for a, b in combinations(marks, 2):
            self.assertGreater(dist(a["xz"], b["xz"]), .05)
        for mark in marks:
            uv = mark["pixel"]
            self.assertTrue(0 < uv[0] < 959 and 0 < uv[1] < 719)
            self.assertLessEqual(dist(uv, pixel(*mark["xz"])), .18)
            q = np.array(mark["xz"]) * 1e6
            if mark in checks:
                self.assertTrue(abs(q[0]) < x * 1e6 and abs(q[1]) < z * 1e6)
            for obj in self.room["objects"].values():
                if obj["block"]:
                    bounds = np.asarray(obj["block"]["cornersUm"])
                    self.assertFalse(np.all((q >= bounds.min(axis=0)) & (q <= bounds.max(axis=0))))

    @staticmethod
    def desk():
        return {"version": 1, "reviewed": True, "axes": "USD-Z-up", "units": "m",
                "position": [.323, 1.770, .38575],
                "bounds": [[-1.035, -.402, -.38575], [1.035, .402, .38575]],
                "rotation": [[.6, -.8, 0], [.8, .6, 0], [0, 0, 1]]}

    def test_convert_once_including_rotation_and_bounds(self):
        # A non-axis-aligned pose exposes sign mistakes and swapped extents.
        desk = self.room["objects"]["desk"]
        box = {"center": np.array(desk["world"]["xyzUm"]) / 1e6,
               "size": np.array(desk["sizeUm"]) / 1e6, "yaw": degrees(atan2(.8, .6))}
        converted = ddd_box(self.desk())
        self.assertEqual(converted["axes"], "DDD-Y-up")
        with self.assertRaises(ValueError):
            ddd_box(converted)
        np.testing.assert_allclose(converted["position"], box["center"])
        low, high = np.array(converted["bounds"])
        np.testing.assert_allclose(high - low, box["size"])
        rotation = np.array(converted["rotation"])
        self.assertAlmostEqual(np.linalg.det(rotation), 1.)
        np.testing.assert_allclose(rotation @ [1, 0, 0], [.6, 0, -.8])
        # Compare all eight labeled corners with the actual Phase 4 mesh check.
        local = np.array(list(product(*zip(low, high))))
        world = converted["position"] + local @ rotation.T
        np.testing.assert_allclose(world, list(_corners(box)), atol=1e-12)

    @unittest.skipUnless(os.environ.get("VP3_INTEROP_CLOUD"), "Set VP3_INTEROP_CLOUD for JS parity")
    def test_cloud_axes_match_independent_reference(self):
        boxes = [self.desk(), dict(self.desk(), bounds=[[-.92, -.35, -.16], [.3, .16, .45]],
                                  rotation=[[0, 0, 1], [1, 0, 0], [0, 1, 0]])]
        program = """
            import {readFileSync} from 'node:fs';
            import {strict as assert} from 'node:assert';
            import {usdToDdd} from './modules/ddd-studio-axes-v1.js';
            const results = JSON.parse(readFileSync(0, 'utf8')).map(box => {
              const result = usdToDdd(box);
              assert.throws(() => usdToDdd(result));
              return result;
            });
            console.log(JSON.stringify(results));
        """
        self.assertEqual(cloud(program, boxes), [ddd_box(box) for box in boxes])

    @unittest.skipUnless(os.environ.get("VP3_INTEROP_CLOUD"), "Set VP3_INTEROP_CLOUD for JS parity")
    def test_cloud_projects_independent_grid(self):
        # This checks the whole plane. Furniture exclusions belong to routing.
        grid = list(product(np.linspace(-2.85, 2.85, 23), np.linspace(-2.10, 2.10, 17)))
        program = """
            import {readFileSync} from 'node:fs';
            import {calibrateFloor} from './modules/ddd-studio-floor-v1.js';
            const {spec, pixels} = JSON.parse(readFileSync(0, 'utf8'));
            const fit = calibrateFloor(spec);
            console.log(JSON.stringify([fit.maxErrorM, pixels.map(p => fit.project(p))]));
        """
        for mirror in (False, True):
            with self.subTest(mirror=mirror):
                pixels = [pixel(x, z, mirror) for x, z in grid]
                held, positions = cloud(program, {"spec": floor(mirror), "pixels": pixels})
                self.assertTrue(0 < held < .01)
                worst = max(dist(a, b) for a, b in zip(grid, positions, strict=True))
                self.assertLess(worst, .01)

    def test_forward_camera_and_horizontal_mirror(self):
        spec, mirror = floor(), floor(True)
        self.assertFalse(spec["mirrored"])
        self.assertTrue(mirror["mirrored"])
        np.testing.assert_allclose(pixel(-.09, .28), [481.5, 353.5])
        self.assertGreater(pixel(.5, 0)[0], pixel(0, 0)[0])
        self.assertGreater(pixel(0, .5)[1], pixel(0, 0)[1])
        a, b, c, d = [p["pixel"] for p in spec["corners"]]
        self.assertGreater(dist(a, b), 1.8 * dist(c, d))
        self.assertGreater(abs(a[1] - b[1]), 20)
        for key in ("corners", "checks"):
            for p, m in zip(spec[key], mirror[key], strict=True):
                u, v = p["pixel"]
                self.assertEqual(m, {**p, "pixel": [959 - u, v]})
        spec["K"][0][0] = 0
        self.assertEqual(floor()["K"][0][0], 572.)


def sample(capture, lag, actual=(0., 0.), frozen=False, required=False):
    return {"capturedMs": capture, "displayedMs": capture + lag, "expected": (0., 0.),
            "actual": actual, "frozen": frozen, "shouldFreeze": required}


class Metrics(unittest.TestCase):
    def test_known_motion_and_two_stops(self):
        frames = [sample(0, 10), sample(40, 12, frozen=True, required=True),
                  sample(80, 15, frozen=True, required=True),
                  sample(120, 12, (.03, .04)), sample(160, 10, (.03, .04), True, True)]
        report = evaluate([.011, .007], frames)
        self.assertEqual(report, {"maxFloorErrorM": .011, "maxRootErrorM": .05,
                                  "meanRootErrorM": .02, "updateHz": 25.,
                                  "meanLagMs": 11.8, "maxLagMs": 15, "maxStopDelayMs": 12,
                                  "frozenMs": 80, "unsafeFrames": 0, "frames": 5})

    def test_late_false_and_missing_stops(self):
        frames = [sample(0, 5), sample(40, 5, required=True),
                  sample(80, 5, (.1, 0), True, True), sample(120, 5, (.1, 0), True, True)]
        report = evaluate([.01], frames)
        self.assertEqual(report["maxStopDelayMs"], 85)
        self.assertEqual(report["unsafeFrames"], 2)
        self.assertIsNone(evaluate([.01], frames[:-1])["maxStopDelayMs"])
        self.assertIsNone(evaluate([.01], frames[:2] + [sample(80, 10)])["maxStopDelayMs"])
        self.assertIsNone(evaluate([.01], [sample(0, 5), sample(40, 5)])["maxStopDelayMs"])

    def test_bad_evidence_is_not_a_perfect_score(self):
        frames = [sample(0, 5), sample(40, 5)]
        for errors in ([], [-.1], [float("inf")], [float("nan")], [True]):
            with self.assertRaises(ValueError):
                evaluate(errors, frames)
        for bad in ([], frames[:1], frames[::-1], [frames[0], frames[0]],
                    [frames[0], sample(4, 0)], [frames[0], sample(40, -1)],
                    [frames[0], sample(40, 12, (0, float("nan")))],
                    [frames[0], sample(40, 12, frozen=1)]):
            with self.assertRaises(ValueError):
                evaluate([0.], bad)


if __name__ == "__main__":
    unittest.main()
