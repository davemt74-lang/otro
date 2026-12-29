"""Lifecycle, cross-phase revocation and protected edit fault injection."""
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from private_channel_r7 import certificates
from room_layout_r7 import asset_file
from room_recovery_r7 import ACTIONS
from studio04_protected_test import OWNER, interrupt
import studio05_lab as lab
from app.services import studio05_scan as api, private_store as store
from app.services.private_access_r7 import Locked


class Lifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = asset_file().read_bytes()
        cls.samples = lab.inputs(cls.base)
        cls.frames = []
        for uri in cls.samples:
            im = lab.cv2.imdecode(lab.np.frombuffer(lab.b64decode(uri.split(",")[1]), lab.np.uint8),1)
            im[:24,:48] = im[:24,-48:] = 0
            cls.frames.append(lab.png(im))
        root = TemporaryDirectory()
        cls.addClassCleanup(root.cleanup)
        (cls.home, cls.h), (cls.phone, cls.p), _ = certificates(Path(root.name))

    def setUp(self):
        self.scope = api.Scope("owner", "me", "phone", "home", "office", "studio", "a"*64,
                               ("vault",1,1), self.p, self.h, 1, "pc")
        self.active = self.scope
        self.now = [0., 1000.]

    def clock(self, t):
        self.now[:] = [t,1000+t]

    def begin(self, **kwargs):
        args = dict(approved=True, released=True, clocks=lambda: tuple(self.now))
        scan = api.Scan(self.scope, lambda: self.active, **(args | kwargs))
        self.addCleanup(scan.cancel)
        return scan

    def staged(self, scan):
        raw = [bytearray(x) for x in self.frames]
        binding = scan.handoff(raw, approved=True)
        params = dict(home=self.home,phone=self.phone,via="direct")
        token = scan.send(binding, raw, **params)
        return raw, token

    def seal(self, scan, detached=False, seconds=120):
        raw, token = self.staged(scan)
        scan.seal(token, process=True, continue_locally=detached, seconds=seconds)
        self.assertFalse(any(any(x) for x in raw))
        return scan._payload

    def test_explicit_authority_separate_from_existing_purposes(self):
        for name in ("camera.preview","pair","mirror","camera.share","pose.track","scene.report"):
            self.active = replace(self.scope,purpose=name)
            self.assertRaises(Locked, api.Scan, self.active, lambda:self.active, approved=True,released=True)
        self.active = self.scope
        for kw in (dict(seconds=301),dict(seconds=True),dict(seconds=0),dict(released=False),
                   dict(approved=1),dict(approved=False)):
            self.assertRaises(Locked, self.begin, **kw)

    def test_identity_and_route_change_cannot_reactivate(self):
        for key in vars(self.scope):
            self.active = self.scope
            scan = self.begin()
            self.active = replace(self.scope, **{key:{"writer":("vault",1,2),"epoch":2}.get(key,"changed")})
            self.assertFalse(scan.valid("capture"))
            self.active = self.scope
            self.assertRaises(Locked,scan.viewer)
        for change in ({"writer":("vault",True,1.)},{"epoch":True}):
            self.active = self.scope
            scan = self.begin()
            self.active = replace(self.scope,**change)
            self.assertFalse(scan.valid("capture"))

    def test_no_expiry_renewal_after_sleep_or_clock_reversal(self):
        for late in (300,301):
            self.clock(0)
            scan = self.begin()
            ticket = scan.viewer()
            self.clock(299)
            self.assertEqual(ticket,scan.viewer())
            self.now[1] = 1000 + late
            self.assertRaises(Locked,scan.viewer)
            self.clock(299)
            self.assertFalse(scan.valid("capture"))
        self.clock(0)
        scan = self.begin()
        self.clock(299)
        self.assertTrue(scan.valid("capture"))
        self.now[0] = 298.999
        self.assertFalse(scan.valid("capture"))

    def test_slow_authority_check_does_not_extend_grant(self):
        scan = self.begin()
        self.clock(299)
        def slow():
            self.clock(300)
            return self.active
        scan._current = slow
        self.assertRaises(Locked,scan.viewer)

    def test_unmasked_reordered_extra_or_incomplete_refused_before_wire(self):
        for case in ("unmasked","order","missing","trailing","wrong"):
            scan = self.begin()
            raw = [bytearray(x) for x in self.frames]
            if case=="unmasked":
                raw[0]=bytearray(lab.b64decode(self.samples[0].split(",")[1]))
            if case=="order":
                raw.reverse()
            if case=="missing":
                raw.pop()
            if case=="trailing":
                raw[-1]+=b"synthetic"
            with patch.object(api,"Receiver") as channel:
                self.assertRaises(Locked,scan.handoff,raw,approved=case!="wrong")
                channel.assert_not_called()
            self.assertFalse(any(any(frame) for frame in raw))

    def test_source_restart_requires_retake(self):
        scan = self.begin()
        raw = [bytearray(x) for x in self.frames]
        bind = scan.handoff(raw, approved=True)
        self.assertRaises(Locked,scan.send,bind,self.frames,home=self.home,phone=self.phone,via="relay")
        self.assertFalse(scan.valid("transfer"))
        self.assertFalse(any(any(frame) for frame in raw))

    def test_revoked_after_transfer_both_copies_erased(self):
        scan = self.begin()
        raw, token = self.staged(scan)
        buffered = tuple(scan._receiver._frames)
        self.active = None
        self.assertRaises(Locked,scan.seal,token,process=True,continue_locally=True,seconds=90)
        self.assertFalse(any(any(frame) for frame in raw+list(buffered)))

    def test_implicit_continuation_denied_and_job_deadline_separate(self):
        for detached in (False,True):
            self.clock(0)
            scan = self.begin()
            self.clock(299)
            payload = self.seal(scan, detached, seconds=7)
            self.clock(300)
            self.assertEqual(scan.valid("local"),detached)
            self.assertRaises(Locked,scan.viewer)
            self.clock(301)
            self.assertEqual(scan.valid("local"),detached)
            self.clock(306)
            self.assertFalse(scan.valid("local"))
            self.assertFalse(any(any(frame) for frame in payload))

    def test_close_cancels_unapproved_and_independent_revoke_stops_authorized_job(self):
        for detached in (False,True):
            self.active = self.scope
            scan = self.begin()
            payload = self.seal(scan,detached)
            scan.close_viewer()
            self.assertEqual(scan.valid("local"),detached)
            self.active = None
            self.assertTrue(scan._stop.wait(2))
            self.assertFalse(scan.valid("local"))
            self.assertFalse(any(any(frame) for frame in payload))

    def test_missing_model_retires_sealed_images_without_replay(self):
        scan = self.begin()
        raw = self.seal(scan)
        with patch.object(api,"toolchain",side_effect=OSError):
            self.assertRaises(Locked,scan.reconstruct)
        self.assertFalse(any(any(x) for x in raw))
        self.assertFalse(scan.valid("local"))

    def test_late_completion_cannot_reopen_closed_preview(self):
        scan = self.begin()
        self.seal(scan)
        scan._phase = "fitting"
        self.clock(301)
        self.assertRaises(Locked,scan._complete,self.fit())
        self.assertIsNone(scan._candidate)
        self.assertFalse(scan.valid("ready"))

    def fit(self):
        # Lifecycle fault injection exercises completion, independently of the
        # real Blender + JS + TLS comparison in scripts/studio05_trial.py.
        r0 = lab.studio_layout(self.base)
        result = dict(objects=[], poses=[lab.np.eye(4).tolist()]*15, unknown=[],
                      shell=[6.,2.8,4.5],shellCenter=[-.63,1.398,-.55])
        for name in ("desk","chair","coffeeTable","monitorLeft","monitorRight"):
            xyz = r0["objects"][name]["world"]["xyzUm"]
            center = [(a/1e6-b) for a,b in zip(xyz,api.BOARD_M)]
            if name=="desk":
                center[0]+=.2
            result["objects"].append(dict(id=name,views=[0,1],center=center,size=[.3,.3,.3],yaw=0))
        return result

    def with_store(self, seconds=300):
        stack = ExitStack()
        self.addCleanup(stack.close)
        control = stack.enter_context(lab.disposable_store(Path(stack.enter_context(TemporaryDirectory()))))
        rooms, access = lab.reopen(control)
        r0 = rooms.save(access,operation="baseline",base=self.base,layout=lab.studio_layout(self.base),parent=None)
        self.active = self.scope = replace(self.scope,account=OWNER.account, profile=OWNER.profile,
            owner_device=OWNER.device,room=rooms.record(access),writer=access.writer,revision=r0["head"])
        scan = self.begin()
        self.assertNotIn(scan._token,scan.operation)
        self.seal(scan,True)
        scan._phase = "fitting"
        scan._complete(self.fit())
        rooms._clock = lambda: self.now[0]
        grant = rooms.open(OWNER,site="office",actions=ACTIONS,owner_confirmed=True,seconds=seconds)
        self.assertRaises(store.Refused,scan.review,rooms,access,owner=True)
        self.assertRaises(Locked,scan.review,rooms,grant,owner=False)
        fit,sha = scan.review(rooms,grant,owner=True,seconds=60)
        self.assertNotIn("poses",fit)
        return control, rooms, grant, scan, sha

    def test_shorter_r7_lease_expires_first(self):
        _, _, _, scan, _ = self.with_store(seconds=1)
        self.clock(.999)
        self.assertTrue(scan.valid("review"))
        self.clock(1)
        self.assertFalse(scan.valid("review"))
        self.assertIsNone(scan._candidate)

    def test_idle_preview_dies_on_owner_close(self):
        _, rooms, access, scan, _ = self.with_store()
        rooms.close(access)
        self.assertTrue(scan._stop.wait(2))
        self.assertFalse(scan.valid("review"))
        self.assertIsNone(scan._candidate)

    def test_separate_retention_and_expiring_review(self):
        _, rooms, access, scan, sha = self.with_store()
        for kw in (dict(approved=False,expected=sha),dict(approved=True,expected="wrong")):
            self.assertRaises(Locked,scan.keep,rooms,access,**kw)
        self.clock(60)
        self.assertRaises(Locked,scan.keep,rooms,access,expected=sha,approved=True)
        self.assertEqual(rooms.read(access)["index"],0)
        self.assertIsNone(scan._candidate)

    def test_concurrent_editor_preserves_newer_head(self):
        _, rooms, access, scan, sha = self.with_store()
        changed = rooms.save(access,operation="ownerChange",parent=self.scope.revision,
                             layout=lab.studio_layout(self.base,shift_um=100000))
        self.assertRaises(Locked,scan.keep,rooms,access,expected=sha,approved=True)
        self.assertEqual(rooms.read(access)["head"],changed["head"])

    def test_lost_receipt_has_one_authorized_edit_after_reconcile(self):
        control,rooms,access,scan,sha = self.with_store()
        with interrupt("after_witness"):
            result = scan.keep(rooms,access,approved=True,expected=sha)
        self.assertEqual(result,dict(operation=scan.operation,status="pending"))
        self.assertRaises(store.Unavailable,rooms.read,access)
        rooms.reset()
        rooms,access = lab.reopen(control)
        self.assertFalse(rooms.store.reconcile()["pending"])
        receipt = rooms.receipt(access,operation=scan.operation)
        self.assertEqual(receipt["status"],"saved_protected")
        self.assertEqual(rooms.read(access)["index"],1)
        self.assertRaises(Locked,scan.keep,rooms,access,approved=True,expected=sha)
        self.assertEqual(rooms.store.status()["sequence"],2)

    def test_crash_before_commit_preserves_baseline_and_allows_explicit_abandon(self):
        control,rooms,access,scan,sha = self.with_store()
        with interrupt("intent"):
            result = scan.keep(rooms,access,approved=True,expected=sha)
        self.assertEqual(result,dict(operation=scan.operation,status="pending"))
        rooms.reset()
        rooms,access = lab.reopen(control)
        self.assertRaises(store.Refused,rooms.store.reconcile)
        token = rooms.pending_edit(access)
        self.assertIsInstance(token,str)
        self.assertTrue(rooms.abandon_edit(access,token))
        self.assertEqual(rooms.read(access)["head"],self.scope.revision)
        self.assertRaises(store.Refused,rooms.receipt,access,operation=scan.operation)
        self.assertRaises(Locked,scan.keep,rooms,access,approved=True,expected=sha)

    def test_durable_deletion_blocks_cached_acceptance(self):
        control,rooms,access,scan,sha = self.with_store()
        deleted = rooms.delete(access,operation="withdraw",parent=self.scope.revision)
        self.assertTrue(deleted["deleted"])
        self.assertRaises(store.Refused,scan.keep,rooms,access,approved=True,expected=sha)
        rooms.reset()
        rooms,access = lab.reopen(control)
        self.assertRaises(store.Refused,rooms.read,access)
        self.assertRaises(store.Refused,rooms.receipt,access,operation=scan.operation)
        self.assertFalse(scan.valid("review"))

    def test_revoked_at_commit_never_accepts_a_suggestion(self):
        _, rooms, access, scan, sha = self.with_store()
        def revoke(event, _):
            if event=="before_witness":
                self.active=None
        with patch.object(store,"_boundary",revoke):
            with self.assertRaises((Locked,store.Refused,store.Unavailable)):
                scan.keep(rooms,access,approved=True,expected=sha)
        self.assertEqual(rooms.read(access)["index"],0)
        self.assertFalse(scan.valid("review"))


if __name__=="__main__":
    unittest.main()
