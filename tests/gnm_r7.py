"""Disposable owner job, revision, interrupt and install boundary tests."""
import io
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


def wait(limit=10,observe=None):
    end=time.monotonic()+limit
    next_poll=0
    while time.monotonic()<end:
        if not jobs._live:
            return jobs.status()["job"]
        if observe and time.monotonic()>=next_poll:
            observe(jobs.status()["job"])
            next_poll=time.monotonic()+1
        time.sleep(.03)
    raise TimeoutError


def fake_stage(root,plan,check,progress):
    assert root.is_dir() and not list(root.iterdir())
    (root/"model").write_bytes(b"test bytes")
    progress(plan["download"])
    return packs.fingerprint(root,check)


def fake_run(root,pack,task,payload,check,progress=None):
    check()
    if task=="verify":
        return {"cpu":True}
    return dict(points=[[0,0,0],[1,2,3]],edges=[[0,1]],pose="neutral",units="m")


class Worker(unittest.TestCase):
    def test_progress_extends_only_the_synthetic_cpu_check(self):
        # Use a deterministic monotonic clock for the slow and stalled cases.
        def simulate(steps,delays):
            with patch.object(packs,"time") as clock:
                elapsed=0
                clock.monotonic.side_effect=lambda:elapsed
                inputs=iter(delays)
                seen=[]
                def get(*,timeout):
                    nonlocal elapsed
                    self.assertLessEqual(timeout,.25)
                    delay,event=next(inputs)
                    elapsed+=delay
                    return event
                source=type("Events",(),{"get":staticmethod(get)})()
                result=packs._monitor(source,steps,0,lambda:None,lambda n,total:seen.append((n,total)))
                self.assertEqual(seen,[(n+1,len(steps)) for n in range(len(steps))])
                return elapsed,result
        slow=[(40,n+1) for n in range(len(packs._STEPS))]+[(15,b"done")]
        self.assertEqual(simulate(packs._STEPS,slow),(415,b"done"))
        for steps,events in [((),[(181,b"late")]),(packs._STEPS,[(40,1),(181,2)]),
                             (packs._STEPS,[(60,n+1) for n in range(10)])]:
            with self.assertRaisesRegex(packs.Blocked,"worker_timeout"):
                simulate(steps,events)

    def test_chunk_progress_and_interruptible_fingerprint(self):
        with tempfile.TemporaryDirectory(dir=home) as folder:
            target=Path(folder)/"model"
            received=[]
            data=b"x"*(packs.MIB+1)
            packs._copy(io.BytesIO(data),target,len(data),lambda:None,received.append)
            self.assertEqual(received,[packs.MIB,len(data)])
            count=0
            def cancel():
                nonlocal count
                count+=1
                if count==3:
                    raise packs.Blocked("canceled")
            self.assertRaisesRegex(packs.Blocked,"canceled",packs.fingerprint,Path(folder),cancel)

    def _invoke(self, source, task="verify", payload=None, progress=None):
        # Exercise real child processes, stdin, stdout and termination. No
        # model, photo, network or installed Windows package is needed here.
        launch=packs.subprocess.Popen
        children=[]
        def invoke(command,**options):
            self.assertEqual(command[5:],["--install-progress"] if task=="verify" else [])
            child=launch([sys.executable,*command[1:]],**options)
            children.append(child)
            return child
        with tempfile.TemporaryDirectory(dir=home) as folder:
            root=Path(folder)
            (root/"python").mkdir()
            (root/"python/python.exe").touch()
            (root/"gnm_worker.py").write_text(source,encoding="utf-8")
            with patch.object(packs,"CATALOG",root),patch.object(packs.subprocess,"Popen",side_effect=invoke):
                try:
                    return packs.run(root,"likeness",task,payload or {},lambda:None,progress=progress)
                finally:
                    self.assertEqual(len(children),1)
                    self.assertIsNotNone(children[0].poll())

    def test_windows_cleanup_preserves_the_original_error_and_stops_on_conflict(self):
        remove = packs.shutil.rmtree
        failure = PermissionError("busy")
        failure.winerror = 32
        attempts = []
        def temporarily_busy(path):
            attempts.append(path)
            if len(attempts) < 3:
                raise failure
            remove(path)
        with patch.object(packs.shutil, "rmtree", side_effect=temporarily_busy):
            with self.assertRaisesRegex(packs.Blocked, "offline_sample_failed"):
                with packs._workspace(home):
                    raise packs.Blocked("offline_sample_failed")
        self.assertEqual(len(attempts), 3)
        self.assertEqual(len(set(attempts)), 1)
        self.assertFalse(attempts[0].exists())
        with tempfile.TemporaryDirectory(dir=home) as tmp:
            root = Path(tmp)
            path = root / "worker"
            path.mkdir()
            identity = packs.storage._safe(path, directory=True)
            with patch.object(packs.shutil, "rmtree", side_effect=failure) as cleanup, \
                    patch.object(packs.time, "sleep"):
                self.assertRaisesRegex(packs.Blocked, "workspace_cleanup_failed",
                                       packs._remove_workspace, path, identity)
                self.assertEqual(cleanup.call_count, 8)
            with patch.object(packs.shutil, "rmtree", side_effect=PermissionError("denied")) as denied:
                self.assertRaisesRegex(packs.Blocked, "workspace_cleanup_failed",
                                       packs._remove_workspace, path, identity)
                denied.assert_called_once()
            path.rename(root / "original")
            path.mkdir()
            (path / "keep").write_bytes(b"unrelated")
            self.assertRaisesRegex(packs.Blocked, "workspace_changed", packs._remove_workspace, path, identity)
            self.assertEqual((path / "keep").read_bytes(), b"unrelated")

    def test_requires_ordered_progress_and_valid_cpu_result(self):
        sample=dict(cpu=True,synthetic=True,identity=253,landmarks=729)
        reply=json.dumps(dict(ok=True,pack="likeness",task="verify",result=sample))
        def program(steps,body=reply):
            return ("import sys\nsys.stdin.buffer.read()\n"
                    f"for name in {steps!r}: print('@'+name,flush=True)\n"
                    f"print({body!r})\n")
        seen=[]
        steps=packs._STEPS
        self.assertEqual(self._invoke(program(steps),progress=lambda n,total:seen.append(n)),sample)
        self.assertEqual(seen,list(range(1,len(steps)+1)))
        for bad in (program(steps[:-1]),program(steps[::-1]),program(steps[:1]+steps),
                    program(steps,reply.replace("729","728")),program(steps,reply+"\n"+reply)):
            self.assertRaisesRegex(packs.Blocked,"offline_sample_failed",self._invoke,bad)

    def test_worker_stuck_before_stdin_and_interrupted_after_progress(self):
        with patch.object(packs,"_TIMEOUT",.25):
            self.assertRaisesRegex(packs.Blocked,"worker_timeout",self._invoke,
                "import time; time.sleep(15)","fit",{"image":"x"*packs.MIB})
        def interrupt(step,total):
            raise work.Deferred("recovery_active")
        self.assertRaisesRegex(work.Deferred,"recovery_active",self._invoke,
            "import time; print('@fixture', flush=True); time.sleep(15)",progress=interrupt)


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
        def delay(*args,**kwargs):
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

    def test_timeout_keeps_prior_generation_fit_and_explicit_retry(self):
        old=self.ready("likeness")
        fit=request("likeness","fit",image="private",consent=True)
        dispatch(fit)
        self.assertEqual(wait()["state"],"awaiting_approval")
        jobs.decide("accept",fit["id"])
        attempt=request("likeness","install")
        seen,release=threading.Event(),threading.Event()
        def stall(*args,progress):
            progress(3,10)
            seen.set()
            release.wait(3)
            raise packs.Blocked("worker_timeout")
        with patch.object(packs,"run",side_effect=stall):
            dispatch(attempt)
            self.assertTrue(seen.wait(3))
            report=jobs.status()["job"]
            self.assertEqual((report["phase"],report["step"],report["steps"]),("verifying",3,10))
            public=jobs.capability()["gnm_install_r7"]
            self.assertNotIn("phase",public)
            self.assertNotIn("step",public)
            self.assertLess(public["percent"],100)
            release.set()
            self.assertEqual(wait()["reason"],"worker_timeout")
        self.assertFalse(jobs._root(attempt["id"]).exists())
        self.assertTrue(jobs._root(old["id"]).is_dir())
        self.assertEqual(dispatch(attempt)["state"],"failed")
        self.assertEqual(packs.stage.call_count,2)
        retry=request("likeness","install")
        self.assertEqual(retry["generation"],old["id"])
        dispatch(retry)
        self.assertEqual(wait()["state"],"completed")
        self.assertEqual(packs.stage.call_count,3)
        self.assertEqual(jobs.decide("accepted",fit["id"])["units"],"m")

    def test_recovery_and_file_mutation_block_activation(self):
        old=self.ready("likeness")
        def preempt(*args,progress):
            progress(10,10)
            with work.reserve("recovery",memory=0,disk=0):
                pass
            return {"cpu":True}
        def change(root,*args,progress):
            (root/"model").write_bytes(b"changed")
            return {"cpu":True}
        for fn,reason in [(preempt,"recovery_interrupted"),(change,"sample_modified_install")]:
            with patch.object(packs,"run",side_effect=fn):
                dispatch(request("likeness","install"))
                self.assertEqual(wait()["reason"],reason)
            self.assertEqual(request("likeness","install")["generation"],old["id"])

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
