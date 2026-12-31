"""Explicit local-owner entry to the private store. No bridge or device operations."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import secrets
import sqlite3
import time

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from .config import settings
from .services import owner_secret, private_store as storage

router = APIRouter(prefix="/api/v1/control/private-storage")
LIMIT = 2 * 1024 * 1024


def _existing(path: Path) -> bool:
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def _local(initialize=False, *, protected_paths=None, retained_key=None):
    # Only the offline owner command provides paths or recovery material.
    protected = protected_paths is not None
    if protected:
        if (not initialize or type(retained_key) is not bytes or len(retained_key) != 32
                or len(set(retained_key)) < 12 or len(protected_paths) != 2):
            raise storage.Refused("independent_key_required")
        from .services import protected_disks_r7 as disks
        disks.bind(settings.data_dir, protected_paths)
        for path in protected_paths:
            if any(path.iterdir()):
                raise storage.Refused("requires_empty_location")
    root = settings.data_dir / "private-r7"
    secret = settings.data_dir / "security" / "private-storage-r7.key"
    storage._safe(settings.data_dir, directory=True)
    if initialize:
        if _existing(root) or _existing(secret):
            raise storage.Refused("existing_installation")
        secret.parent.mkdir(mode=0o700, exist_ok=True)
        storage._safe(secret.parent, directory=True)
        root.mkdir(mode=0o700)
        (root / "authority").mkdir(mode=0o700)
        if not protected:
            (root / "records").mkdir(mode=0o700)
        key = retained_key if protected else secrets.token_bytes(32)
        # Independent of the bootstrap key. Loss or failed unlock is never
        # interpreted as permission to provision a replacement.
        encoded = owner_secret._protect_windows(key) if os.name == "nt" else key
        with os.fdopen(os.open(secret, os.O_CREAT | os.O_EXCL | os.O_WRONLY |
                              getattr(os,"O_BINARY",0), 0o600), "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        store = storage.PrivateStore(root / "authority","local_owner",key)
        if protected:
            store.initialize(protected_paths, level="protected")
        else:
            store.initialize([root / "records"])
        return store
    if not _existing(root) and not _existing(secret):
        return None
    storage._safe(root,directory=True)
    storage._safe(secret,directory=False)
    if secret.stat().st_size > 16384 or (os.name != "nt" and secret.stat().st_mode & 0o077):
        raise storage.Unavailable("check_owner_key")
    encoded = secret.read_bytes()
    key = owner_secret._unprotect_windows(encoded) if os.name == "nt" else encoded
    if len(key) != 32:
        raise storage.Unavailable("check_owner_key")
    return storage.PrivateStore(root / "authority","local_owner",key)


def _unique(entries):
    result = dict(entries)
    if len(result) != len(entries):
        raise storage.Refused("ambiguous_record")
    return result


def _shape(value, fields):
    if type(value) is not dict or set(value) != set(fields):
        raise storage.Refused("unsupported_fields")


def _text(value, limit):
    if not isinstance(value,str) or len(value)>limit or not value.strip():
        raise storage.Refused("invalid_text")


def _record(kind, data):
    if kind == "turn":
        _shape(data, ("thread","turn","text"))
        storage._identifier(data["thread"])
        storage._identifier(data["turn"])
        _text(data["text"],50000)
    elif kind == "pose":
        _shape(data, ("rig","pose","original"))
        storage._identifier(data["rig"])
        storage._identifier(data["pose"])
        _text(data["original"],1600000)
        original = json.loads(data["original"], object_pairs_hook=_unique)
        _shape(original, ("format","keys"))
        keys = original["keys"]
        if original["format"] != "vp3.poses.1" or not isinstance(keys,list) or not 1<=len(keys)<=120:
            raise storage.Refused("unknown_pose")
        for frame in keys:
            _shape(frame, ("pose","name","ms","smooth"))
            _text(frame["name"],32)
            points = frame["pose"]
            if (type(frame["ms"]) is not int or not 100<=frame["ms"]<=10000 or type(frame["smooth"]) is not bool
                    or type(points) is not list or len(points)!=53*7
                    or not all(type(x) in (int,float) and abs(x)<4 for x in points)
                    or any(abs(math.hypot(*points[i+3:i+7])-1)>.003 for i in range(0,len(points),7))):
                raise storage.Refused("invalid_pose")
    elif kind == "fit":
        # Only an explicitly accepted reference to a versioned local result.
        # No input samples, tracking features or general-purpose payload.
        _shape(data, ("fit","mapping","asset","accepted"))
        for name in ("fit","mapping","asset"):
            storage._identifier(data[name])
        if data["accepted"] is not True:
            raise storage.Refused("owner_acceptance_required")
    else:
        raise storage.Refused("unsupported_record_type")


def _dispatch(payload):
    action = payload.get("action")
    if action == "initialize":
        _shape(payload, ("action","level"))
        if payload["level"]!="local":
            raise storage.Refused("physical_qualification_required")
        return _local(True).status()
    store = _local()
    if action=="status":
        _shape(payload,("action",))
        return store.status() if store else {"level":"unconfigured","write_available":False,
                                            "backup_age_seconds":None,"zero_loss_certified":False}
    if not store:
        raise storage.Refused("select_destination_first")
    if action=="read":
        _shape(payload, ("action","record","profile"))
        value, receipt = store.read(payload["record"],payload["profile"],now=int(time.time()))
        if value["kind"] not in {"turn","pose","fit"}:
            raise storage.Refused("dedicated_reader_required")
        return {"data":value["data"],"receipt":receipt}
    if action not in {"save","delete"}:
        raise storage.Refused("unknown_action")
    _shape(payload,("action","operation","kind","record","profile","prior","generation","permission","level","data"))
    if payload["level"] not in ("local","protected"):
        return {"status":"pending","retain_source":True,"reason":"physical_qualification_required"}
    kind, record, data = payload["kind"],payload["record"],payload["data"]
    if kind not in ("turn","pose","fit"):
        raise storage.Refused("unsupported_record_type")
    if action=="save":
        _record(kind,data)
    else:
        _shape(data,())
    receipt = store.save(operation=payload["operation"],record=record,kind=kind,profile=payload["profile"],
                         actor="local_owner",generation=payload["generation"],permission=payload["permission"],
                         prior=payload["prior"],data=data,delete=action=="delete",required_level=payload["level"])
    return receipt


@router.post("")
async def private_storage(request: Request):
    # Also check the existing local owner session when mounted without the
    # desktop gateway. Never accept a remote app bearer or cross-site request.
    from .security import owner_session_matches
    host = request.headers.get("host","")
    headers = {"Cache-Control":"private, no-store","X-Content-Type-Options":"nosniff"}
    if (not request.client or request.client.host!="127.0.0.1"
            or host not in {f"127.0.0.1:{settings.port}",f"localhost:{settings.port}"}
            or request.headers.get("origin",f"http://{host}")!=f"http://{host}"
            or request.headers.get("sec-fetch-site","same-origin")!="same-origin"
            or not owner_session_matches(request.cookies.get("homeserver_owner"))
            or request.headers.get("x-vp3-local")!="storage-r7"
            or request.headers.get("content-type","").split(";")[0]!="application/json"):
        return JSONResponse({"status":"denied"},403,headers)
    try:
        body = bytearray()
        async for chunk in request.stream():
            if len(body)+len(chunk)>LIMIT:
                return JSONResponse({"status":"too_large","retain_source":True},413,headers)
            body.extend(chunk)
        payload = json.loads(body, object_pairs_hook=_unique)
        if not isinstance(payload,dict):
            raise ValueError
        result = await run_in_threadpool(_dispatch,payload)
        return JSONResponse(result,202 if result.get("status")=="pending" else 200,headers)
    except storage.Refused as exc:
        return JSONResponse({"status":"refused","reason":str(exc),"retain_source":True},409,headers)
    except (ValueError, TypeError, RecursionError, OverflowError):
        return JSONResponse({"status":"invalid","retain_source":True},400,headers)
    except (storage.Unavailable,sqlite3.Error,OSError):
        return JSONResponse({"status":"pending","reason":"verify_owner_key_and_storage","retain_source":True},503,headers)
