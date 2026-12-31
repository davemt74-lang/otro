"""Passive health never owns a write. All drives, keys and journals are disposable."""
import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sandbox = tempfile.TemporaryDirectory(prefix="r7-monitor-")
home = Path(sandbox.name).resolve()
os.environ.update(HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home),
                  HOMESERVER_DATA_DIR=str(home / "isolated"))
from app.config import settings
from app import private_storage_api as local, protection_api_r7 as api
from app.security import OWNER_SESSION_TOKEN
from app.services import system_health_r7 as health, private_store as storage, protection_r7 as protection
from app.services import protected_disks_r7 as disks, private_incidents, workload_r7
from app.services.private_checkpoints import CheckpointJob
from app.services.private_recovery_r7 import MemberRecovery
from private_hot_journal_r7 import CRASH, inventory
from protected_commits_r7 import operation, bindings, KEY
from private_store_r7 import turn

API = "/api/v1/control/protection-r7"
URL = "http://127.0.0.1:4377"
HEADERS = {"Origin":URL, "X-VP3-Local":"protection-r7"}


class Passive(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(dir=home)))
        self.root = root
        self.data = root / "data"
        self.data.mkdir()
        original = settings.data_dir
        object.__setattr__(settings, "data_dir", self.data)
        self.stack.callback(object.__setattr__, settings, "data_dir", original)
        self.monitor = health.Monitor()

    def install(self, protected=False):
        if protected:
            self.stack.enter_context(patch.object(disks, "bind", side_effect=bindings))
            self.stack.enter_context(patch.object(disks, "_volume", side_effect=lambda p:p.name))
            self.paths = [self.root / n for n in ("one","two")]
            for p in self.paths:
                p.mkdir()
            self.owner = local._local(True, protected_paths=self.paths, retained_key=KEY)
        else:
            self.owner = local._local(True)
            self.paths = [self.data / "private-r7" / "records"]
        return self.owner

    def snapshot(self):
        self.monitor.collect()
        response = self.monitor.read()
        self.assertEqual(response["status"], "ready")
        for word in ("private-r7-test-string", "document-55743", "local_owner", "ticket",
                     "permission", "delivery", "authority", "head", str(self.root), "msg1"):
            self.assertNotIn(word, json.dumps(response))
        self.assertFalse(response["storage"]["zero_loss_certified"])
        return response["storage"]

    def test_empty_and_local(self):
        self.assertEqual(self.snapshot()["level"], "unconfigured")
        self.assertFalse(list(self.data.iterdir()))
        owner = self.install()
        self.assertEqual(self.monitor.read()["status"],"unknown")
        self.assertEqual(self.snapshot()["save"], "none")
        owner.save(**turn(actor="local_owner"))
        self.assertEqual(self.monitor.read()["status"], "unknown")
        before = inventory(owner.control),inventory(self.paths[0])
        with patch.object(storage.PrivateStore, "status", side_effect=AssertionError), \
                patch.object(private_incidents,"pending_for",side_effect=AssertionError), \
                patch.object(storage.PrivateStore,"_verified",side_effect=AssertionError), \
                patch.object(storage.PrivateStore,"_put",side_effect=AssertionError):
            v = self.snapshot()
            self.assertEqual((v["state"],v["save"],v["copies"]), ("unprotected","saved_locally",1))
        self.assertEqual(before,(inventory(owner.control),inventory(self.paths[0])))
        with patch.object(storage,"_open",side_effect=AssertionError):
            for _ in range(10):
                self.assertEqual(self.monitor.read()["storage"],v)
        key = self.data / "security" / "private-storage-r7.key"
        key.rename(key.with_suffix(".away"))
        self.assertEqual(self.monitor.read()["status"], "unknown")
        self.monitor.collect()
        self.assertEqual(self.monitor.read()["status"], "unknown")
        self.assertFalse(key.exists())

    def test_single_loss_each_member_and_immutable_receipt(self):
        owner = self.install(True)
        receipt = owner.save(**operation())
        self.assertEqual(receipt["status"], "saved_protected")
        for p in self.paths:
            status = self.snapshot()
            self.assertEqual((status["save"], status["copies"]), ("saved_protected",2))
            before = inventory(owner.control)
            other = p.with_suffix(".missing")
            p.rename(other)
            try:
                self.assertEqual(self.monitor.read()["status"],"unknown")
                view = self.snapshot()
                self.assertEqual((view["state"],view["copies"]), ("degraded",1))
                self.assertFalse(p.exists())
                self.assertEqual(before,inventory(owner.control))
                for _ in range(2):
                    reopened = local._local()
                    self.assertEqual(reopened.read("msg1","me", now=int(time.time()))[1],receipt)
                    self.assertEqual(reopened.save(**operation())["status"], "pending")
            finally:
                other.rename(p)
            self.assertEqual(owner.save(**operation()),receipt)

    def test_fenced_and_rebuilding(self):
        owner = self.install(True)
        owner.save(**operation())
        self.paths[0].rename(self.root / "lost")
        recovery = MemberRecovery(owner)
        recovery.step()
        with patch.object(MemberRecovery,"step",side_effect=AssertionError), \
                patch.object(storage.PrivateStore, "_member",side_effect=AssertionError):
            v = self.snapshot()
            self.assertEqual(v["repair"]["phase"],"degraded")
            self.assertIsNone(v["copies"])
        with storage._open(owner.control,write=True) as db:
            state = owner._state(db)
            state["recovery"]["phase"]="rebuilding"
            owner._put(db,"witness",storage._json(state),mutable=True)
        self.assertEqual(self.snapshot()["state"], "rebuilding")

    def test_no_promotion_in_confirmation_gap(self):
        owner = self.install(True)
        def cut(phase,index):
            if phase=="before_confirmation":
                raise OSError("power removed")
        with patch.object(storage,"_boundary",cut):
            self.assertEqual(owner.save(**operation())["status"],"pending")
        before = inventory(owner.control)
        v = self.snapshot()
        self.assertEqual((v["save"],v["pending_count"]),("pending",1))
        self.assertIsNone(v["copies"])
        self.assertEqual(before,inventory(owner.control))
        self.assertEqual(owner.save(**operation())["status"],"saved_protected")
        self.assertEqual(self.snapshot()["save"],"saved_protected")

    def test_hot_authority_and_replica_stay_untouched(self):
        owner = self.install()
        owner.save(**turn(actor="local_owner"))
        for path,slot in ((owner.control,"witness"),(self.paths[0],"value/op1")):
            self.snapshot()
            child = subprocess.run([sys.executable,"-B","-c",CRASH,str(path),slot],
                                   cwd=ROOT,timeout=30,capture_output=True)
            self.assertEqual(child.returncode,91,child.stderr)
            before = inventory(path)
            self.assertIn("private-r7.sqlite3-journal",before)
            self.assertEqual(self.monitor.read()["status"],"unknown")
            self.monitor.collect()
            self.assertEqual(self.monitor.read()["status"],"unknown")
            self.assertNotEqual(protection.local_summary()["state"],"unprotected")
            self.assertEqual(before,inventory(path))
            # The normal, authorized store retains SQLite recovery behavior.
            self.assertEqual(owner.read("msg1","me",now=int(time.time()))[1]["status"],"saved_locally")

    def test_unexpected_wal_without_sidecars_and_busy_writer(self):
        owner = self.install()
        path = storage._database(owner.control)
        db = sqlite3.connect(path)
        try:
            db.execute("BEGIN EXCLUSIVE")
            self.monitor.collect()
            self.assertEqual(self.monitor.read()["status"],"unknown")
            self.assertTrue(db.in_transaction)
            db.rollback()
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        finally:
            db.close()
        before = inventory(owner.control)
        self.assertEqual(len(before),1)
        self.monitor.collect()
        self.assertEqual(self.monitor.read()["status"],"unknown")
        self.assertEqual(protection.local_summary()["state"],"unknown")
        self.assertEqual(inventory(owner.control),before)

    def test_drive_reading_is_explicit_redacted_and_expires(self):
        self.install()
        checked = int(time.time())
        self.monitor.record_inspection(dict(available=True,health="attention",checked_at=checked,
                                            letter="PRIVATE_MARKER",candidate_count=123))
        with patch.object(protection,"inspect_drives",side_effect=AssertionError):
            self.snapshot()
            view = self.monitor.read()
            self.assertEqual(view["resources"]["drive_health"],"attention")
            self.assertNotIn("PRIVATE_MARKER",json.dumps(view))
            self.assertNotIn("candidate_count",json.dumps(view))
            self.monitor.record_inspection(dict(available=True,health="no_reported_faults",checked_at=checked-301))
            self.assertNotIn("drive_health",self.monitor.read()["resources"])

    def test_marker_preemption_before_and_during(self):
        self.install()
        settings.restore_dir.mkdir()
        for marker in ("active-restore.json","pending",".pending-before-stage","recovery-required.json"):
            self.snapshot()
            flag = settings.restore_dir / marker
            flag.write_bytes(b"unchanged")
            with patch.object(health.resources,"sample",side_effect=AssertionError), \
                    patch.object(storage,"_open",side_effect=AssertionError):
                self.assertEqual(self.monitor.read()["status"], "recovery")
                self.monitor.collect()
                self.assertEqual(protection.local_summary()["state"],"unknown")
            self.assertEqual(flag.read_bytes(),b"unchanged")
            flag.unlink()
            self.assertEqual(self.monitor.read()["status"],"unknown")
        def race():
            flag.touch()
            return {}
        with patch.object(health.resources,"sample",race),patch.object(storage,"_open",side_effect=AssertionError):
            self.monitor.collect()
        flag.unlink()
        self.assertEqual(self.monitor.read()["status"],"unknown")
        with workload_r7.reserve("recovery",disk=0,memory=0):
            self.assertEqual(self.monitor.read()["status"],"recovery")

    def test_expiry_clock_jump_and_no_replay(self):
        self.install()
        for stamp,delta in ((16,16),(-1,1),(5,1),(1,9)):
            self.snapshot()
            sample = self.monitor._latest
            with patch.object(health.time,"time",return_value=sample.at+stamp), \
                    patch.object(health.time,"monotonic",return_value=sample.tick+delta):
                self.assertEqual(self.monitor.read()["status"],"unknown")
            self.assertEqual(self.monitor.read()["status"],"unknown")

    def test_worker_age_deadline_and_lost_watch(self):
        owner = self.install()
        owner.save(**turn(actor="local_owner"))
        h,k = self.root/"history",self.root/"kit"
        h.mkdir()
        k.mkdir()
        job = CheckpointJob(h,k,"local_owner",os.urandom(32),rehearsal=True)
        job.checkpoint(owner,source=self.data,initialize=True)
        worker = protection.OwnerWatch(job,owner,source=self.data)
        worker.start()
        self.addCleanup(worker.stop)
        worker.run_action("backup")
        initial = self.snapshot()
        self.assertEqual(initial["backup"],"current")
        self.assertEqual(initial["uncovered"],0)
        owner.save(**turn(actor="local_owner",operation="other",prior=1))
        self.assertEqual(self.snapshot()["uncovered"],1)
        now = int(time.time())
        for age,result in ((239,"current"),(240,"due_soon"),(300,"due_soon"),(301,"overdue")):
            with storage._open(owner.control,write=True) as db:
                state = owner._state(db)
                box = protection._mail(owner,db,state)
                box["evidence"]["covered_at"] = state["coverage"]["covered_at"] = now-age
                protection._write(owner,db,box)
                owner._put(db,"witness",storage._json(state),mutable=True)
            with patch.object(health.time,"time",return_value=now):
                self.assertEqual(self.snapshot()["backup"],result)
        seen = box["seen"]
        with patch.object(health.time,"time",return_value=seen+19):
            self.assertEqual(self.snapshot()["backup"],"overdue")
            self.assertEqual(self.monitor.read()["proof_seconds"],1)
        with patch.object(health.time,"time",return_value=seen+20):
            self.assertEqual(self.snapshot()["backup"],"unknown")
        owner.fence(generation=1,pause=True)
        self.assertEqual(self.monitor.read()["status"],"unknown")
        self.assertEqual(self.snapshot()["worker"],"unavailable")

    def test_owner_http_and_hidden_authority(self):
        owner = self.install()
        owner.save(**turn(actor="local_owner"))
        self.snapshot()
        app=FastAPI()
        app.include_router(api.router)
        app.state.system_health_r7 = self.monitor
        async def trial():
            transport = httpx.ASGITransport(app=app,client=("127.0.0.1",4231))
            async with httpx.AsyncClient(transport=transport,base_url=URL,trust_env=False) as c:
                page=API+"/health"
                async def send(status,body=None,**headers):
                    r=await c.post(API,json=body or {"action":"health"},headers=HEADERS|headers)
                    self.assertEqual(r.status_code,status)
                    self.assertIn("no-store",r.headers["cache-control"])
                    return r.json()
                self.assertEqual((await c.get(page)).status_code,403)
                await send(403)
                c.cookies.set("homeserver_owner",OWNER_SESSION_TOKEN)
                response=await c.get(page)
                self.assertEqual(response.status_code,200)
                self.assertIn("camera=()",response.headers["permissions-policy"])
                self.assertIn("System Health",response.text)
                self.assertEqual((await c.get(page,headers={"host":"other"})).status_code,403)
                await send(403,Origin="https://vp3.me")
                await send(409,{"action":"health","path":"anything"})
                await send(409,{"action":"health","ticket":"x"*32})
                with patch.object(storage,"_open",side_effect=AssertionError):
                    data=await send(200)
                    self.assertEqual(data["storage"]["save"],"saved_locally")
                    self.assertNotIn("ticket",json.dumps(data))
                with patch.object(api,"_authorized",side_effect=[True,True,False]):
                    await send(403)
        asyncio.run(trial())

    def test_slow_observer_does_not_block_readers_or_run_twice(self):
        self.install()
        started,finish=threading.Event(),threading.Event()
        def slow():
            started.set()
            finish.wait(4)
            return {}
        with patch.object(health.resources,"sample",side_effect=slow) as call:
            thread=threading.Thread(target=self.monitor.collect)
            thread.start()
            try:
                self.assertTrue(started.wait(2))
                self.monitor.collect()
                self.assertEqual(self.monitor.read()["status"],"unknown")
                self.assertEqual(call.call_count,1)
            finally:
                finish.set()
                thread.join(2)
            self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        sandbox.cleanup()
