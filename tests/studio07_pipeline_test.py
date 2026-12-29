"""Take real synthetic Phase 5 receipts through Phase 6 motion and Phase 7 answers."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import studio05_lab as scan
from studio07_lab import Client, R1, REFUSED
from scripts.studio06_trial import CASES, payload, score


class StudioPipeline(unittest.TestCase):
    def test_unchanged_protected_head_after_motion_and_answers(self):
        cloud = Path(os.environ["VP3_INTEROP_CLOUD"]).resolve()
        snapshots = []
        reopen = scan.reopen

        def retain_local_handle(control):
            nonlocal active
            active = reopen(control)
            return active

        def check_after_restart(raw, index):
            # Hold the test's local lease only inside this restart. Never
            # pass that lease, the record or a grant to Node or Chromium.
            rooms, access = active
            room = rooms.read(access)
            self.assertEqual(index, 1)
            self.assertEqual(scan.digest(raw), R1)
            self.assertEqual(raw, scan.encode(room["layout"]))
            host = Client((rooms, access, room))
            before = host.ask(host.permit("original")).result
            self.assertEqual(before.answer, "The DDD sample has two monitors.")
            self.assertIs(host.ask(host.permit("visible")).result, REFUSED)
            metrics = score(payload(json.loads(raw)), cloud)
            self.assertEqual(set(metrics["routes"]), set(CASES))
            answer = host.ask(host.permit("change")).result
            self.assertEqual((answer.status, answer.source), ("answered", "Saved design · R0 → R1"))
            self.assertIn("+21.9376 cm on X", answer.answer)
            self.assertEqual(host.reads, 0)
            self.assertEqual(rooms.read(access)["head"], room["head"])
            snapshots.append((before, answer))

        for via in ("direct", "relay"):
            active = None
            with TemporaryDirectory(prefix="studio07-pipeline-") as root, \
                    patch.object(scan, "reopen", retain_local_handle):
                _, summary = scan.run(cloud, Path(root), via, inspect_reopened=check_after_restart)
                self.assertEqual(summary["receipt"], "saved_protected")
                self.assertEqual(summary["maskedFrames"], 15)
                self.assertTrue(summary["purgedBuffers"])
                self.assertEqual(summary["reopened"], 2)
            active = None
        self.assertEqual(len(snapshots), 4)
        self.assertEqual(len(set(snapshots)), 1)


if __name__ == "__main__":
    unittest.main()
