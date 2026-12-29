"""Exercise owner controls and redacted status with synthetic, disposable stores."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch
import json
import os
import secrets
import sys
import tempfile
import threading
import time
import unittest

from fastapi import FastAPI

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
sandbox = tempfile.TemporaryDirectory(prefix="hs-r7-protection-")
home = Path(sandbox.name).resolve()
source = home/"local"
source.mkdir()
os.environ.update(HOME=str(home),USERPROFILE=str(home),LOCALAPPDATA=str(home),HOMESERVER_DATA_DIR=str(source))

from app.protection_api_r7 import router
from app.security import OWNER_SESSION_TOKEN
from app.services import protection_r7 as protection, private_store as storage
from app.services.private_checkpoints import CheckpointJob
from storage_eligibility_r7 import layout

URL = "http://127.0.0.1:4377"
API = "/api/v1/control/protection-r7"
HEADERS = {"X-VP3-Local":"protection-r7","Origin":URL}


class Dashboard(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=home)
        self.addCleanup(self.tmp.cleanup)
        self.directory=Path(self.tmp.name)/"live"
        self.directory.mkdir()
        a,r,h,k=[self.directory/name for name in ("authority","records","../history","../kits")]
        h,k=h.resolve(),k.resolve()
        for p in (a,r,h,k):
            p.mkdir()
        self.store=storage.PrivateStore(a,"local_owner",secrets.token_bytes(32))
        self.store.initialize([r])
        self.job=CheckpointJob(h,k,"local_owner",secrets.token_bytes(32),rehearsal=True)
        self.insert("r1","save1")
        self.job.checkpoint(self.store,source=self.directory,initialize=True)
        self.worker=protection.OwnerWatch(self.job,self.store,source=self.directory)
        self.worker.start()
        self.worker.run_action("backup")
        target=patch.object(protection,"_live_store",return_value=self.store)
        target.start()
        self.addCleanup(target.stop)
        self.addCleanup(self.worker.stop)

    def insert(self,key,operation,delete=False,expires_at=None):
        receipt=self.store.save(operation=operation, record=key, kind="turn", profile="private-profile",
                        actor="local_owner", generation=1, permission=1, prior=int(delete), delete=delete, expires_at=expires_at,
                        data={} if delete else {"turn":key,"text":"secret-text-marker"},
                        files={} if delete else {"private":b"secret-file-marker"})
        self.assertEqual(receipt["status"],"saved_locally")

    def command(self,action):
        ticket=protection.local_summary()["ticket"]
        self.assertEqual(protection.request_check(action,ticket),{"queued":True})
        self.assertRaises(storage.Refused,protection.request_check,action,ticket)
        self.assertEqual(self.worker.poll(),action)
        self.worker.run_action(action)
        summary=protection.local_summary()
        self.assertEqual(summary["completed"],ticket)
        self.assertRaises(storage.Refused,protection.request_check,action,ticket)
        return summary

    def test_restoration_preview_and_eligible_actions(self):
        self.insert("r2","save2")
        self.insert("r1","remove",delete=True)
        initial=self.store.status()
        summary=self.command("preview")
        self.assertEqual(summary["preview"]["newer"],1)
        self.assertEqual(summary["preview"]["excluded"],1)
        self.assertEqual(summary["preview"]["unchanged"],0)
        self.assertEqual(summary["preview"]["attachment_count"],0)
        self.assertEqual(self.store.status(),initial)
        self.assertRaises(storage.Refused,self.store.read,"r1","private-profile",now=int(time.time()))
        verified=self.command("verify")
        self.assertIsNotNone(verified["verified_at"])
        self.assertIsNone(verified["preview"])
        self.command("backup")
        preview=self.command("preview")
        self.assertEqual(preview["preview"]["unchanged"],1)
        self.assertEqual(preview["preview"]["attachment_count"],1)
        self.assertEqual(preview["preview"]["newer"],0)
        self.assertEqual(preview["preview"]["excluded"],0)
        self.assertEqual(self.store.status(),initial)
        self.assertEqual(self.job.review(now=int(time.time())),self.store.snapshot(now=int(time.time()))[0])
        self.assertEqual(preview["state"],"unprotected")
        self.assertFalse(preview["zero_loss_certified"])

    def test_expiry_invalidates_preview_without_a_new_save(self):
        expiry=int(time.time())+8
        self.insert("r2","expiring",expires_at=expiry)
        self.assertEqual(self.command("preview")["preview"]["newer"],1)
        with patch.object(protection.time,"time",return_value=expiry):
            self.assertIsNone(protection.local_summary()["preview"])

    def test_checkpoint_gap_and_bad_clock(self):
        self.assertEqual(protection.local_summary()["uncovered"],0)
        self.insert("later","save2")
        self.assertEqual(protection.local_summary()["uncovered"],1)
        self.assertNotIn("uncovered",protection.remote_summary())
        self.assertEqual(self.command("backup")["uncovered"],0)
        seen=protection.local_summary()["checked_at"]
        with patch.object(protection.time,"time",return_value=seen+10):
            self.worker.poll()
            self.assertIsNone(protection.local_summary()["backup_age_seconds"])
        self.assertIsNone(protection.local_summary()["backup_age_seconds"])

    def test_remote_projection_omits_private_data_and_authority(self):
        self.command("preview")
        view=protection.remote_summary()
        self.assertEqual(set(view),{"state","level","copies","required","pending","checked_at","backup_age_seconds",
                                    "proof_seconds","zero_loss_certified"})
        self.assertEqual(view["copies"],1)
        self.assertFalse(view["zero_loss_certified"])
        for token in ("secret-text-marker","secret-file-marker","private-profile","local_owner",
                      str(self.directory),self.store.status()["head"],self.worker.identity):
            self.assertNotIn(token,json.dumps(protection.local_summary()))

    def test_stale_and_revoked_actions(self):
        summary=protection.local_summary()
        with patch.object(protection.time,"time",return_value=summary["checked_at"]+22):
            stale=protection.local_summary()
            self.assertIsNone(stale["ticket"])
            self.assertIsNone(stale["backup_age_seconds"])
            self.assertRaises(storage.Refused,protection.request_check,"verify",summary["ticket"])
        with patch.object(protection.time,"time",return_value=summary["checked_at"]-100):
            self.assertIsNone(protection.local_summary()["verified_at"])
        protection.request_check("backup",summary["ticket"])
        self.store.fence(generation=1,pause=True)
        self.assertIsNone(protection.local_summary()["ticket"])
        self.assertRaises(storage.Refused,self.worker.poll)

    def test_renewal_expires_old_tickets_and_rechecks_the_point(self):
        summary=protection.local_summary()
        for offset in (8,16,24):
            with patch.object(protection.time,"time",return_value=summary["checked_at"]+offset):
                self.assertIsNone(self.worker.poll())
                self.assertNotEqual(protection.local_summary()["ticket"],summary["ticket"])
        with patch.object(protection.time,"time",return_value=summary["checked_at"]+24):
            self.assertRaises(storage.Refused,protection.request_check,"verify",summary["ticket"])
            ticket=protection.local_summary()["ticket"]
            protection.request_check("verify",ticket)
            history,latest=self.job._load()
            path=history._path(latest)
            path.rename(path.with_suffix(".missing"))
            self.assertRaises(FileNotFoundError,self.worker.poll)
            self.worker.stop()
            self.assertIsNone(protection.local_summary()["backup_age_seconds"])
            self.assertFalse(path.exists())

    def test_scheduled_checkpoint_precedes_preview(self):
        ticket=protection.local_summary()["ticket"]
        protection.request_check("preview",ticket)
        self.assertEqual(self.worker.poll(due=True),"backup")
        self.worker.run_action("backup")
        status=protection.local_summary()
        self.assertEqual(status["worker"],"busy")
        self.assertIsNone(status["completed"])
        self.assertIsNotNone(status["restore_check_at"])
        self.assertEqual(self.worker.poll(),"preview")
        self.worker.run_action("preview")
        self.assertEqual(protection.local_summary()["completed"],ticket)

    def test_inflight_save_preserves_due_checkpoint_and_queued_preview(self):
        ticket = protection.local_summary()["ticket"]
        protection.request_check("preview", ticket)
        deferred = []
        def during_save(stage, index):
            if stage == "intent":
                for due in (False, True):
                    deferred.append(self.worker.poll(due=due))
                pending = protection.local_summary()
                self.assertTrue(pending["pending"])
                self.assertIsNone(pending["ticket"])
                self.assertEqual(pending["request"], "preview")
                self.assertRaises(storage.PendingSave, self.store.snapshot, now=int(time.time()))
        with patch.object(storage, "_boundary", side_effect=during_save):
            self.insert("r2","save2")
        self.assertEqual(deferred, [None, None])
        self.assertEqual(self.worker.poll(due=True), "backup")
        self.worker.run_action("backup")
        self.assertEqual(self.worker.poll(), "preview")
        self.worker.run_action("preview")
        view = protection.local_summary()
        self.assertEqual(view["completed"], ticket)
        self.assertEqual(view["preview"]["unchanged"], 2)

    def test_watch_retries_only_a_pending_snapshot(self):
        self.worker.stop()
        before = self.job._load()[1]["sequence"]
        saved = self.store.snapshot(now=int(time.time()))
        done = threading.Event()
        with patch.object(self.store, "snapshot", side_effect=[storage.PendingSave(), saved]) as call:
            self.worker.watch(stop=done, report=lambda result: done.set())
            self.assertEqual(call.call_count, 2)
        self.assertTrue(done.is_set())
        self.assertEqual(self.job._load()[1]["sequence"], before + 1)
        done.clear()
        with patch.object(self.store, "snapshot", side_effect=storage.Unavailable("storage_changed")) as call:
            self.assertRaises(storage.Unavailable, self.worker.watch, stop=done, report=self.fail)
            self.assertEqual(call.call_count, 1)
        self.assertEqual(self.job._load()[1]["sequence"], before + 1)
        self.assertEqual(protection.local_summary()["worker"], "unavailable")

    def test_stranded_save_never_renews_a_queued_request(self):
        view = protection.local_summary()
        protection.request_check("verify", view["ticket"])
        def during_save(stage, index):
            if stage == "intent":
                self.assertIsNone(self.worker.poll())
                with patch.object(protection.time, "time", return_value=view["checked_at"]+21):
                    self.assertRaises(storage.Refused, self.worker.poll)
                    stale = protection.local_summary()
                    self.assertIsNone(stale["ticket"])
                    self.assertIsNone(stale["backup_age_seconds"])
                    self.assertEqual(stale["worker"], "unavailable")
        with patch.object(storage, "_boundary", side_effect=during_save):
            self.insert("r2","save2")

    def test_missing_records_or_key(self):
        (self.directory/"records").rename(self.directory/"lost")
        view=protection.local_summary()
        self.assertEqual(view["state"],"verification_required")
        self.assertEqual(view["copies"],0)
        self.assertFalse(view["ticket"])
        self.assertFalse(view["zero_loss_certified"])
        with patch.object(protection,"_live_store",side_effect=storage.Unavailable("closed")):
            self.assertEqual(protection.remote_summary()["state"],"unknown")
        self.assertFalse((self.directory/"records").exists())

    def test_drive_preview_has_no_authority(self):
        with patch("desktop.inventory._windows_disks",return_value=layout()) as query:
            for value in ["../x","C:","c","DD","1"]:
                self.assertRaises(storage.Refused,protection.inspect_drives,value)
            query.assert_not_called()
            check=protection.inspect_drives("C")
            self.assertFalse(check["eligible"] or check["changed"])
            self.assertTrue(check["overlaps"])
            self.assertEqual(check["target_used"],300)
            self.assertNotIn("SSD",json.dumps(check))
            with patch("app.config.settings") as config:
                config.data_dir="D:/HomeServer/Data"
                self.assertEqual(protection.inspect_drives()["health"],"no_reported_faults")
                query.return_value["Physical"][1]["Status"]="Warning"
                self.assertEqual(protection.inspect_drives()["health"],"attention")
        with patch("desktop.inventory._windows_disks",return_value=None):
            check=protection.inspect_drives()
            self.assertFalse(check["available"] or check["eligible"] or check["changed"])

    def test_owner_api(self):
        app=FastAPI()
        app.include_router(router)
        # Use a loopback test transport for the exact local-owner checks.
        import asyncio
        import httpx
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app,client=("127.0.0.1",3123)),
                                         base_url=URL,trust_env=False) as client:
                async def send(body,status=200,**kw):
                    r=await client.post(API,json=body,headers=HEADERS|kw)
                    self.assertEqual(r.status_code,status)
                    self.assertIn("no-store",r.headers["cache-control"])
                    return r.json()
                req={"action":"status"}
                await send(req,403)
                client.cookies.set("homeserver_owner",OWNER_SESSION_TOKEN)
                await send(req,403,Origin="https://vp3.me")
                await send(req,403,**{"sec-fetch-site":"cross-site"})
                await send(req,403,**{"X-VP3-Local":"anything"})
                status=await send(req)
                self.assertEqual(status["worker"],"ready")
                for action in ("replace","restore","erase","unlock","initialize","pair"):
                    await send({"action":action,"ticket":status["ticket"]},409)
                await send({"action":"inspect","path":"local-path"},409)
                await send({"action":"verify","ticket":"x"*650},413)
                command={"action":"verify","ticket":status["ticket"]}
                await send(command,202)
                await send(command,409)
                self.assertEqual(self.worker.poll(),"verify")
                self.worker.run_action("verify")
                self.assertEqual((await send(req))["completed"],status["ticket"])
                with patch.object(protection,"_live_store",return_value=None):
                    unconfigured=await send(req)
                    self.assertEqual(unconfigured["level"],"unconfigured")
                self.assertFalse((source/"private-r7").exists())
        asyncio.run(run())


if __name__=="__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        sandbox.cleanup()
