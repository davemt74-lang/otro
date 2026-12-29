"""Private member loss, validated owner restore and process exits on disposable copies."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import base64
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from unittest import TestCase, main
from unittest.mock import patch

from private_store_r7 import fixture, turn, KEY, NOW
from app.services import private_store as s
from app.services.private_recovery_r7 import MemberRecovery
from app.services.private_checkpoints import CheckpointJob


def healthy(path, level, index):
    return path.name == "spare" and index in (0,1)


def worker(root):
    return MemberRecovery(s.PrivateStore(root/"control","owner",KEY),eligible=healthy)


def crash():
    rec=worker(Path(sys.argv[2]))
    def interrupt(point,n):
        if point==sys.argv[3]:
            os._exit(74)
    s._boundary=interrupt
    for _ in range(10):
        rec.step(limit=1)
    sys.exit(9)


class Recovery(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()

    def setup_store(self, root, level="protected", index=0):
        store,nodes=fixture(root,level)
        store.save(**turn())
        store.save(**turn(operation="edit",prior=1,data={"turn":"turn1","content":"new"}))
        store.save(**turn(operation="second",record="other",kind="memory"))
        store.save(**turn(operation="remove",record="other",kind="memory",delete=True,prior=1,files={},data={}))
        spare=root/"spare"
        spare.mkdir()
        rec=worker(root)
        rec.approve(spare,generation=1,index=index,owner_confirmed=True)
        return store,nodes,rec

    def complete(self,rec,job=None):
        for _ in range(12):
            view=rec.step(limit=1,job=job)
            if view["phase"]=="verified":
                self.assertEqual(view["confirmed_losses"],0)
                self.assertFalse(view["zero_loss_certified"])
                return view
        self.fail("recovery did not converge")

    def verify(self,store):
        value,receipt=store.read("msg1","me",now=NOW)
        self.assertEqual(value["data"]["content"],"new")
        self.assertEqual(base64.b64decode(value["files"]["attachment"]),b"document-55743")
        self.assertEqual(receipt["revision"],2)
        self.assertRaises(s.Refused,store.read,"other","me",now=NOW)

    def test_loss_and_real_process_death(self):
        for fault in ("rebuilt_batch","before_member_commit","after_member_commit","verified_cutover"):
            with self.subTest(fault=fault):
                root=self.root/fault
                store,nodes,rec=self.setup_store(root)
                nodes[1].rename(root/"offline")
                self.assertEqual(rec.step()["phase"],"degraded")
                self.verify(store)
                self.assertEqual(store.save(**turn(operation="next",prior=2))["status"],"pending")
                p=subprocess.run([sys.executable,"-B",__file__,"--crash",str(root),fault],timeout=45)
                self.assertEqual(p.returncode,74)
                self.assertTrue(worker(root).status()["writes_paused"])
                self.verify(worker(root).store)
                (root/"offline").rename(nodes[1])
                view=self.complete(worker(root))
                self.assertEqual(view["generation"],3)
                self.assertIsNone(view["rebuild_ms"])
                self.verify(worker(root).store)
                self.assertEqual(worker(root).step(),view)
                self.assertRaises(s.Refused,store.save,**turn(operation="next",prior=2))
                self.assertEqual(store.save(**turn(operation="next",prior=2,generation=3))["revision"],3)
                nodes[2].rename(root/"second-loss")
                self.assertEqual(worker(root).store.read("msg1","me",now=NOW)[1]["revision"],3)

    def test_pending_after_member_stage_reauthorizes_identical_payload_only(self):
        store,nodes,rec=self.setup_store(self.root)
        def lose(name,index):
            if name=="before_witness":
                nodes[1].rename(self.root/"offline")
        edit=turn(operation="pending",prior=2)
        with patch.object(s,"_boundary",side_effect=lose):
            self.assertEqual(store.save(**edit)["status"],"pending")
        view=self.complete(rec)
        self.assertEqual(view["pending"],1)
        proof=store.recovery_anchor()
        for path in (self.root/"spare",nodes[2]):
            data=store.recover_member(path,proof,trusted_sha256=s._digest(proof),now=NOW)
            self.assertEqual(data["msg1"]["data"]["content"],"new")
        self.assertRaises(s.Refused,store.save,**edit)
        current=edit|dict(generation=view["generation"])
        self.assertRaises(s.Refused,store.save,**(current|dict(files={})))
        self.verify(store)
        with ThreadPoolExecutor(3) as pool:
            replies=list(pool.map(lambda _:worker(self.root).store.save(**current),range(3)))
        self.assertEqual(replies,[replies[0]]*3)
        self.assertEqual(replies[0]["revision"],3)
        self.assertEqual(store.status()["sequence"],5)
        self.assertFalse(store.status()["pending"])
        self.assertEqual(store.read("msg1","me",now=NOW)[1],replies[0])

    def test_no_election_or_automatic_wipe(self):
        store,nodes,rec=self.setup_store(self.root)
        spare=self.root/"spare"
        nodes[1].rename(self.root/"offline")
        self.assertEqual(rec.step()["phase"],"degraded")
        self.assertRaises(s.Refused,MemberRecovery(store).step)
        with patch("shutil.disk_usage",return_value=shutil._ntuple_diskusage(500,500,0)):
            self.assertRaises(s.Refused,rec.step)
        self.verify(store)
        spare.rename(self.root/"swapped")
        spare.mkdir()
        (spare/"owner").write_bytes(b"keep")
        self.assertRaises(s.Unavailable,rec.step)
        self.assertEqual(list(spare.iterdir()),[spare/"owner"])
        self.assertRaises(s.Refused,store.fence,generation=2,expected_head=store.status()["head"])
        nodes[0].rename(self.root/"missing-authority")
        self.assertRaises(OSError,rec.step)
        self.assertEqual(store.save(**turn(operation="late",prior=2,generation=2))["status"],"pending")

    def test_ambiguous_media_stays_restricted(self):
        store,nodes,rec=self.setup_store(self.root)
        with s._open(nodes[1],write=True) as db:
            store._put(db,"cursor",s._json([0,"0"*64,None]),mutable=True)
        self.assertEqual(rec.step()["phase"],"restricted")
        self.assertRaises(s.Unavailable,store.read,"msg1","me",now=NOW)
        self.assertEqual(worker(self.root).step()["phase"],"restricted")
        self.assertEqual(store.status()["generation"],2)

    def test_maximum_requires_original_remote_receipt(self):
        store,nodes,rec=self.setup_store(self.root,"maximum",1)
        nodes[3].rename(self.root/"outage")
        self.assertEqual(rec.step()["phase"],"remote_wait")
        self.verify(store)
        self.assertEqual(store.save(**turn(operation="new",prior=2))["status"],"pending")
        (self.root/"outage").rename(nodes[3])
        view=self.complete(rec)
        self.assertEqual(view["generation"],2)
        self.assertEqual(store.save(**turn(operation="new",prior=2,generation=2))["revision"],3)

    def test_local_exact_point_only(self):
        for stale in (False,True):
            root=self.root/str(stale)
            store,nodes=fixture(root/"source","local")
            h,k=root/"history",root/"kit"
            h.mkdir()
            k.mkdir()
            # Rehearsal allows scratch folders on the same test volume.
            with s._open(nodes[0],write=True) as db:
                state=store._state(db)
                state["rehearsal"]=True
                store._put(db,"witness",s._json(state),mutable=True)
            store.save(**turn())
            store.save(**turn(operation="temp",record="discard"))
            store.save(**turn(operation="del",record="discard",delete=True,data={},prior=1,files={}))
            job=CheckpointJob(h,k,"owner",os.urandom(32),rehearsal=True)
            job.checkpoint(store,source=root/"source",initialize=True)
            if stale:
                store.save(**turn(operation="new",prior=1))
            nodes[1].rename(root/"missing")
            rec=MemberRecovery(store,eligible=healthy)
            self.assertEqual(rec.step()["phase"],"restricted")
            if stale:
                self.assertRaises(s.Refused,rec.preview,job)
                self.assertTrue(rec.status()["writes_paused"])
                continue
            preview=rec.preview(job)
            self.assertRaises(s.Refused,rec.accept_point,job,preview=preview,owner_confirmed=False)
            rec.accept_point(job,preview=preview,owner_confirmed=True)
            spare=root/"spare"
            spare.mkdir()
            rec.approve(spare,generation=2,index=0,owner_confirmed=True)
            self.complete(rec,job)
            self.assertEqual(store.read("msg1","me",now=NOW)[1]["revision"],1)
            self.assertRaises(s.Refused,store.read,"discard","me",now=NOW)

    def test_revocation_while_degraded_never_unblocks_writes(self):
        store,nodes,rec=self.setup_store(self.root)
        nodes[1].rename(self.root/"gone")
        rec.step()
        rec.step(limit=1)
        store.fence(generation=2,revoke="me")
        self.assertTrue(store.status()["read_only"])
        self.assertRaises(s.Refused,store.read,"msg1","me",now=NOW)
        completed=self.complete(rec)
        self.assertRaises(s.Refused,store.read,"msg1","me",now=NOW)
        self.assertRaises(s.Refused,store.save,**turn(operation="other2",generation=completed["generation"],
                                                         permission=2,prior=2))

    def test_null_cursor_cannot_substitute_for_an_intent(self):
        store,nodes,rec=self.setup_store(self.root)
        with s._open(nodes[2],write=True) as db:
            store._put(db,"cursor",s._json([5,"1"*64,None]),mutable=True)
        self.assertRaises(s.Unavailable,store.read,"msg1","me",now=NOW)
        self.assertEqual(rec.step()["phase"],"restricted")

    def test_cold_read_after_source_loss(self):
        from app.services.private_recovery_r7 import measure_essentials
        store,nodes=fixture(self.root/"source","local")
        h,k=self.root/"history",self.root/"kit"
        h.mkdir()
        k.mkdir()
        key=os.urandom(32)
        job=CheckpointJob(h,k,"owner",key,rehearsal=True)
        store.save(**turn())
        job.checkpoint(store,source=self.root/"source",initialize=True)
        store.save(**turn(operation="facts",record="reference",kind="knowledge",data={"value":"orchid"},
                          files={"linked":os.urandom(1024*1024)}))
        now=int(time.time())+420
        job.checkpoint(store,source=self.root/"source",clock=lambda:now)
        with s._open(store.control) as db:
            state=store._state(db)
            self.assertEqual(state["coverage"]["gaps"],1)
            self.assertEqual(state["coverage_gaps"][-1]["previous"],1)
        _,digest,_=store.snapshot(now=now)
        shutil.rmtree(self.root/"source")
        job=CheckpointJob(h,k,"owner",key,rehearsal=True)
        def measure(**options):
            return measure_essentials(job,**(dict(verify_owner=lambda owner:owner=="owner",
                authorized_view=lambda inventory,d:inventory["permission"]==1 and d==digest,
                knowledge_check=lambda docs:docs["reference"]["value"]=="orchid",
                target_seconds=900,now=lambda:now)|options))
        row=measure()
        self.assertIs(row["within_target"],True,row)
        self.assertFalse(row["activated"])
        self.assertIs(measure(elapsed_before=920)["within_target"],False)
        short=measure(timer=iter([0.0,0.001,0.005,0.006]).__next__)
        self.assertEqual(short["read_ms"],4)
        self.assertIs(short["within_target"],True)
        stationary=measure(timer=lambda:0.0)
        self.assertIsNone(stationary["within_target"])
        self.assertIsNone(stationary["read_bytes_per_second"])
        self.assertIsNone(measure(now=iter([now,now,now+420]).__next__)["within_target"])
        self.assertRaises(s.Refused,measure,verify_owner=lambda _:False)
        self.assertRaises(s.Refused,measure,authorized_view=lambda *args:False)
        self.assertRaises(s.Refused,measure,knowledge_check=lambda _:False)
        print("PASS isolated cold read",json.dumps(row))

    def test_watch_runs_locally_and_locks_after_conflict(self):
        from app.services import private_incidents
        store,nodes,rec=self.setup_store(self.root,index=1)
        nodes[2].rename(self.root/"missing")
        outcomes=[]
        deliveries=[]
        class Stop(threading.Event):
            def wait(self,delay):
                return self.is_set()
        stop=Stop()
        def report(row):
            outcomes.append(row["phase"])
            with patch("app.private_storage_api._local",return_value=store):
                items=private_incidents.pending_for("test","account")
                for item in items:
                    self.assertEqual(item["incident"],row["incident"])
                    deliveries.append(item["state"])
                    self.assertTrue(private_incidents.acknowledge("test","account",item["delivery"]))
                self.assertEqual(private_incidents.pending_for("test","account"),[])
                if row["phase"]=="verified":
                    worker(self.root).step()
                    self.assertEqual(private_incidents.pending_for("test","account"),[])
            if row["phase"]=="verified" or len(outcomes)>9:
                stop.set()
        rec.watch(stop=stop,report=report)
        self.assertEqual(outcomes,["degraded","staged","committed","verified"])
        self.assertEqual(deliveries,["degraded","repairing","verified"])
        self.assertLess(rec.status()["essential_ms"],60000)
        self.assertIsNotNone(rec.status()["writes_ms"])
        self.verify(store)


if __name__=="__main__":
    if "--crash" in sys.argv:
        crash()
    main(verbosity=2)
