"""Local owner interface only. No file paths, URL, scripts, device access or relay route."""
import json
from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from .config import settings
from .private_storage_api import _unique
from .services import gnm_jobs_r7 as jobs
from .services.gnm_packs_r7 import Blocked,require
from .services.workload_r7 import Deferred

router=APIRouter(prefix="/api/v1/control/gnm-r7")
HEADERS={"Cache-Control":"private, no-store","X-Content-Type-Options":"nosniff"}


def _owner(request):
    from .security import owner_session_matches
    host=request.headers.get("host","")
    return (request.client and request.client.host=="127.0.0.1" and
            host in {f"127.0.0.1:{settings.port}", f"localhost:{settings.port}"} and
            request.headers.get("origin")==f"http://{host}" and
            request.headers.get("sec-fetch-site","same-origin")=="same-origin" and
            request.headers.get("x-vp3-local")=="gnm-r7" and
            request.headers.get("content-type","").split(";")[0]=="application/json" and
            owner_session_matches(request.cookies.get("homeserver_owner")))


def dispatch(data):
    require(type(data) is dict,"invalid_request")
    if data=={"action":"status"}:
        return jobs.status()
    if set(data)=={"action","id"} and data["action"] in ("cancel","accept","discard","view","accepted"):
        return jobs.decide(data["action"],data["id"])
    return jobs.submit(data)


@router.post("")
async def local(request:Request):
    if not _owner(request):
        return JSONResponse({"error":"denied"},403,HEADERS)
    try:
        raw=bytearray()
        async for chunk in request.stream():
            require(len(raw)+len(chunk)<=6*1024**2,"oversize")
            raw.extend(chunk)
        data=json.loads(raw,object_pairs_hook=_unique)
        require(_owner(request),"denied")
        result=await run_in_threadpool(dispatch,data)
        require(_owner(request),"denied")
        return JSONResponse(result,headers=HEADERS)
    except (Blocked,Deferred) as exc:
        return JSONResponse({"error":str(exc)},409,HEADERS)
    except Exception:
        return JSONResponse({"error":"review_required"},409,HEADERS)
