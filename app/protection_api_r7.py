"""Same-origin local dashboard. No route accepts a path, key, restore or erase request."""
from __future__ import annotations

import json

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from .config import settings
from .private_storage_api import _unique
from .services import protection_r7 as protection

router = APIRouter(prefix="/api/v1/control/protection-r7")
HEADERS = {"Cache-Control":"private, no-store", "X-Content-Type-Options":"nosniff"}


def _authorized(request):
    from .security import owner_session_matches
    host = request.headers.get("host", "")
    return (request.client and request.client.host=="127.0.0.1"
            and host in {f"127.0.0.1:{settings.port}", f"localhost:{settings.port}"}
            and request.headers.get("origin")==f"http://{host}"
            and request.headers.get("sec-fetch-site","same-origin")=="same-origin"
            and request.headers.get("x-vp3-local")=="protection-r7"
            and request.headers.get("content-type","").split(";")[0]=="application/json"
            and owner_session_matches(request.cookies.get("homeserver_owner")))


def _dispatch(request, payload):
    if not _authorized(request):
        raise PermissionError
    if payload=={"action":"status"}:
        return protection.local_summary()
    if payload=={"action":"inspect"}:
        return protection.inspect_drives()
    if set(payload)=={"action","letter"} and payload["action"]=="drive" and type(payload["letter"]) is str:
        return protection.inspect_drives(payload["letter"])
    if set(payload)=={"action","ticket"}:
        return protection.request_check(payload["action"], payload["ticket"])
    raise ValueError


@router.post("")
async def dashboard(request: Request):
    denied = JSONResponse({"status":"denied"},403,HEADERS)
    if not _authorized(request):
        return denied
    try:
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw)+len(chunk)>512:
                return JSONResponse({"status":"too_large"},413,HEADERS)
            raw.extend(chunk)
        payload = json.loads(raw,object_pairs_hook=_unique)
        if type(payload) is not dict:
            raise ValueError
        result = await run_in_threadpool(_dispatch,request,payload)
        if not _authorized(request):
            return denied
        return JSONResponse(result,202 if result.get("queued") else 200,HEADERS)
    except PermissionError:
        return denied
    except protection.UNAVAILABLE:
        return JSONResponse({"status":"unavailable"},409,HEADERS)
