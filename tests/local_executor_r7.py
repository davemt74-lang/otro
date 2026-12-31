"""A loopback-only Ollama protocol fixture. Never uses a provider, customer profile or real model."""
import json
import hashlib
import hmac
import secrets
import time
from unittest.mock import patch
import os
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
import threading
from unittest import TestCase,main

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
home=tempfile.TemporaryDirectory()
os.environ["HOMESERVER_DATA_DIR"]=home.name
from app.config import settings
from app.database import initialize_database
from app.services import adaptive_model_inventory_v1 as inventory, providers, remote_bridge, pairing
from app.services.local_executor_r7 import Route
from app.delegation_api import compatible_chat,DelegationRequest

DEFAULT="stock:a"
PICK="second:b"
EXACT={"provider":"ollama","model":PICK}
MESSAGES=[{"role":"user","content":"Synthetic worker input."}]


class Fixture(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def do_GET(self):
        srv=self.server
        if self.path not in ("/api/ps","/api/tags"):
            self.send_error(404)
            return
        names=srv.installed if self.path=="/api/tags" else srv.running
        rows=[dict(name=n,model=n,size=999,digest=("a" if n==DEFAULT else "b")*64)
              for n in names]
        if srv.swapped and self.path=="/api/ps":
            rows=[dict(x,digest="c"*64) for x in rows]
        self.send_json({"models":rows})

    def do_POST(self):
        srv=self.server
        data=json.loads(self.rfile.read(int(self.headers["content-length"])))
        if self.path=="/api/show":
            response=dict(details=dict(format="gguf"),model_info={"general.architecture":"fixture"},
                          capabilities=["completion"])
            response.update(srv.meta)
        elif self.path=="/api/chat":
            srv.used.append(data["model"])
            response=dict(model=data["model"],done=True,message=dict(role="assistant",content="synthetic-private-result"),
                          prompt_eval_count=7,eval_count=3)
            response.update(srv.returned)
        else:
            self.send_error(404)
            return
        self.send_json(response)

    def send_json(self,data):
        result=json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(result)))
        self.end_headers()
        self.wfile.write(result)


