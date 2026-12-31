"""R7 pp.48-50. Exercise native admission, authority, receipts and model choice.

The Cloud audience is simulated in a separate, disposable SQLite database.
Only synthetic text preparation runs. No browser, external service, device or
model is needed. Optional evidence contains identifiers and decisions only.
"""
from contextlib import closing, nullcontext
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time
from unittest import TestCase, main

import local_executor_r7 as local
import private_store_r7 as private
from app.database import db
from app.services import https_bridge_session as sessions, knowledge, private_media_policy
from app.services.workload_r7 import reserve

# Role IDs and approved synthetic preparation tasks, in R7 order.
ROLES = {
    "ob1": "rank local project evidence",
    "brainstorm": "compare two draft captions",
    "research": "rank selected passages with citations",
    "tasks": "extract tentative personal tasks",
    "planning": "suggest an open meeting time",
    "education": "review practice answers",
    "curiosity": "identify a project question",
    "annotation": "summarize a selected highlight",
    "mission": "review a checkpoint",
    "profile": "draft from explicitly public materials",
    "gmail": "draft a reply to an approved excerpt",
    "operator": "suggest a follow-up after a completed call",
    "transcripts": "summarize an approved transcript",
    "connected-sites": "compare site snapshots",
    "github": "review a selected diff",
    "coding": "propose a patch from a test report",
    "app-suggestions": "rank workflow ideas",
    "canvas": "review a project preview",
    "development": "compare trial logs",
    "hardware": "summarize approved device diagnostics",
    "media": "review a creator mix description",
    "production": "prepare a shot list",
    "video": "review a scene list",
    "image-generator": "draft a brief from approved inputs",
    "eyes": "summarize an approved still description",
    "location": "suggest stops from permitted trip notes",
    "commerce": "summarize an order report",
    "advertising": "compare campaign variations",
    "marketing": "draft revisions from approved reports",
}
CASES = ("normal", "pc_offline", "missing_capability", "lost_receipt",
         "wrong_account", "revoked_permission")
URL = "https://127.0.0.1:8912/relay"


