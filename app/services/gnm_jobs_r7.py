"""Owner-only durable receipts and atomic activation, separate from replaceable packs.

Each request is bound to one process-local session, generation and source. No
private image is serialized to the journal. Losing an in-flight job never
replays it. The accepted result and the active package pointer share a durable
transaction with their respective receipts.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
import time
import uuid
from pathlib import Path

from ..config import settings
from . import backups, gnm_packs_r7 as packs, private_store as storage, restore_io, workload_r7 as budget
from .gnm_packs_r7 import require

_guard = threading.RLock()
_live = {}
_start = uuid.uuid4().hex
MAX_TTL = 7200
KEYS = (*packs._OPTIONS, "refine")
INFLIGHT = ("accepted","running")
_ACTIVE = "catalog"
_LIMIT = 1024


def _directory():
    return settings.data_dir / "gnm-packs-r7"


def _box():
    from ..security import OWNER_CONTROL_TOKEN
    return storage.PrivateStore(settings.data_dir/"gnm-owner-r7","gnm_owner",
         hmac.digest(OWNER_CONTROL_TOKEN.encode(), b"vp3/gnm-owner-state/r7", "sha256"))


def _initialize():
    box = _box()
    if not box.control.exists():
        require(not _directory().exists(),"state_missing")
        storage._safe(settings.data_dir,directory=True)
        # An interrupted first start must leave the final name unclaimed.
        with budget.reserve("import",memory=8*budget.MIB,disk=2*budget.MIB):
            tmp=box.control.with_name("gnm-owner-init-"+uuid.uuid4().hex)
            tmp.mkdir(mode=0o700)
            initial=dict(active={},latest=None,accepted=None)
            with storage._open(tmp,create=True) as db:
                box._put(db,_ACTIVE,storage._json(initial))
            with storage._open(tmp) as db:
                require(_get(box,db,_ACTIVE)==initial,"catalog_unverified")
            restore_io.move(tmp,box.control)
    return box


def _get(box,db,key):
    return json.loads(box._get(db,key))


def _put(box,db,key,value):
    box._put(db,key,storage._json(value),mutable=True)


def _public(row):
    return {key:row[key] for key in ("id","pack","task","state","reason","bytes","deadline","started",
                                    "finished","attempt","revision","claim","disk","memory")}


def _lookup(box,db,key):
    if not db.execute("SELECT 1 FROM sealed WHERE slot=?",(key,)).fetchone():
        return None
    return _get(box,db,key)


def _end(row,state,reason=None):
    row.update(state=state, reason=reason, finished=int(time.time()))


def _repair(box,db,index):
    if not index["latest"]:
        return
    old = _get(box,db,index["latest"])
    if old["state"] in INFLIGHT and old["id"] not in _live:
        # A process restart invalidates both the claim and consent to publish.
        _end(old,"unresolved","restart_review")
        _put(box,db,old["id"],old)
    if old["state"]=="awaiting_approval" and (old["session"]!=_start or time.time()>=old["deadline"]):
        _end(old,"expired","approval_expired")
        _put(box,db,old["id"],old)
        db.execute("DELETE FROM sealed WHERE slot=?",("proposal/"+old["id"],))


def _session_ok(row):
    return row["session"]==_start and row["deadline"]>time.time()


def _root(key):
    require(re.fullmatch("[0-9a-f]{32}",key))
    return _directory()/key


def _plan(pack):
    plan=packs.descriptor(pack)
    result={k:v for k,v in plan.items() if k!="rows"}
    if "disk" in plan:
        result["free_required"]=plan["disk"]+128*budget.MIB
    return result


def status():
    plans=[_plan(k) for k in KEYS]
    index=dict(active={},latest=None,accepted=None)
    job=None
    with _guard:
        if _box().control.exists():
            box=_box()
            with storage._open(box.control,write=True) as db:
                index=_get(box,db,_ACTIVE)
                _repair(box,db,index)
                if index["latest"]:
                    job=_public(_get(box,db,index["latest"]))
                    if job["id"] in _live:
                        if job["state"] not in INFLIGHT:
                            job["state"]="finishing"
                        else:
                            job.update(_live[job["id"]][2])
    for plan in plans:
        current=index["active"].get(plan["pack"])
        plan["active"]=current and {k:current[k] for k in ("generation","version","verified","revision")}
    return dict(plans=plans,job=job,accepted=index["accepted"],load=budget.status())


def capability():
    """Package evidence for the authenticated owner connection. No fit or subject activity."""
    if not _guard.acquire(blocking=False):
        return {}
    try:
        if not (settings.data_dir/"gnm-owner-r7").exists():
            return {}
        box=_box()
        with storage._open(box.control) as db:
            index=_get(box,db,_ACTIVE)
            summary={"version":packs.VERSION,"verified":{}}
            for name,info in index["active"].items():
                if name in packs._OPTIONS and info["version"]==packs.VERSION:
                    summary["verified"][name]=int(info["verified"])
            if index["latest"]:
                job=_get(box,db,index["latest"])
                if job["task"]=="install":
                    summary["state"]=job["state"] if job["id"] in _live or job["state"] not in INFLIGHT else "unresolved"
                    summary["pack"]=job["pack"]
                    if job["id"] in _live:
                        summary["percent"]=min(99,int(job["bytes"]*100/job["download"]))
            return {"gnm_install_r7":summary}
    except Exception:
        return {}
    finally:
        _guard.release()


def _publish(box, record, sample, check, stamp=None):
    # The only commit of a new generation. The older copy remains usable if
    # validation, the process, or the report fails on either side.
    with backups.RESTORE_LOCK, _guard, storage._open(box.control,write=True) as db:
        index=_get(box,db,_ACTIVE)
        old=_get(box,db,record["id"])
        current=index["active"].get(old["pack"])
        require(old["state"]=="running" and _session_ok(old) and index["latest"]==old["id"]
                and old["claim"]==record["claim"] and old["source"]==record["source"]
                and old["generation"]==(current or {}).get("generation"), "stale_request")
        check()
        if old["task"]=="install":
            require(sample.get("cpu") is True,"offline_sample_failed")
            index["active"][old["pack"]]=dict(generation=old["id"],version=packs.VERSION,
                verified=int(time.time()),revision=old["revision"],stamp=stamp)
            _end(old,"completed")
        elif old["task"]=="remove":
            index["active"].pop(old["pack"],None)
            _end(old,"completed")
        else:
            require(sample.get("points") and sample.get("edges"),"invalid_preview")
            _put(box,db,"proposal/"+old["id"],sample)
            _end(old,"awaiting_approval" if old["task"]=="fit" else "completed")
        _put(box,db,_ACTIVE,index)
        _put(box,db,old["id"],old)


def _retire(current):
    # Never delete the previous generation by its index alone. Unknown content
    # is isolated for owner review. Only retire a byte-identical managed tree.
    if current:
        import shutil
        old=_root(current["generation"])
        if packs.fingerprint(old,lambda:None)==current["stamp"]:
            shutil.rmtree(old)


def _work(row, plan, current, payload, revoked):
    box=_box()
    key=row["id"]
    task=row["task"]
    destination=None
    published=False
    try:
        # Byte and CPU progress are local-only and ephemeral. Only complete,
        # checksum-verified items advance the durable byte count.
        def report(**fields):
            with _guard:
                require(not revoked.is_set(),"canceled")
                _live[key][2].update(fields)
        def progress(n,*,received=None,phase=None):
            if received is not None or phase:
                report(received=n if received is None else received,phase=phase or "downloading")
                return
            with _guard,storage._open(box.control,write=True) as db:
                live=_get(box,db,key)
                require(live["state"] in INFLIGHT and live["claim"]==row["claim"],"canceled")
                live.update(bytes=n,state="running")
                _put(box,db,key,live)
        progress(0)
        if task=="install":
            report(phase="downloading",received=0)
        deadline=time.monotonic()+max(0,row["deadline"]-time.time())
        kind="install" if task in ("install","remove") else task
        with budget.reserve(kind,memory=row["memory"],disk=row["disk"]) as capacity:
            tick=0
            def check():
                nonlocal tick
                require(not revoked.is_set(),"canceled")
                require(_session_ok(row) and time.monotonic()<deadline,"expired")
                if time.monotonic()>=tick:
                    capacity()
                    tick=time.monotonic()+0.1
            check()
            stamp=None
            if task=="install":
                _directory().mkdir(exist_ok=True,mode=0o700)
                storage._safe(_directory(),directory=True)
                candidate=_root(key)
                # An existing folder is never ours, even with the same operation ID.
                candidate.mkdir(mode=0o700)
                identity=storage._safe(candidate,directory=True)
                destination=candidate
                stamp=packs.stage(destination,plan,check,progress)
                check()
                report(phase="verifying",received=plan["download"],step=0)
                def checkpoint(step,total):
                    report(step=step,steps=total)
                sample=packs.run(destination,row["pack"],"verify",{},check,progress=checkpoint)
                check()
                report(phase="rechecking")
                require(stamp==packs.fingerprint(destination,check),"sample_modified_install")
            elif task=="remove":
                sample={}
            else:
                root=_root(row["generation"])
                require(current["revision"]==plan["revision"] and
                        packs.fingerprint(root,check)==current["stamp"],"repair_required")
                sample=packs.run(root,row["pack"],task,payload,check)
            tick=0
            _publish(box,row,sample,check,stamp)
            published=True
            if task in ("install","remove"):
                try:
                    _retire(current)
                except Exception:
                    # No rewind of the committed pointer on housekeeping errors.
                    with _guard,storage._open(box.control,write=True) as db:
                        done=_get(box,db,key)
                        done["reason"]="retained_previous"
                        _put(box,db,key,done)
    except Exception as exc:
        with _guard,storage._open(box.control,write=True) as db:
            item=_get(box,db,key)
            if item["state"] in INFLIGHT:
                reason=str(exc) if isinstance(exc,(packs.Blocked,budget.Deferred)) else "verification_failed"
                state=("deferred" if isinstance(exc,budget.Deferred) else
                       reason if reason in ("expired","canceled") else "failed")
                _end(item,state,reason)
                _put(box,db,key,item)
    finally:
        payload.clear()
        if destination and not published:
            # Interrupted or ambiguous commits must never lose the active tree.
            try:
                with storage._open(box.control) as db:
                    active=(_get(box,db,_ACTIVE)["active"].get(row["pack"]) or {}).get("generation")
                if active!=key:
                    require(identity==storage._safe(destination,directory=True),"staging_changed")
                    import shutil
                    shutil.rmtree(destination)
            except Exception:
                pass
        # A retry may claim the disk reserve only after staging cleanup.
        with _guard:
            _live.pop(key,None)


def submit(request):
    require(set(request)=={"action","id","pack","revision","generation","payload"},"invalid_request")
    key,task,pack,payload=(request[x] for x in ("id","action","pack","payload"))
    require(isinstance(key,str) and re.fullmatch("[a-f0-9]{32}",key) and type(payload) is dict
            and task in ("install","remove","preview","fit"),"invalid_request")
    plan=packs.descriptor(pack)
    require(plan["supported"] and plan["revision"]==request["revision"], "unsupported_revision")
    if task=="fit":
        require(pack=="likeness" and set(payload)=={"image","consent"} and payload["consent"] is True
                and isinstance(payload["image"],str) and 0<len(payload["image"])<=5592408,"consent_required")
    elif task=="preview":
        require(pack in ("avatar","expression") and set(payload)=={"pose"}
                and payload["pose"] in ("wave","neutral","bend"),"invalid_pose")
    else:
        require(not payload,"unexpected_input")
    with backups.RESTORE_LOCK, _guard:
        box=_initialize()
        source=hmac.digest(_source_key(),storage._json(request),"sha256").hex()
        with storage._open(box.control,write=True) as db:
            index=_get(box,db,_ACTIVE)
            _repair(box,db,index)
            previous=_lookup(box,db,key)
            if previous:
                require(previous["source"]==source,"operation_conflict")
                return _public(previous)
            require(not _live,"job_busy")
            require(db.execute("SELECT COUNT(*) FROM sealed").fetchone()[0]<_LIMIT,"history_full")
            if index["latest"]:
                prior=_get(box,db,index["latest"])
                require(prior["state"]!="awaiting_approval","review_first")
                if prior["task"]=="preview":
                    db.execute("DELETE FROM sealed WHERE slot=?",("proposal/"+prior["id"],))
            current=index["active"].get(pack)
            require(request["generation"]==(current or {}).get("generation")
                    and (task=="install" or current),"stale_request")
            now=int(time.time())
            row=dict(id=key, pack=pack, task=task, revision=plan["revision"], source=source,
                     generation=request["generation"], session=_start, claim=uuid.uuid4().hex, attempt=1,
                     started=now, deadline=now+(MAX_TTL if task=="install" else 600), bytes=0, finished=None,
                     state="accepted", reason=None, download=plan["download"], disk=plan["disk"] if task=="install" else 0,
                     memory=plan["memory"] if task!="remove" else 0)
            _put(box,db,key,row)
            index["latest"]=key
            _put(box,db,_ACTIVE,index)
        revoke=threading.Event()
        args=(row,plan,current,{k:v for k,v in payload.items() if k!="consent"},revoke)
        thread=threading.Thread(target=_work,args=args,name="gnm-local-job",daemon=True)
        _live[key]=(revoke,thread,{})
        try:
            thread.start()
        except BaseException:
            _live.pop(key)
            raise
        return _public(row)


def _source_key():
    from ..security import OWNER_CONTROL_TOKEN
    return hmac.digest(OWNER_CONTROL_TOKEN.encode(),b"gnm/r7/request", "sha256")


def decide(action,key):
    require(isinstance(key,str) and re.fullmatch("[a-f0-9]{32}",key),"invalid_request")
    box=_box()
    # Invalidate a prior session even if the following action is refused.
    with _guard, storage._open(box.control,write=True) as db:
        _repair(box,db,_get(box,db,_ACTIVE))
    with backups.RESTORE_LOCK, _guard, storage._open(box.control,write=True) as db:
        index=_get(box,db,_ACTIVE)
        if action=="accepted":
            require(key==index["accepted"],"no_accepted_fit")
            return _get(box,db,"accepted/"+key)
        require(index["latest"]==key,"stale_request")
        item=_get(box,db,key)
        if action=="cancel" and key in _live and item["state"] in INFLIGHT:
            _live[key][0].set()
            _end(item,"canceled","canceled")
        elif action=="view":
            require(item["task"] in ("preview","fit") and item["state"] in ("completed","awaiting_approval")
                    and _session_ok(item),"expired")
            return _get(box,db,"proposal/"+key)
        elif action=="accept" and item["state"]=="completed" and key==index["accepted"]:
            return _public(item)
        else:
            require(action in ("accept","discard") and item["state"]=="awaiting_approval","stale_request")
            if action=="accept":
                with budget.reserve("import", memory=16*budget.MIB, disk=2*budget.MIB):
                    require(_session_ok(item) and index["active"]["likeness"]["generation"]==item["generation"],
                            "expired")
                    _put(box,db,"accepted/"+key,_get(box,db,"proposal/"+key))
                    index["accepted"]=key
                    _put(box,db,_ACTIVE,index)
            db.execute("DELETE FROM sealed WHERE slot=?",("proposal/"+key,))
            _end(item,"completed" if action=="accept" else "discarded")
        _put(box,db,key,item)
        return _public(item)


def shutdown():
    with _guard:
        busy=list(_live.values())
        for event,_,_ in busy:
            event.set()
    for _,thread,_ in busy:
        thread.join(timeout=35)