class Local(TestCase):
    @classmethod
    def setUpClass(cls):
        if settings.data_dir.resolve()!=Path(home.name).resolve():
            raise RuntimeError("This test must use its own disposable HomeServer directory.")
        initialize_database()
        r=pairing.create_pairing_request("vp3","H5 test",["agent.chat"])
        pairing.approve_pairing_request(r["request_id"])
        cls.token=r["claim_token"]
        cls.server=ThreadingHTTPServer(("127.0.0.1",0),Fixture)
        cls.url="http://127.0.0.1:"+str(cls.server.server_port)
        threading.Thread(target=cls.server.serve_forever,daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        home.cleanup()

    def setUp(self):
        providers.save_ollama(self.url,DEFAULT,True)
        self.server.installed=[DEFAULT,PICK]
        self.server.running=[PICK]
        self.server.meta={}
        self.server.used=[]
        self.server.returned={}
        self.server.swapped=False

    def infer(self,choice=EXACT):
        return remote_bridge.dispatch_remote_request("agent.infer.local",
            dict(messages=MESSAGES,execution_r7=choice),self.token)

    def test_guarded_legacy_poll_requires_an_intact_exact_request(self):
        exact=dict(messages=MESSAGES,execution_r7=EXACT)
        def dispatch(body,op="agent.infer.local"):
            return remote_bridge.dispatch_remote_request(op,body,self.token)
        for malformed in (None,[],{},dict(messages=MESSAGES),dict(_exact_model_r7=exact,**exact)):
            with self.assertRaises(remote_bridge.RemoteBridgeError):
                dispatch({"_exact_model_r7":malformed})
        with self.assertRaises(remote_bridge.RemoteBridgeError):
            dispatch({"_exact_model_r7":exact,"messages":MESSAGES})
        with self.assertRaises(remote_bridge.RemoteBridgeError):
            dispatch({"_exact_model_r7":{"message":"Test"}},"agent.chat")
        self.assertFalse(self.server.used)
        result=dispatch({"_exact_model_r7":exact})
        self.assertEqual(result["payload"]["model"],PICK)
        self.assertEqual(self.server.used,[PICK])

    def test_manual_and_automatic_have_independent_proof(self):
        self.assertEqual(inventory.collect_inventory()["chat_selection_v1"],[DEFAULT,PICK])
        request=DelegationRequest(message="Test owner",external_conversation_id="vp3:11",
            delegation={"name":"Test"},chat_model_v1=PICK,cloud_allowed=False)
        owner=compatible_chat(request,pairing.authenticate(self.token))
        self.assertEqual(owner["chat_model_v1"],PICK)
        auto=self.infer()["payload"]
        self.assertTrue(auto["stateless"])
        for result in [owner,auto]:
            self.assertEqual(result["model"],PICK)
            self.assertEqual(result["requested_model"],PICK)
            self.assertEqual(result["provider"],"ollama")
            self.assertEqual(result["usage"]["total_tokens"],10)
            self.assertEqual(result["compute_source"],"homeserver_local")
            self.assertEqual(result["cloud_tokens_debited"],0)
            self.assertFalse(result["fallback"])
        self.assertEqual(self.server.used,[PICK,PICK])
        self.server.installed=[DEFAULT]
        self.assertFalse(self.infer()["ok"])
        self.assertEqual(self.server.used,[PICK,PICK])

    def worker(self,capability,pick=EXACT,*,message="prepare this draft",session=None):
        from app.services import worker_executor_r7 as jobs,https_bridge_session as sessions
        token=session or secrets.token_urlsafe(40)
        if session is None:
            sessions.save_https_session("https://127.0.0.1:8912/relay",token)
        source=hashlib.sha256((capability+"\n"+pick["model"]+"\n"+message).encode()).hexdigest()
        operation,grant=secrets.token_hex(32),secrets.token_hex(32)
        def request(op="worker.submit",**changes):
            body=dict(operation_id=operation,source_revision=source,grant_revision=grant,
                      capability=capability,attempt=1,expires_at=int(time.time())+80)
            if op=="worker.submit":
                body.update(instruction=message,execution_r7=pick)
            body.update(changes)
            text="|".join([op,body["operation_id"],body["source_revision"],body["grant_revision"],
                           str(body["attempt"]),str(body["expires_at"])])
            key=hashlib.sha256(token.encode()).hexdigest().encode()
            body["proof"]=hmac.digest(key,text.encode(),"sha256").hex()
            return remote_bridge.dispatch_remote_request(op,body,self.token)
        return request,jobs

    def test_all_five_actions_and_immutable_private_receipts(self):
        from app.services.worker_executor_r7 import CAPABILITIES
        self.assertEqual(len(CAPABILITIES),5)
        for name in sorted(CAPABILITIES):
            request,jobs=self.worker(name)
            self.assertEqual(request()["payload"]["state"],"accepted")
            self.assertTrue(jobs._BUSY.acquire(timeout=10))
            jobs._BUSY.release()
            status=request("worker.status",attempt=2)["payload"]
            self.assertEqual(status["state"],"completed")
            self.assertEqual(status["requested_model"],PICK)
            self.assertEqual(status["model"],PICK)
            self.assertFalse(status["fallback"])
            self.assertEqual(status["usage"]["total_tokens"],10)
            self.assertNotIn("synthetic-private-result",str(status))
            self.assertEqual(request()["payload"],status)
            self.assertFalse(request(instruction="altered")["ok"])
            self.assertFalse(request(expires_at=int(time.time())-1)["ok"])
            self.assertFalse(request(grant_revision=secrets.token_hex(32))["ok"])
        self.assertEqual(self.server.used,[PICK]*5)
        request,_=self.worker("calendar.commit")
        self.assertFalse(request()["ok"])
        ciphertext=jobs.storage._database(jobs.settings.data_dir/"worker-r7").read_bytes()
        self.assertNotIn(b"synthetic-private-result",ciphertext)
        self.assertNotIn(self.token.encode(),ciphertext)

    def test_lost_authority_pending_restore_and_removed_model(self):
        from app.services import https_bridge_session as sessions
        request,jobs=self.worker("agent.next_action")
        gate=threading.Event()
        entered=threading.Event()
        original=jobs.Route.generate
        def paused(*args,**kwargs):
            entered.set()
            gate.wait(5)
            return original(*args,**kwargs)
        with patch.object(jobs.Route,"generate",paused):
            self.assertEqual(request()["payload"]["state"],"accepted")
            self.assertTrue(entered.wait(5))
            self.assertEqual(request("worker.status")["payload"]["state"],"running")
            sessions.clear_https_session()
            gate.set()
            self.assertTrue(jobs._BUSY.acquire(timeout=10))
            jobs._BUSY.release()
            self.assertFalse(request("worker.status")["ok"])
        request,jobs=self.worker("agent.next_action")
        with patch.object(jobs.shutil,"disk_usage",return_value=type("Space",(),{"free":20})):
            self.assertFalse(request()["ok"])
        pending=jobs.settings.restore_dir/"pending"
        pending.mkdir(parents=True)
        try:
            self.assertFalse(request()["ok"])
        finally:
            pending.rmdir()
        self.server.installed=[DEFAULT]
        self.assertEqual(request()["payload"]["state"],"accepted")
        self.assertTrue(jobs._BUSY.acquire(timeout=10))
        jobs._BUSY.release()
        self.assertEqual(request("worker.status")["payload"]["state"],"unavailable")
        self.assertEqual(self.server.used,[PICK])

    def test_recovery_during_inference_is_not_replayed(self):
        from app.services.workload_r7 import reserve
        request,jobs=self.worker("agent.next_action")
        original=jobs.Route.generate
        def interrupted(*args,**kwargs):
            answer=original(*args,**kwargs)
            with reserve("recovery",memory=1048576,disk=1048576,cpu=1):
                pass
            return answer
        with patch.object(jobs.Route,"generate",interrupted):
            self.assertEqual(request()["payload"]["state"],"accepted")
            self.assertTrue(jobs._BUSY.acquire(timeout=10))
            jobs._BUSY.release()
        self.assertEqual(request("worker.status",attempt=2)["payload"]["state"],"unresolved")
        self.assertEqual(request()["payload"]["state"],"unresolved")
        self.assertEqual(self.server.used,[PICK])

    def test_deferred_work_cannot_extend_its_original_deadline(self):
        from app.services.workload_r7 import reserve
        request,jobs=self.worker("calendar.prepare_commitment")
        with reserve("recovery",memory=1048576,disk=1048576,cpu=1):
            self.assertEqual(request()["payload"]["state"],"accepted")
            self.assertTrue(jobs._BUSY.acquire(timeout=10))
            jobs._BUSY.release()
            self.assertEqual(request()["payload"]["pause_reason"],"recovery_active")
        with patch.object(jobs.time,"time",return_value=time.time()+100):
            self.assertEqual(request("worker.status",attempt=2)["payload"]["state"],"expired")
        self.assertEqual(request()["payload"]["state"],"expired")
        self.assertEqual(self.server.used,[])

    def test_disabled_provider_no_manual_automatic_or_worker_fallback(self):
        providers.save_ollama(self.url,DEFAULT,False)
        self.assertFalse(self.infer()["ok"])
        owner=DelegationRequest(message="Test owner",external_conversation_id="vp3:11",
            delegation={"name":"Test"},chat_model_v1=PICK,cloud_allowed=False)
        from fastapi import HTTPException
        with self.assertRaises((HTTPException,providers.ProviderError)):
            compatible_chat(owner,pairing.authenticate(self.token))
        request,jobs=self.worker("commerce.review_next_action")
        self.assertEqual(request()["payload"]["state"],"accepted")
        self.assertTrue(jobs._BUSY.acquire(timeout=10))
        jobs._BUSY.release()
        self.assertEqual(request("worker.status")["payload"]["state"],"unavailable")
        self.assertEqual(self.server.used,[])

    def test_bad_capability_never_sees_a_prompt(self):
        for bad in ({"remote_host":"invalid"},{"remote_model":"external"},{"capabilities":["embedding"]},
                    {"details":{}},{"model_info":{}}):
            self.server.meta=bad
            self.assertFalse(self.infer()["ok"])
        for bad in (dict(EXACT,provider="openai"),dict(EXACT,model="x:cloud"),{},None):
            self.assertFalse(self.infer(bad)["ok"])
        providers.save_ollama(self.url,DEFAULT,False)
        self.assertFalse(self.infer()["ok"])
        self.assertEqual(self.server.used,[])

    def test_wrong_actual_and_expired_proof(self):
        for bad in ({"model":DEFAULT},{"model":None},{"remote_host":"invalid"},{"done":False},{"eval_count":None}):
            self.server.returned=bad
            response=self.infer()
            self.assertFalse(response["ok"])
            self.assertNotIn("synthetic-private-result",str(response))
        self.server.returned={}
        self.server.swapped=True
        self.assertFalse(self.infer()["ok"])
        self.server.swapped=False
        route=Route.resolve(EXACT)
        self.server.installed=[]
        self.assertRaises(providers.ProviderError,route.generate,MESSAGES)


if __name__=="__main__":
    main(verbosity=2)