class RoleWorkload(TestCase):
    @classmethod
    def setUpClass(cls):
        local.Local.setUpClass()
        cls.addClassCleanup(local.Local.tearDownClass)
        cls.pc = local.Local()
        cls.pc.setUp()
        cls.session = secrets.token_urlsafe(40)
        sessions.save_https_session(URL, cls.session)
        cls.app_id = local.pairing.authenticate(cls.pc.token)["id"]
        cls.base = Path(local.home.name).resolve()

    def _set_chat(self, allowed):
        with db() as conn:
            changed = conn.execute(
                "UPDATE app_permissions SET allowed=? WHERE permission='agent.chat' AND paired_app_id=?",
                (int(allowed), self.app_id))
            self.assertEqual(changed.rowcount, 1)

    def _settle(self, jobs):
        self.assertTrue(jobs._BUSY.acquire(timeout=10))
        jobs._BUSY.release()

    def _shared(self, cloud, role, case):
        account = "other" if case == "wrong_account" else "owner"
        if case == "revoked_permission":
            cloud.execute("UPDATE records SET approved=0, revision=revision+1 WHERE role=?", (role,))
        rows = cloud.execute("""SELECT id FROM records WHERE role=? AND account=?
                             AND audience='shared' AND approved=1 AND revision=1""",
                             (role, account)).fetchall()
        allowed = case not in {"wrong_account", "revoked_permission"}
        self.assertEqual(rows, [("shared-"+role,)] if allowed else [])
        # A separate publication grant is always required, even for a completed draft.
        self.assertIsNone(cloud.execute("""SELECT id FROM records WHERE role=? AND account=?
                         AND approved=1 AND publish=1""", (role, account)).fetchone())
        return rows[0][0] if rows else None

    def _observe(self, cloud, store, role, case, pressure):
        capability = {"commerce": "commerce.review_next_action",
                      "operator": "scheduling.prepare_followup",
                      "planning": ("calendar.review_conflict" if case in ("normal","pc_offline")
                                   else "calendar.prepare_commitment")}.get(role, "agent.next_action")
        # Keep an old client request for denial checks, then read live content only if authorized.
        message = ROLES[role]
        before = len(self.pc.server.used)
        denied = case in {"pc_offline", "wrong_account", "revoked_permission"}
        evidence = dict(role=role, condition=case, recovery=pressure, executor=None,
                        receipt=None, decision=None, permission_revision=1, pause=None)
        gate = reserve("recovery", memory=1048576, disk=1048576, cpu=1) if pressure else nullcontext()
        with gate:
            if case == "revoked_permission":
                store.fence(generation=1, revoke="me")
                self._set_chat(False)
            elif case == "wrong_account":
                # Another account with its own live session cannot use the first account's proof.
                sessions.save_https_session(URL, secrets.token_urlsafe(40))
            elif case == "pc_offline":
                sessions.clear_https_session()
            elif case == "missing_capability":
                self.pc.server.installed = [local.DEFAULT]
            try:
                evidence["shared_record"] = self._shared(cloud, role, case)
                evidence["permission_revision"] = store.status()["permission"]
                self.assertEqual(evidence["permission_revision"], 2 if case=="revoked_permission" else 1)
                if case in ("wrong_account", "revoked_permission"):
                    profile = "other" if case=="wrong_account" else "me"
                    self.assertRaises(private.Refused, store.read, role, profile, now=int(time.time()))
                elif case != "pc_offline":
                    data, receipt = store.read(role, "me", now=int(time.time()))
                    message = data["data"]["content"]
                    self.assertEqual(message, ROLES[role])
                    self.assertEqual(receipt["permission"], evidence["permission_revision"])
                request, jobs = self.pc.worker(capability, session=self.session, message=message)
                submitted = request()
                if denied:
                    self.assertFalse(submitted["ok"])
                    self.assertFalse(request("worker.status")["ok"])
                    self.assertEqual(before, len(self.pc.server.used))
                    evidence["decision"] = "hold" if case=="pc_offline" else "denied"
                    return evidence
                accepted = submitted["payload"]
                self.assertEqual(accepted["state"], "accepted")
                self._settle(jobs)
                if pressure:
                    waiting = request()["payload"]
                    self.assertEqual(waiting["state"], "accepted")
                    self.assertEqual(waiting["pause_reason"], "recovery_active")
                    self.assertEqual(waiting["operation_id"], accepted["operation_id"])
                    self.assertEqual(before, len(self.pc.server.used))
                    evidence["pause"] = waiting["pause_reason"]
            finally:
                if denied:
                    sessions.save_https_session(URL, self.session)
                if case == "revoked_permission":
                    self._set_chat(True)
        try:
            if pressure:
                # Fresh authorized lookup resumes only never-dispatched work.
                self.assertEqual(request("worker.status", attempt=2)["payload"]["state"], "accepted")
                self._settle(jobs)
            if case == "lost_receipt":
                request("worker.status", attempt=3)  # drop delivery, then reconcile
            result = request("worker.status", attempt=4)["payload"]
            self.assertEqual(result["operation_id"], accepted["operation_id"])
            self.assertEqual(result["grant_revision"], accepted["grant_revision"])
            self.assertEqual(result["executor"], "homeserver")
            self.assertNotIn("synthetic-private-result", str(result))
            self.assertNotIn(message, str(result))
            self.assertEqual(request()["payload"], result)
            if case == "missing_capability":
                self.assertEqual(result["state"], "unavailable")
                self.assertEqual(before, len(self.pc.server.used))
                self.assertNotIn("model", result)
            else:
                self.assertEqual(result["state"], "completed")
                self.assertEqual(self.pc.server.used[before:], [local.PICK])
                self.assertEqual(result["model"], local.PICK)
                self.assertFalse(result["fallback"])
            evidence.update(executor=result["executor"], decision=result["state"],
                            receipt=result["operation_id"])
            return evidence
        finally:
            self.pc.server.installed = [local.DEFAULT, local.PICK]

    def test_roles(self):
        evidence = []
        self.assertEqual(len(ROLES), 29)
        for pressure in (False, True):
            with closing(sqlite3.connect(":memory:")) as cloud:
                cloud.execute("""CREATE TABLE records(id PRIMARY KEY,role,account,audience,
                              approved,revision,publish)""")
                for role, task in ROLES.items():
                    cloud.executemany("INSERT INTO records VALUES (?,?,?,?,1,1,0)",
                                      [("shared-"+role,role,"owner","shared"),
                                       ("private-"+role,role,"owner","private")])
                    store,_ = private.fixture(self.base / f"roles-{pressure}" / role, "local")
                    receipt = store.save(**private.turn(record=role, files={},
                                          data={"content":task, "turn":"turn1"}))
                    self.assertEqual(receipt["status"], "saved_locally")
                    for case in CASES:
                        with self.subTest(role=role, condition=case, pressure=pressure):
                            evidence.append(self._observe(cloud, store, role, case, pressure))
        self.assertEqual(len({(r["role"],r["condition"],r["recovery"]) for r in evidence}), 348)
        self.assertEqual(sum(bool(r["pause"]) for r in evidence), 87)
        self.assertEqual(len({r["receipt"] for r in evidence if r["receipt"]}), 174)
        self.assertEqual(sum(r["decision"]=="completed" for r in evidence), 116)
        report = os.environ.get("VP3_ROLE_TEST_EVIDENCE")
        if report:
            with open(report, "x", encoding="utf-8") as output:
                json.dump(evidence, output)
        print("174 role cases × 2 loads. 87 deferrals, 116 single completions, no fallback.")

    def test_dependency_and_private_exclusions(self):
        before = len(self.pc.server.used)
        with db() as conn:
            messages = conn.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0]
        source = knowledge.create_knowledge_item("Approved creator notes","note",
                                                 "Copperchime opening shot at dawn")
        draft = None
        for role in ("ob1", "research", "brainstorm"):
            task = ROLES[role]
            if role == "research":
                matches = knowledge.list_knowledge("Copperchime")
                self.assertEqual([record["id"] for record in matches], [source["id"]])
                self.assertIn("Copperchime", matches[0]["snippet"])
                task += " " + matches[0]["snippet"]
            elif role == "brainstorm":
                self.assertEqual(draft,"synthetic-private-result")
                task += " " + draft
                self.pc.server.installed = [local.DEFAULT]
            request, jobs = self.pc.worker("agent.next_action", message=task, session=self.session)
            self.assertEqual(request()["payload"]["state"], "accepted")
            self._settle(jobs)
            result = request("worker.status")["payload"]
            self.assertEqual(result["state"], "unavailable" if role=="brainstorm" else "completed")
            self.assertTrue({"publish","approve","result"}.isdisjoint(result))
            if role == "research":
                # Only the synthetic Windows owner inspects the sealed answer.
                session, grant = jobs._active_grant(self.pc.token)
                draft = jobs._read(jobs._store(session), result | {"capability":"agent.next_action"}, grant)["result"]
        self.pc.server.installed = [local.DEFAULT, local.PICK]
        self.assertEqual(self.pc.server.used[before:], [local.PICK, local.PICK])
        for name in ("owned.vp3", "renamed.wav"):
            path = self.base / name
            path.write_bytes(b"VP3M-synthetic")
            self.assertFalse(private_media_policy.public_file(path))
            self.assertFalse(private_media_policy.public_index_item(self.base,name))
            self.assertRaises(knowledge.KnowledgeImportError,knowledge.ingest_document,
                              "renamed.txt","text/plain",path.read_bytes())
        self.assertEqual(knowledge.list_knowledge("VP3M"),[])
        with db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0], messages)
        store,_ = private.fixture(self.base/"no-reaction", "local")
        self.assertRaises(private.Refused, store.save, **private.turn(data={"reaction": "excluded"}))
        self.assertEqual(store.status()["sequence"], 0)


if __name__ == "__main__":
    main(verbosity=2)
