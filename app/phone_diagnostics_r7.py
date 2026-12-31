"""Local owner only. Forward a bounded encrypted offer to the existing VP3 origin.

The phone's media terminates in the local browser. This route has no writer,
identity bootstrap, relay operation, automatic redirect, or storage action.
"""
from __future__ import annotations

import base64
import json
import re

import httpx
from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from .private_storage_api import _unique
from .protection_api_r7 import HEADERS, _authorized
from .services import system_health_r7
from .services.https_bridge_session import load_https_session
from .services.remote_identity import read_existing_remote_device_id

router = APIRouter(prefix="/api/v1/control/phone-test-r7")
_POLL = "https://vp3.me/api/homeserver-https-poll-v1300.php"
_SIGNAL = "https://vp3.me/api/homeserver-phone-r7.php"


def _require(value):
    if not value:
        raise ValueError("Phone diagnostic unavailable")


def _matches(value, pattern):
    return type(value) is str and re.fullmatch(pattern, value) is not None


def _box(value):
    _require(type(value) is str and 64 <= len(value) <= 24576)
    return base64.b64decode(value, validate=True)


def _payload(raw):
    item = json.loads(raw, object_pairs_hook=_unique)
    _require(type(item) is dict)
    action = item.get("action")
    _require(type(action) is str)
    shape = {"list": set(), "open": {"device", "revision", "box", "sid"},
             "poll": {"sid"}, "close": {"sid"}}
    _require(action in shape and set(item) == shape[action] | {"action"})
    if action != "list":
        _require(_matches(item["sid"], "[a-f0-9]{32}"))
    if action == "open":
        _require(_matches(item["device"], "[a-zA-Z0-9._:-]{1,128}"))
        _require(_matches(item["revision"], "[a-f0-9]{64}"))
        _box(item["box"])
    return item


def _context(request):
    _require(_authorized(request))
    health = system_health_r7.read(request.app)
    store = health.get("storage", {})
    _require(health["status"] == "ready" and store.get("state") in ("unprotected", "verification_required")
             and (store.get("repair") or {}).get("phase") in (None, "verified"))
    required = {"local":1, "protected":2}.get(store.get("level"))
    if required:
        _require(store.get("required") == store.get("copies") == required and store.get("pending_count") == 0)
    else:
        _require(store.get("level") == "unconfigured" and store.get("state") == "unprotected")
    for field, minimum in (("available_bytes", 2048), ("commit_free_bytes", 2048), ("disk_free_bytes", 128)):
        value = health.get("resources", {}).get(field)
        _require(value is None or value >= minimum * 1048576)
    session = load_https_session()
    device = read_existing_remote_device_id()
    _require(session and session["endpoint"] == _POLL and _matches(device, "hs-[a-f0-9]{24}"))
    return device, session["session_token"]


def _project(data, action, device):
    _require(type(data) is dict and data.get("ok") is True)
    if action == "list":
        _require(data.get("home") == device and type(data.get("devices")) is list and len(data["devices"]) <= 100)
        devices = []
        for d in data["devices"]:
            _require(type(d) is dict and _matches(d.get("device"), "[a-zA-Z0-9._:-]{1,128}")
                     and _matches(d.get("revision"), "[a-f0-9]{64}") and type(d.get("label")) is str)
            devices.append({"device":d["device"], "label":d["label"][:80], "revision":d["revision"]})
        return {"ok":True, "home":device, "devices":devices}
    if data.get("closed") is True:
        return {"ok":True, "closed":True, "confirmed":data.get("confirmed") is True}
    _require(type(data.get("remaining")) is int and 0 < data["remaining"] <= 180)
    out = {"ok":True, "remaining":data["remaining"]}
    if action == "poll" and "box" in data:
        _box(data["box"])
        out["box"] = data["box"]
    return out


async def _forward(request, item):
    device, token = await run_in_threadpool(_context, request)
    async with httpx.AsyncClient(timeout=3, follow_redirects=False, trust_env=False) as client:
        async with client.stream("POST", _SIGNAL, json=item, headers={
            "X-VP3-HomeServer-Session":token, "X-HomeServer-Device":device, "Accept-Encoding":"identity"
        }) as response:
            _require(response.status_code == 200 and response.headers.get("content-encoding","identity")=="identity")
            body = bytearray()
            async for block in response.aiter_bytes():
                _require(len(body)+len(block) <= 32768)
                body.extend(block)
    _require((device, token) == await run_in_threadpool(_context, request))
    return _project(json.loads(body, object_pairs_hook=_unique), item["action"], device)


@router.post("", include_in_schema=False)
async def phone_test(request: Request):
    if not _authorized(request):
        return JSONResponse({"ok":False},403,HEADERS)
    try:
        body = bytearray()
        async for block in request.stream():
            _require(len(body)+len(block) <= 28672)
            body.extend(block)
        import asyncio
        return JSONResponse(await asyncio.wait_for(_forward(request, _payload(body)), 4), headers=HEADERS)
    except Exception:
        # Never put a token, offer, peer address or diagnostic error into logs.
        return JSONResponse({"ok":False},409,HEADERS)
