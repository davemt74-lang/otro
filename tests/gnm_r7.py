"""Disposable owner job, revision, interrupt and install boundary tests."""
import os
import json
import sys
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
tmp=tempfile.TemporaryDirectory()
home=Path(tmp.name).resolve()
os.environ["HOMESERVER_DATA_DIR"]=str(home)
from app.services import gnm_jobs_r7 as jobs,gnm_packs_r7 as packs,workload_r7 as work
from app.config import settings
from app.gnm_api_r7 import dispatch


def request(pack,action,**payload):
    opt=next(p for p in jobs.status()["plans"] if p["pack"]==pack)
    return dict(action=action, id=uuid4().hex, pack=pack, revision=opt["revision"],
                generation=(opt["active"] or {}).get("generation"),payload=payload)


def wait(limit=10):
    end=time.time()+limit
    while time.time()<end:
        if not jobs._live:
            return jobs.status()["job"]
        time.sleep(.03)
    raise TimeoutError


def fake_stage(root,plan,check,progress):
    assert root.is_dir() and not list(root.iterdir())
    (root/"model").write_bytes(b"test bytes")
    progress(plan["download"])
    return packs.fingerprint(root,check)


def fake_run(root,pack,task,payload,check):
    check()
    if task=="verify":
        return {"cpu":True}
    return dict(points=[[0,0,0],[1,2,3]],edges=[[0,1]],pose="neutral",units="m")


class IdentityBounds(unittest.TestCase):
    def test_gmr_vector_and_mesh_bounds(self):
        import numpy as np
        from contracts.vision.gnm_worker import bounded_identity, wireframe
        raw=np.zeros(253,dtype=np.float32)
        raw[0],raw[1]=7,-3
        np.testing.assert_array_equal(bounded_identity(raw),raw)
        scaled=bounded_identity(raw*20)
        self.assertAlmostEqual(float(np.sqrt(np.mean(scaled**2))),1.5,places=5)
        np.testing.assert_allclose(scaled[:2]/scaled[0],raw[:2]/raw[0],rtol=1e-6)
        self.assertRaises(ValueError,bounded_identity,raw[:-1])
        for bad in (np.nan,np.inf,-np.inf):
            raw[-1]=bad
            self.assertRaises(ValueError,bounded_identity,raw)
        model=type("Head",(),{"num_vertices":17821})()
        for value in (np.nan,4.1):
            self.assertRaises(ValueError,wireframe,model,np.full((17821,3),value),"neutral")


