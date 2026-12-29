"""Independent camera and geometry checks with new pixels and no Studio scene."""
from copy import deepcopy
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import studio04_fit as solver


def sample(posed=True):
    # An independent small calibration scene, intentionally different from
    # the reference capture. A rectangular wood slab has no equipment on it.
    points = [[-.45, 0, -.45], [.45, 0, -.45], [.45, 0, .45], [-.45, 0, .45]]
    colors = [[255, 0, 0], [0, 255, 0], [0, 0, 255], [255, 0, 255]]
    k = np.array([[370., 0, 319.5], [0, 370., 239.5], [0, 0, 1.]])
    capture = {"K": k.tolist(), "width": 640, "height": 480,
               "frames": [], "reference": {"points": points, "rgb": colors}}
    images = []
    for index, cx in enumerate([-1.4, -.4, .9, 1.7]):
        image = np.zeros((480, 640, 3), np.uint8)
        origin = np.array([cx, 1.7, 2.3])
        f = np.array([0, .3, -.35])-origin
        f /= np.linalg.norm(f)
        r = np.cross(f, [0., 1., 0.])
        r /= np.linalg.norm(r)
        pose = np.eye(4)
        pose[:3, :3] = np.stack([r, np.cross(f, r), f])
        pose[:3, 3] = -pose[:3, :3] @ origin
        frame = {"image": f"{index:03d}.png"}
        if posed:
            frame["pose"] = pose.tolist()
        capture["frames"].append(frame)

        def polygon(xyz, color):
            xyw = (np.array(xyz) @ pose[:3, :3].T+pose[:3, 3]) @ k.T
            uv = np.rint(xyw[:, :2]/xyw[:, 2:]*16).astype("i")
            cv2.fillConvexPoly(image, uv, color, shift=4)

        for point, rgb in zip(points, colors):
            disk = [point+.065*np.array([np.cos(t), 0., np.sin(t)])
                    for t in np.linspace(0, 2*np.pi, 80)]
            polygon(disk, rgb[::-1])
        a, b, y, z, d = -.7, .8, .92, -1.35, .59
        polygon([[a, y, z], [b, y, z], [b, y, z+d], [a, y, z+d]], (71, 122, 190))
        polygon([[a, y, z+d], [b, y, z+d], [b, y-.075, z+d],
                 [a, y-.075, z+d]], (46, 79, 124))
        images.append(image)
    return capture, images


def chair_view(i, origin, parts):
    """Render independent cuboid silhouettes viewed from an arbitrary position."""
    k = np.array([[450., 0, 319.5], [0, 450., 239.5], [0, 0, 1.]])
    front = np.array([0., .7, .1])-origin
    front /= np.linalg.norm(front)
    right = np.cross(front, [0., 1., 0.])
    right /= np.linalg.norm(right)
    pose = np.eye(4)
    pose[:3, :3] = [right, np.cross(front, right), front]
    pose[:3, 3] = -pose[:3, :3] @ origin
    image = np.zeros((480, 640, 3), np.uint8)
    for p in sorted(parts, key=lambda p: front @ p["center"], reverse=True):
        local = np.array(list(product([-.5, .5], repeat=3)))*p["size"]
        rotation = cv2.Rodrigues(np.array([0., np.radians(p["yaw"]), 0.]))[0]
        corners = local @ rotation.T+p["center"]
        pixels = cv2.projectPoints(corners, pose[:3, :3], pose[:3, 3], k, None)[0]
        uv = np.rint(pixels*64).astype("i")
        cv2.fillConvexPoly(image, cv2.convexHull(uv), p.get("bgr", (115, 123, 50)), shift=6)
    return solver.View(i, image, k, pose)


