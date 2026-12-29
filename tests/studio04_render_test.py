"""Development-only checks. Never disclose a qualification seed to these tests."""
import json
from pathlib import Path
import random
import tempfile
import unittest

import cv2
import numpy as np

from room_layout_r7 import asset_file
import studio04_render as render


class EvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = asset_file().read_bytes()
        cls.origin = np.array([.63, .002, .55])

    def test_separate_photographs_and_masks(self):
        with tempfile.TemporaryDirectory() as d:
            case = Path(d) / "dev"
            scene = render._scene(self.base, self.origin)
            render._write_case(case, scene, self.origin, render._PUBLIC[2:3], False)
            rgb = cv2.imread(str(case / "inputs/000.png"))[:, :, ::-1]
            self.assertEqual(sorted(p.name for p in (case/"inputs").iterdir()), ["000.png", "capture.json"])
            meta = json.loads((case/"inputs/capture.json").read_bytes())
            self.assertEqual(set(meta), {"K", "height", "width", "reference", "frames"})
            self.assertEqual(set(meta["frames"][0]), {"image", "pose"})
            self.assertNotIn("desk", json.dumps(meta))
            pose = np.array(meta["frames"][0]["pose"])
            with np.load(case / "private/000.npz", allow_pickle=False) as masks:
                for corner, color in zip(render.SQUARE["points"], render.SQUARE["rgb"]):
                    p = render.K @ (pose[:3] @ np.r_[corner, 1])
                    y, x = np.where((rgb == color).all(axis=2))
                    self.assertGreater(len(x), 50)
                    np.testing.assert_allclose(p[:2]/p[2], [x.mean(), y.mean()], atol=1.)
                    pixels = np.stack((x, y, np.ones(len(y)))) * masks["depth"][y, x]
                    world = pose[:3, :3].T @ (np.linalg.solve(render.K, pixels) - pose[:3, 3:])
                    np.testing.assert_allclose(world[1], 0., atol=1e-6)
                desk = scene[0]["desk"]["index"]
                seen = masks["labels"] == desk
                self.assertGreater(int(seen.sum()), 1000)
                self.assertTrue(np.all(masks["desk"][seen]))
                self.assertGreater(masks["desk"].sum(), seen.sum())
            self.assertRaises(ValueError, render.generate, asset_file(), Path(d), seed=16)

    def test_hidden_cover_blocks_pixels_without_removing_the_reference(self):
        scene = render._scene(self.base, self.origin, hidden=True)
        a, b = render._PUBLIC[2]
        _, data = render._frame(scene, render._look(a-self.origin, b-self.origin))
        self.assertGreater(data["monitorRight"].sum(), 1000)
        self.assertFalse((data["labels"] == scene[0]["monitorRight"]["index"]).any())
        self.assertTrue((data["labels"] == scene[0]["monitorLeft"]["index"]).any())
        self.assertNotIn("avatar", scene[0])

    def test_holdout_separation_and_duplicate_free_generation(self):
        for seed in range(48):
            views = render._views(random.Random(seed), self.origin)
            forward = np.array([render._look(a-self.origin, b-self.origin)[2, :3] for a, b in views])
            for i in range(len(render._PUBLIC), len(views)):
                self.assertLess(np.max(forward[:i] @ forward[i]), np.cos(np.deg2rad(8)))

    def test_tampered_base_is_rejected_before_decoding(self):
        self.assertRaises(ValueError, render._scene, self.base[:-1], self.origin)


if __name__ == "__main__":
    unittest.main()
