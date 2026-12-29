"""Authenticated HTTPS worker adapter for bounded, read-only preparation.

No tools, checkout, transport credentials, browser state or provider fallback.
Cloud owns the outer workflow lease. An interrupted local run stays unresolved
until the original operation is inspected. Only a fresh lookup may resume
work deferred before provider dispatch.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import shutil
import threading
import time

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ..config import settings
from . import private_store as storage,providers
from .https_bridge_session import SESSION_LOCK,load_https_session
from .local_executor_r7 import Route
from .pairing import authenticate
from .workload_r7 import reserve, Deferred

CAPABILITIES=frozenset(("agent.next_action","calendar.review_conflict","calendar.prepare_commitment",
                         "scheduling.prepare_followup","commerce.review_next_action"))
_IDS=("operation_id","source_revision","grant_revision")
_BUDGET=dict(memory=256*1024**2,disk=16*1024**2,cpu=1,gpu=0)
_BUSY=threading.Lock()
_active=None


def _require(ok):
    if not ok:
        raise ValueError("Unverified worker request")


def _active_grant(token):
    app=authenticate(token)
    session=load_https_session()
    _require(app and app.get("app_key")=="vp3" and "agent.chat" in app["permissions"] and session)
    return session,storage._digest(storage._json(app))


def _validate(op,body,session):
    submit=op=="worker.submit"
    _require(op in ("worker.submit","worker.status"))
    _require(set(body)==set(_IDS)|{"capability","expires_at","attempt","proof"}|
             ({"instruction","execution_r7"} if submit else set()))
    _require(all(isinstance(body[k],str) and re.fullmatch(r"[a-f0-9]{64}",body[k]) for k in (*_IDS,"proof")))
    _require(body["capability"] in CAPABILITIES and type(body["expires_at"]) is int
             and 0<body["expires_at"]-time.time()<=120 and type(body["attempt"]) is int and body["attempt"]>0)
    data="|".join([op,*[body[k] for k in _IDS],str(body["attempt"]),str(body["expires_at"])])
    key=hashlib.sha256(session["session_token"].encode()).hexdigest().encode()
    _require(hmac.compare_digest(body["proof"],hmac.digest(key,data.encode(),"sha256").hex()))
    if submit:
        _require(body["attempt"]==1 and type(body["instruction"]) is str and 0<len(body["instruction"])<=16000)
        choice=body["execution_r7"]
        _require(type(choice) is dict and set(choice)=={"model","provider"} and choice["provider"]=="ollama")
        source="\n".join([body["capability"],choice["model"] or "",body["instruction"]])
        _require(body["source_revision"]==hashlib.sha256(source.encode()).hexdigest())


def _store(session):
    key=HKDF(algorithm=hashes.SHA256(),length=32,salt=None,
             info=b"vp3/worker-r7/local-receipt").derive(session["session_token"].encode())
    return storage.PrivateStore(settings.data_dir/"worker-r7","local_worker",key)


def _check_space():
    from .restore_runtime import ACTIVE, RESTRICTED
    _require(not any((settings.restore_dir/name).exists() for name in (ACTIVE,RESTRICTED,"pending",".pending-before-stage")))
    _require(shutil.disk_usage(settings.data_dir).free>=128*1024*1024)


def _read(store,body,grant):
    with storage._open(store.control) as db:
        if not db.execute("SELECT 1 FROM sealed WHERE slot=?",(body["operation_id"],)).fetchone():
            return None
        record=json.loads(store._get(db,body["operation_id"]))
    _require(all(record[k]==body[k] for k in (*_IDS,"capability")) and grant==record["app"])
    return record


def _write(store,record,*,create=False,new=False):
    if create:
        store.control.mkdir(mode=0o700)
    with storage._open(store.control,create=create,write=True) as db:
        store._put(db,record["operation_id"],storage._json(record),mutable=not new)


def _run(store,record,token,authority,deadline):
    global _active
    def authorized():
        _require(time.monotonic()<deadline and time.time()<record["expires_at"]
                 and _active_grant(token)==authority)
        _check_space()
    try:
        # Inventory and generation happen off the bridge thread. Reserve
        # the worker process budget separately from the user's model host.
        _require(record["budget"]==_BUDGET)
        with reserve("worker",**_BUDGET) as check:
            with SESSION_LOCK:
                authorized()
                check()
                instruction=record.pop("instruction")
                choice=record.pop("execution_r7")
                record.pop("pause_reason",None)
                record["state"]="running"
                _write(store,record)
            route=Route.resolve(choice)
            authorized()
            check()
            response=route.generate([{"role":"system","content":
                "Prepare a read-only local recommendation. Do not take, send or claim any external action."},
                {"role":"user","content":instruction}])
            _require(not response["tool_calls"] and 0<len(response["content"])<=32000)
            with SESSION_LOCK:
                authorized()
                check()
                _write(store,{**record,"state":"completed","result":response["content"],
                              "receipt":route.receipt(response["usage"])})
    except Deferred as exc:
        # Never move a started action back into the waiting queue.
        if record["state"]=="accepted":
            reason=str(exc)
            reason=reason if re.fullmatch(r"[a-z_]{1,48}",reason) else "resource_limit"
            if reason!=record.get("pause_reason"):
                _write(store,{**record,"pause_reason":reason})
    except providers.ProviderError:
        _write(store,{**record,"state":"unavailable"})
    except Exception:
        # The running marker is itself durable. No automatic replay if
        # storage or authority failed between execution and confirmation.
        pass
    finally:
        _active=None
        _BUSY.release()


def _start(store,record,token,authority,*,new=False,create=False):
    global _active
    _check_space()
    if not _BUSY.acquire(False):
        return False
    try:
        if new:
            _write(store,record,create=create,new=True)
        _active=record["operation_id"]
        deadline=time.monotonic()+max(0,record["expires_at"]-time.time())
        threading.Thread(target=_run,name="vp3-local-preparation",daemon=True,
                         args=(store,record.copy(),token,authority,deadline)).start()
    except Exception:
        _active=None
        _BUSY.release()
        raise
    return True


def handle(op,body,token):
    with SESSION_LOCK:
        authority=_active_grant(token)
        session,grant=authority
        _validate(op,body,session)
        store=_store(session)
        base={k:body[k] for k in _IDS}|{"executor":"homeserver"}
        exists=store.control.exists()
        saved=_read(store,body,grant) if exists else None
        if saved is not None:
            state=saved["state"]
            if state=="running" and _active!=body["operation_id"]:
                state="unresolved"
            if state=="accepted" and _active is None:
                if not saved["received_at"]<=time.time()<saved["expires_at"]:
                    state="expired"
                    _write(store,{k:v for k,v in saved.items()
                                  if k not in ("instruction","execution_r7","pause_reason")}|{"state":state})
                elif op=="worker.status":
                    # Only an authorized lookup can resume deferred work.
                    # The original source, grant, model and deadline survive.
                    _start(store,saved,token,authority)
            pause={"pause_reason":saved["pause_reason"]} if state=="accepted" and saved.get("pause_reason") else {}
            return base|{"state":state}|pause|saved.get("receipt",{})
        if op=="worker.status":
            return base|{"state":"unresolved"}
        record=base|dict(capability=body["capability"],app=grant,state="accepted",attempt=body["attempt"],budget=_BUDGET,
                         instruction=body["instruction"],execution_r7=body["execution_r7"],
                         received_at=int(time.time()),expires_at=body["expires_at"])
        admitted=_start(store,record,token,authority,new=True,create=not exists)
        return base|{"state":"accepted" if admitted else "unavailable"}