class GNM(unittest.TestCase):
    def setUp(self):
        path=home/uuid4().hex
        path.mkdir()
        object.__setattr__(settings,"data_dir",path)
        for p in [patch.object(packs.cp,"_native_windows_x64",return_value=True),
                  patch.object(packs,"stage",side_effect=fake_stage),
                  patch.object(packs,"run",side_effect=fake_run),
                  patch.object(work,"_memory",return_value=16*1024**3),
                  patch.object(work.shutil,"disk_usage",return_value=type("Free",(),{"free":16*1024**3})())]:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(jobs.shutdown)

    def ready(self,pack="avatar"):
        r=request(pack,"install")
        a=dispatch(r)
        self.assertEqual(a["state"],"accepted")
        self.assertEqual(wait()["state"],"completed")
        self.assertEqual(dispatch(r)["state"],"completed")
        self.assertEqual(packs.stage.call_count,1)
        return r

    def test_occupied_generation_is_never_disposable(self):
        active=self.ready()
        request2=request("avatar","install")
        occupied=jobs._root(request2["id"])
        occupied.mkdir()
        (occupied/"original").write_bytes(b"preserve")
        dispatch(request2)
        self.assertEqual(wait()["state"],"failed")
        self.assertEqual((occupied/"original").read_bytes(),b"preserve")
        self.assertEqual(jobs.status()["plans"][0]["active"]["generation"],active["id"])
        self.assertEqual(packs.stage.call_count,1)
        public=jobs.capability()["gnm_install_r7"]
        self.assertEqual(public["state"],"failed")
        self.assertNotIn(request2["id"],json.dumps(public))
        self.assertNotIn(active["id"],json.dumps(public))

    def test_same_version_and_rollback(self):
        r=self.ready()
        root=jobs._root(r["id"])
        (root/"model").write_bytes(b"bad")
        dispatch(request("avatar","preview",pose="bend"))
        self.assertEqual(wait()["reason"],"repair_required")
        with patch.object(packs,"run",return_value={"cpu":False}):
            dispatch(request("avatar","install"))
            self.assertEqual(wait()["reason"],"offline_sample_failed")
            self.assertTrue(root.exists())
        dispatch(request("avatar","install"))
        self.assertEqual(wait()["state"],"completed")
        self.assertEqual((root/"model").read_bytes(),b"bad")
        self.assertRaises(packs.Blocked,dispatch,r|dict(id=uuid4().hex))
        dispatch(request("avatar","preview",pose="wave"))
        row=wait()
        self.assertEqual(row["state"],"completed")
        self.assertEqual(jobs.decide("view",row["id"])["units"],"m")

    def test_consent_expiry_and_account(self):
        self.ready("likeness")
        self.assertRaises(packs.Blocked,dispatch,request("likeness","fit",image="denied"))
        r=request("likeness","fit",image="authorized-photo",consent=True)
        dispatch(r)
        self.assertEqual(wait()["state"],"awaiting_approval")
        self.assertRaises(packs.Blocked,dispatch,r|{"payload":dict(consent=True,image="changed")})
        self.assertIsNone(jobs.status()["accepted"])
        self.assertNotIn("authorized-photo",json.dumps(jobs.status()))
        with patch.object(jobs,"_start","other_session"):
            self.assertRaises(packs.Blocked,jobs.decide,"accept",r["id"])
        r=request("likeness","fit",image="authorized-photo",consent=True)
        dispatch(r)
        wait()
        self.assertEqual(jobs.decide("accept",r["id"])["state"],"completed")
        self.assertEqual(jobs.decide("accept",r["id"])["state"],"completed")
        dispatch(request("likeness","remove"))
        self.assertEqual(wait()["state"],"completed")
        self.assertEqual(jobs.decide("accepted",r["id"])["units"],"m")

    def test_cancel_while_working(self):
        go,called=threading.Event(),threading.Event()
        def delay(*args):
            called.set()
            go.wait(4)
            return {"cpu":True}
        with patch.object(packs,"run",side_effect=delay):
            r=request("avatar","install")
            dispatch(r)
            self.assertTrue(called.wait(4))
            self.assertEqual(jobs.decide("cancel",r["id"])["state"],"canceled")
            go.set()
            self.assertEqual(wait()["state"],"canceled")
            self.assertIsNone(jobs.status()["plans"][0]["active"])

    def test_restart_and_once(self):
        r=request("avatar","install")
        with patch.object(threading.Thread,"start",side_effect=RuntimeError):
            self.assertRaises(RuntimeError,dispatch,r)
        self.assertEqual(dispatch(r)["state"],"unresolved")
        self.assertFalse(packs.run.called)
        self.assertRaises(packs.Blocked,dispatch,r|{"url":"https://localhost"})
        self.assertRaises(packs.Blocked,packs._url,"https://fake.invalid/x")
        self.assertFalse(packs.descriptor("refine")["supported"])

    def test_interrupted_first_catalog_creation(self):
        r=request("avatar","install")
        with patch.object(jobs.restore_io,"move",side_effect=OSError("simulated power failure")):
            self.assertRaises(OSError,dispatch,r)
        self.assertFalse(jobs._box().control.exists())
        self.assertIsNone(jobs.status()["job"])
        self.assertEqual(dispatch(r)["state"],"accepted")
        self.assertEqual(wait()["state"],"completed")

    def test_near_full_and_recovery(self):
        with work.reserve("recovery",memory=0,disk=0):
            self.assertRaisesRegex(work.Deferred,"recovery_active",dispatch,request("avatar","install"))
            self.assertFalse(jobs._box().control.exists())
        jobs._initialize()
        with patch.object(work.shutil,"disk_usage",return_value=type("Free",(),{"free":1})()):
            dispatch(request("avatar","install"))
            self.assertEqual(wait()["reason"],"space_reserved")
        with work.reserve("recovery",memory=0,disk=0):
            dispatch(request("avatar","install"))
            self.assertEqual(wait()["reason"],"recovery_active")
        with work.reserve("worker",memory=1,disk=1) as checkpoint:
            with work.reserve("recovery",memory=1,disk=1):
                self.assertRaisesRegex(work.Deferred,"recovery_active",checkpoint)
            self.assertRaisesRegex(work.Deferred,"recovery_interrupted",checkpoint)
        self.assertFalse(packs.run.called)
        with patch.object(work,"_media",return_value="music_active"):
            dispatch(request("avatar","install"))
            self.assertEqual(wait()["reason"],"music_active")


if __name__=="__main__":
    unittest.main(verbosity=2)