class FitTest(unittest.TestCase):
    def test_unposed_pixels_recover_fresh_camera_positions(self):
        manifest, images = sample(False)
        answer = solver.fit_data(manifest, images, "refine")
        for pose, truth in zip(answer["poses"], sample()[0]["frames"]):
            self.assertIsNotNone(pose)
            a, b = map(np.array, [pose, truth["pose"]])
            np.testing.assert_array_equal(a, np.round(a, 9))
            self.assertLess(np.linalg.norm(a[:3, :3].T @ a[:3, 3] - b[:3, :3].T @ b[:3, 3]), .04)

    def test_rotated_spoke_bounds_in_parent_axes(self):
        # A 45-degree diagonal inside a 90-degree parent has equal X/Z span.
        spoke = solver._box([.8, .15, -.5], [.25, .05, .04], 45.)
        result = solver._item("chair", [spoke], [2, 3], 90.)
        span = (.25+.04)/np.sqrt(2.)
        np.testing.assert_allclose(result["size"], [span, .05, span], atol=1e-6)
        np.testing.assert_allclose(result["center"], spoke["center"], atol=1e-6)

    def test_lean_improves_independent_side_view(self):
        # The observation is an inclined backrest made of 13 slices.
        # The model sees only four oblique RGB views plus an upright seed.
        seat = solver._box([0, .46, 0], [.56, .08, .51])
        upright = [seat, solver._box([0, .82, .36], [.48, .64, .08])]
        truth = [seat]
        for i in range(13):
            t = (i+.5)/13
            truth.append(solver._box([0., .5+.64*t, .235+.125*t], [.48, .64/13, .08]))
        bearings = [(-1.8, 1.15, -1.6), (1.9, 1.55, -1.2),
                    (-1.6, 1.40, 1.8), (1.7, 1.05, 1.45)]
        views = [chair_view(i, pos, truth) for i, pos in enumerate(bearings)]
        fit = solver._refine_cloth(views, upright, 0.)
        self.assertEqual(solver._refine_cloth(views[:2], upright, 0.), upright)
        # This camera is never passed into the refinement.
        def mask(parts):
            return chair_view(4, (2.2, .84, 0.), parts).image[:, :, 1] > 0
        expected = mask(truth)

        def overlap(parts):
            pixels = mask(parts)
            return (pixels & expected).sum()/(pixels | expected).sum()

        self.assertGreater(overlap(fit), .85)
        self.assertGreater(overlap(fit), overlap(upright)+.15)
        self.assertEqual(solver._back_brace(views, seat, 1.14, 0., 4), [])

    def test_caster_triangulation_and_inclined_spokes(self):
        # Four wheels and eight viewing directions, with approximate seeds.
        scene, seeds, actual = [], [], []
        for yaw in range(24, 360, 90):
            vector = np.array([np.cos(np.radians(yaw)), -np.sin(np.radians(yaw))])
            x, z = vector*.27
            actual.append([x, .032, z])
            seeds.append((vector*.281, .13, .072))
            scene.append(dict(solver._box(actual[-1], [.064]*3), bgr=(102, 83, 68)))
            for t in np.linspace(.05, .95, 10):
                # End the strut at the wheel crown, without penetrating it.
                piece = solver._box([x*t, .16-.08*t, z*t], [.027, .04, .038], yaw)
                scene.append(dict(piece, bgr=(120, 107, 96)))
        views = [chair_view(i, (1.7*np.sin(a), 1.15, 1.7*np.cos(a)), scene)
                 for i, a in enumerate(np.arange(8)*np.pi/4)]
        fit = solver._caster_boxes(views, seeds, np.zeros(2), .51, .42, 0.)
        wheels = [p for p in fit if p["center"][1] < .05]
        self.assertEqual(len(wheels), len(actual))
        for point in actual:
            # Overlapping spokes hide the top of the wheels, biasing image
            # centroids down. Check horizontal localization separately.
            delta = np.array([p["center"] for p in wheels])-point
            distance = np.linalg.norm(delta[:, [0, 2]], axis=1)
            self.assertLess(distance.min(), .01)
            self.assertLess(abs(delta[distance.argmin(), 1]), point[1]/2)
        near, far = [], []
        for part in fit:
            x, y, z = part["center"]
            if np.hypot(x, z) < .07:
                near.append(y)
            elif .19 < np.hypot(x, z) < .25:
                far.append(y)
        self.assertGreater(min(near), max(far)+.025)

    def test_measured_slab_and_no_inferred_hidden_displays(self):
        for posed in (True, False):
            manifest, images = sample(posed)
            for profile in ("simple", "refine", "hints"):
                with self.subTest(posed=posed, method=profile):
                    result = solver.fit_data(manifest, images, profile)
                    if posed:
                        self.assertEqual(result["poses"], [f["pose"] for f in manifest["frames"]])
                    self.assertEqual(result["shell"], [None]*3)
                    self.assertEqual([p["id"] for p in result["objects"]], ["desk"])
                    desk = result["objects"][0]
                    np.testing.assert_allclose(desk["size"], [1.5, .075, .59], atol=.055)
                    self.assertEqual(len(desk["parts"]), 1)
                    self.assertIn("monitorRight", result["unknown"])
                    self.assertIn("monitorLeft", result["unknown"])
                    self.assertTrue(len(desk["views"]) >= 2)
                    json.dumps(result, allow_nan=False)

    def test_unobserved_degraded_and_ambiguous_inputs(self):
        manifest, images = sample(False)
        for image in images:
            image[:] = 255
        result = solver.fit_data(manifest, images, "hints")
        self.assertFalse(result["objects"])
        self.assertEqual(result["poses"], [None]*len(images))
        self.assertEqual(result["shell"], [None]*3)
        manifest, images = sample(False)
        for image in images:
            cv2.circle(image, (120, 10), 5, (0, 0, 255), -1)
        self.assertFalse(solver.fit_data(manifest, images, "refine")["objects"])

    def test_no_mirrored_mixed_or_unknown_profile(self):
        manifest, images = sample()
        for f in manifest["frames"]:
            f["pose"][0] = [-n for n in f["pose"][0]]
        self.assertFalse(solver.fit_data(manifest, images, "simple")["objects"])
        del manifest["frames"][0]["pose"]
        self.assertRaises(ValueError, solver.fit_data, manifest, images, "simple")
        self.assertRaises(ValueError, solver.fit_data, manifest, images, "unreviewed")

    def test_no_io_or_ambient_results_in_worker(self):
        manifest, images = sample(False)
        original = deepcopy(manifest)
        with patch("builtins.open", side_effect=AssertionError), patch.object(cv2, "imread", side_effect=AssertionError):
            first = solver.fit_data(manifest, images, "refine")
            empty = solver.fit_data(manifest, [np.zeros_like(im) for im in images], "refine")
            second = solver.fit_data(manifest, images, "refine")
        self.assertEqual(first, second)
        self.assertEqual(manifest, original)
        self.assertFalse(empty["objects"])

    def test_no_path_escape_or_unapproved_filename(self):
        manifest, _ = sample()
        with tempfile.TemporaryDirectory() as d:
            manifest["frames"][0]["image"] = "../007.png"
            (Path(d)/"capture.json").write_text(json.dumps(manifest))
            self.assertRaises(ValueError, solver.fit, Path(d), "simple")


if __name__ == "__main__":
    unittest.main()
