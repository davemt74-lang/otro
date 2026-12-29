"""Exercise the real isolated, synthetic-only worker and the disposable R7 service."""
from dataclasses import replace
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from private_store_r7 import fixture, turn
from room_layout_r7 import asset_file
from app.services import studio04_jobs as jobs, studio04_worker as worker
from app.services.studio04_worker import Halt, capture, encode, parse
import studio04_render as render


class Isolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.root = Path(cls.directory.name).resolve()
        origin = render.np.array([.63, .002, .55])
        render._write_case(cls.root/"case", render._scene(asset_file().read_bytes(), origin),
                           origin, render._PUBLIC[:4], False)
        cls.source = cls.root/"case/inputs"
        cls.files = capture(cls.source, False)
        cls.ctx = jobs.context_for(cls.files, revision="original")

    def test_input_projection_no_answers_or_metadata(self):
        posed = capture(self.source, True)
        self.assertNotEqual(jobs.fingerprint(self.files), jobs.fingerprint(posed))
        self.assertEqual(set(self.files), {"000.png", "001.png", "002.png", "003.png", "capture.json"})
        frames = parse(self.files["capture.json"])["frames"]
        self.assertTrue(all(set(f) == {"image"} for f in frames))
        self.assertTrue(all("pose" in f for f in parse(posed["capture.json"])["frames"]))
        for p in self.files:
            if p.endswith(".png"):
                self.assertEqual(self.files[p], posed[p])

    def test_bad_paths_duplicates_and_hidden_content(self):
        self.assertRaises(Halt, parse, b'{"x":1,"x":2}')
        with tempfile.TemporaryDirectory() as d:
            target = Path(d)
            for k, v in self.files.items():
                (target/k).write_bytes(v)
            manifest = parse(capture(self.source, True)["capture.json"])
            m = target/"capture.json"
            m.write_bytes(encode(dict(manifest, hint="secret")))
            self.assertRaises(Halt, capture, target, False)
            m.write_bytes(encode(manifest))
            img = target/"000.png"
            img.write_bytes(self.files["000.png"] + b"covert")
            self.assertRaises(Halt, capture, target, False)
            img.unlink()
            img.symlink_to(self.source/"000.png")
            self.assertRaises(Halt, capture, target, False)
            manifest["frames"][0]["image"] = "../private/h00.png"
            m.write_bytes(encode(manifest))
            self.assertRaises(Halt, capture, target, True)

    def test_revocation_and_all_binding_changes_invalidate_a_completed_candidate(self):
        current = [None]
        queue = jobs.JobQueue(lambda: current[0])
        self.addCleanup(queue.close)
        for key in vars(self.ctx):
            ctx = current[0] = replace(self.ctx, revision="fixture-" + key)
            token = queue.submit(ctx, self.files, "simple")
            self.assertEqual(queue.submit(ctx, self.files, "simple"), token)
            receipt, result, artifact = queue.receive(token)
            self.assertEqual(receipt["raw"], worker.digest(encode(result)))
            self.assertIsNone(artifact)
            value = True if key == "private_zone" else (2 if key == "privacy_epoch" else "changed")
            current[0] = replace(ctx, **{key: value})
            self.assertRaises(Halt, queue.receive, token)
            current[0] = ctx
            self.assertRaises(Halt, queue.receive, token)
            self.assertRaises(Halt, queue.submit, ctx, self.files, "simple")

    def test_lost_toolchain_invalidates_cached_preview_after_recovery(self):
        queue = jobs.JobQueue(lambda: self.ctx)
        self.addCleanup(queue.close)
        token = queue.submit(self.ctx, self.files, "simple")
        queue.receive(token)
        with patch.object(jobs, "toolchain", side_effect=OSError):
            self.assertRaises(Halt, queue.receive, token)
        self.assertRaises(Halt, queue.receive, token)
        self.assertRaises(Halt, queue.submit, self.ctx, self.files, "simple")

    def test_different_capture_same_labels_or_stale_revision_cannot_reuse(self):
        changed = dict(self.files, **{"000.png": self.files["002.png"]})
        altered = jobs.context_for(changed, revision=self.ctx.revision)
        revisions = (self.ctx, altered, replace(self.ctx, revision="moved20cm"),
                     replace(self.ctx, privacy_epoch=2, private_zone=True))
        self.assertEqual(len({jobs.identity(c, "simple") for c in revisions}), 4)
        q = jobs.JobQueue(lambda: self.ctx)
        self.addCleanup(q.close)
        self.assertRaises(Halt, q.submit, self.ctx, changed, "simple")
        self.assertRaises(Halt, q.submit, revisions[2], self.files, "simple")
        self.assertRaises(Halt, q.submit, self.ctx, self.files, "arbitrary")
        self.assertRaises(Halt, q.submit, revisions[3], self.files, "simple")

    def test_cancellation_while_paused_releases_dispatch(self):
        ready = threading.Event()
        queue = jobs.JobQueue(lambda: self.ctx, priority=lambda: True, progress=lambda _: ready.set())
        self.addCleanup(queue.close)
        ticket = queue.submit(self.ctx, self.files, "refine")
        self.assertTrue(ready.wait(2))
        queue.cancel(ticket)
        self.assertRaises(Halt, queue.receive, ticket)
        queue.close()

    def test_busy_controller_pauses_real_blender_and_preserves_receipt(self):
        signals, flags = [], set()
        boxes = [dict(id="desk", center=[.3, .4, -.8], size=[1.8, .8, .9], yaw=45)]
        request = {"boxes.json": encode(boxes)}
        service, _ = fixture(self.root/"private", "local")

        def state(value):
            signals.append(value)
            if value == "running":
                time.sleep(.35)
                flags.update(["heartbeat", "backup", "voice", "audio", "controls"])
            if value == "paused":
                receipt = service.save(**turn())
                self.assertEqual(service.save(**turn()), receipt)
                backup, _, _ = service.snapshot(now=int(time.time()))
                self.assertEqual(parse(backup["inventory.json"])["sequence"], 1)
                for key in tuple(flags):
                    self.assertTrue(service.status()["write_available"])
                    flags.remove(key)

        raw = worker.restricted("blender", request, busy=lambda: bool(flags), progress=state)
        self.assertEqual(signals, ["running", "paused", "resumed"])
        self.assertEqual(service.status()["sequence"], 1)
        self.assertEqual(jobs.verify_artifact(raw, boxes), worker.digest(raw["edit.glb"]))
        self.assertRaises(Halt, jobs.verify_artifact, raw, [dict(boxes[0], yaw=-45)])
        altered = dict(raw, **{"shapes.json": encode(dict(shapes=[], presets={"steel": 1}))})
        self.assertRaises(Halt, jobs.verify_artifact, altered, boxes)

    def test_missing_pin_or_isolation_never_starts_another_provider(self):
        with patch.object(worker, "DEFAULT_PINS", self.root/"absent"), \
                patch.object(worker.subprocess, "Popen") as start:
            self.assertRaises(FileNotFoundError, worker.restricted, "simple", self.files)
            self.assertRaises(FileNotFoundError, worker.restricted, "blender", {"boxes.json": b"[]"})
            self.assertFalse(start.called)
        with patch.object(worker, "_filter", side_effect=Halt("no_filter")), \
                patch.object(worker.subprocess, "Popen") as start:
            self.assertRaises(Halt, worker.restricted, "simple", self.files)
            self.assertFalse(start.called)
        self.assertRaises(Halt, worker.restricted, "remote", self.files)

    def test_independent_visual_and_physics_properties(self):
        results = jobs.material_review(["wood", "metal", "metal", "stone", "tile"],
                                       ["wood", "metal", "tile", "tile"])
        self.assertEqual([x["visual"] for x in results], ["wood", None, None, None, None])
        self.assertTrue(all(x["physics"] is None and x["collision"] is None for x in results))
        self.assertRaises(Halt, worker.geometry, dict(poses=[], objects=[], shell=[1]*3, unknown=[], route=[]), 0)

    def test_ineligible_upgrade_falls_back(self):
        def measured(iou):
            case = dict(grade=dict(status="passed", missing=[], extras=[], minIoU=iou,
                                   evidenceSha256="same"), elapsedMs=500)
            return dict(cases=dict.fromkeys(["base", "changed", "hidden"], case),
                        summary=dict(status="passed", planSha256="frozen"))

        previous = measured(.81)
        better = measured(.9)
        decide = lambda: jobs.eligibility(previous, better, "frozen", privacy_ok=True)
        self.assertEqual(decide(), "review")
        self.assertEqual(jobs.eligibility(previous, better, "frozen", privacy_ok=False), "retain")
        self.assertEqual(jobs.eligibility(previous, better, "new", privacy_ok=True), "retain")
        for iou in [.79, .80, .81, float("nan"), None]:
            better = measured(iou)
            self.assertEqual(decide(), "retain")
        better = measured(.9)
        better["cases"]["hidden"]["elapsedMs"] = 99999
        self.assertEqual(decide(), "retain")
        better = measured(.9)
        better["cases"]["changed"]["grade"]["missing"] = ["desk"]
        self.assertEqual(decide(), "retain")
        better = measured(.9)
        better["summary"]["status"] = "failed"
        self.assertEqual(decide(), "retain")


if __name__ == "__main__":
    unittest.main()
