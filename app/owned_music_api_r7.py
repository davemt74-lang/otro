"""Local owner only. Opaque encrypted input, local speaker output, no audio URL."""
from __future__ import annotations

import base64
import hashlib
import json
import shutil
import tempfile
import threading

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from .config import settings
from .private_storage_api import _unique
from .services.owned_music_r7 import player
from .services.owned_controls_r7 import (
    ACTIONS, FEATURES, FORMATS, IDLE_SECONDS, MAX_CONTROL, MAX_SESSION_SECONDS, negotiate,
)
from .services.owned_history_r7 import layout, open_verified
from .services.vp3_reader_r7 import MAX_FILE, integer, require

# This public module exists only in a separately staged, reviewed QA release.
# Pin installation is unavailable to local clients and to remote controllers.
try:
    from .owned_music_pins_r7 import QA_AUTHORITIES
except ModuleNotFoundError as exc:
    if exc.name != __package__ + ".owned_music_pins_r7":
        raise
    QA_AUTHORITIES = ()

router = APIRouter(prefix="/api/v1/control/owned-music-r7")
HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
_loading = threading.Lock()
_rendering = threading.Lock()


def _authorized(request, kind):
    from .security import owner_session_matches
    host = request.headers.get("host", "")
    return (request.client and request.client.host == "127.0.0.1"
            and host in {f"127.0.0.1:{settings.port}", f"localhost:{settings.port}"}
            and request.headers.get("origin") == f"http://{host}"
            and request.headers.get("sec-fetch-site", "same-origin") == "same-origin"
            and request.headers.get("x-vp3-local") == "owned-music-r7"
            and request.headers.get("content-type", "").split(";")[0] == kind
            and owner_session_matches(request.cookies.get("homeserver_owner")))


def _describe(a, track):
    current = a.tracks[integer(track, 0, len(a.tracks)-1)]
    tabs = a.tabs+current[8]
    history = a.history.get(current[0], [])
    # The owner UI warns about withheld statements, including a signed
    # dispute on this track even when the sequence itself is complete.
    withheld = a.evidence_gap or any(row["state"] == "disputed" for row in history)
    return dict(format=a.profile, title=a.release[0], artist=a.release[1], approved=a.approved,
                edition=a.release[2], released=a.release[3], language=a.release[4], explicit=bool(a.release[5]),
                tracks=[dict(title=t[5], enabled=t[7] not in a.damaged) for t in a.tracks],
                custom=a.release[8], tabs=[row[1] for row in tabs],
                evidence=a.evidence.get(current[0], []), gap=withheld,
                history=history, recovery=getattr(a, "recovery_mode", None),
                generation=getattr(a, "signed_generation", None),
                cover=a.release[6] is not None and a.release[6] not in a.damaged,
                description=a.release[7] is not None and a.release[7] not in a.damaged)


def _tab(a, track, index, slide):
    current = a.tracks[integer(track, 0, len(a.tracks)-1)]
    tabs = a.tabs+current[8]
    if index == "cover":
        kind, value = "photos", [a.release[6]]
    elif index == "description":
        kind, value = "notes", a.release[7]
    else:
        kind, _, _, value = tabs[integer(index, 0, len(tabs)-1)]
    if kind == "custom":
        return dict(pairs=value)
    if kind == "video":
        asset = a.assets[value]
        require(asset.kind == "mp4" and value not in a.damaged)
        return dict(video_description=asset.detail[3],
                    transcript=[row[2] for row in asset.detail[4]])
    if kind == "photos":
        asset = a.assets[value[integer(slide, 0, len(value)-1)]]
        return dict(image=base64.b64encode(a._small(asset)).decode("ascii"),
                    alt=asset.detail[2], caption=asset.detail[3], count=len(value))
    if kind == "credits" and a.has_findings:
        # Unstructured old credits cannot overrule a withdrawal. The separate
        # history panel carries scope, limitations, issuer and correction state.
        facts = a.evidence.get(current[0], [])
        if not facts:
            raise ValueError("evidence_unavailable")
        lines = ["Current track · See Recording history for coverage and limitations."]
        lines.extend(" · ".join(filter(None, [f["role"], f["credit"], f["result"]])) for f in facts)
        return {"text": "\n".join(lines)}
    asset = a.assets[value]
    return {"cues" if asset.kind == "cues" else "text": a._small(asset)}


def _dispatch(data):
    require(type(data) is dict)
    if set(data) == {"action", "ticket", "track", "index", "slide"} and data["action"] == "tab":
        # Rendering an image can outlast several audio frames. Bound concurrent
        # rendering without holding up playback, mic pause or listener lock.
        require(_rendering.acquire(False), "loading")
        try:
            with player.lock:
                require(data["ticket"] == player.ticket and player.album, "stale")
                album = player.album
            tab = _tab(album, data["track"], data["index"], data["slide"])
            with player.lock:
                require(data["ticket"] == player.ticket and album is player.album, "stale")
                return tab
        finally:
            _rendering.release()
    with player.lock:
        if data == {"action": "status"}:
            return dict(player.status(), configured=bool(QA_AUTHORITIES))
        if data == {"action": "capabilities"}:
            return dict(v=1, contract="vp3.music.control.v1", reader=7,
                        formats=FORMATS, features=FEATURES, video="transcript",
                        codec="MPEG-1 Layer III", output="local", temporary=True,
                        local_unlock=bool(QA_AUTHORITIES),
                        credentials="memory", persistent_grant=False,
                        storage="temporary-ciphertext", protected_key_store=False,
                        managedEnrollment=False, remoteKeyAccess=False, updates="signed-offline",
                        offline="local-reader" if QA_AUTHORITIES else "trust-required",
                        idle_seconds=IDLE_SECONDS, max_session_seconds=MAX_SESSION_SECONDS,
                        maxMediaBytes=MAX_FILE, maxControlBytes=MAX_CONTROL, actions=ACTIONS)
        require(data.get("ticket") == player.ticket and player.album, "stale")
        if set(data) == {"action", "ticket", "epoch", "peer"} and data["action"] == "allow":
            require(integer(data["epoch"]) == player.epoch, "view_changed")
            negotiate(data["peer"])
            require(data["peer"]["format"] == player.album.profile, "unsupported")
            player.controls.approve(player)
            return dict(player.status(), actions=ACTIONS)
        if set(data) == {"action", "ticket", "controller"} and data["action"] == "disconnect":
            require(data["controller"] == player.controls.active(), "stale")
            player.controls.revoke()
            return player.status()
        if set(data) == {"action", "ticket", "track"} and data["action"] == "describe":
            return _describe(player.album, data["track"])
        require(set(data) == {"action", "ticket", "value", "epoch"})
        return player.act(data["ticket"], data["action"], data["value"], epoch=integer(data["epoch"]))


def _fail(exc):
    code = str(exc)
    if code not in {"locked", "claim_needed", "unsupported", "trust_required", "stale", "invalid_root",
                    "choose_position", "close_first", "damaged_track", "evidence_unavailable",
                    "space_required", "loading", "view_changed", "start_locally", "controls_active",
                    "trust_history", "trust_conflict", "trust_rollback", "history_required",
                    "record_limit", "invalid_updates"}:
        code = "unavailable"
    return JSONResponse({"error": code}, 409, HEADERS)


@router.post("")
async def control(request: Request):
    if not _authorized(request, "application/json"):
        return JSONResponse({"error": "denied"}, 403, HEADERS)
    try:
        raw = bytearray()
        async for chunk in request.stream():
            require(len(chunk)+len(raw) <= 1024)
            raw.extend(chunk)
        data = json.loads(raw, object_pairs_hook=_unique)
        result = await run_in_threadpool(_dispatch, data)
        require(_authorized(request, "application/json"))
        return JSONResponse(result, headers=HEADERS)
    except Exception as exc:
        return _fail(exc)


@router.post("/transport")
async def transport(request: Request):
    # Only the owner's local bridge calls this. The untrusted controller
    # communicates with that bridge over a dedicated, revocable MessagePort.
    if not _authorized(request, "application/json"):
        return JSONResponse({"error": "denied"}, 403, HEADERS)
    try:
        raw = bytearray()
        async for chunk in request.stream():
            require(len(chunk)+len(raw) <= MAX_CONTROL)
            raw.extend(chunk)
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)

        def execute():
            with player.lock:
                require(_authorized(request, "application/json"))
                return player.controls.dispatch(player, data)

        result = await run_in_threadpool(execute)
        return JSONResponse(result, headers=HEADERS)
    except Exception:
        # No owner details or verification oracle for rejected commands.
        return JSONResponse({"error": "unavailable"}, 409, HEADERS)


@router.post("/open")
async def open_copy(request: Request):
    """Use once. Stage only ciphertext. Credentials stay in transient memory."""
    kind = "application/octet-stream"
    if not _authorized(request, kind):
        return JSONResponse({"error": "denied"}, 403, HEADERS)
    if not _loading.acquire(False):
        return _fail(ValueError("loading"))
    credentials = bytearray()
    source = None
    try:
        require(QA_AUTHORITIES, "trust_required")
        lengths = layout(request.headers.get("x-vp3-records"))
        extra = sum(lengths)
        hasher = hashlib.sha256()
        require(player.status()["state"] == "empty", "close_first")
        length = integer(int(request.headers["content-length"]), 46+extra, MAX_FILE+557+extra)
        require(shutil.disk_usage(tempfile.gettempdir()).free >= length+(256 << 20), "space_required")
        source = tempfile.TemporaryFile("w+b", prefix="vp3-staging-")
        remaining = length
        async for chunk in request.stream():
            remaining -= len(chunk)
            require(remaining >= 0)
            if len(credentials) < 2:
                n = min(len(chunk), 2-len(credentials))
                credentials.extend(chunk[:n])
                chunk = chunk[n:]
            if len(credentials) == 2 and len(chunk):
                declared = integer(int.from_bytes(credentials, "big"), 1, 512)
                require(0 < length-45-declared-extra <= MAX_FILE)
            if len(credentials) >= 2 and len(chunk):
                n = min(len(chunk), 45+declared+extra-len(credentials))
                credentials.extend(chunk[:n])
                if len(chunk) > n:
                    hasher.update(chunk[n:])
                    await run_in_threadpool(source.write, chunk[n:])
        require(remaining == 0 and len(credentials) >= 46+extra and _authorized(request, kind))
        offset = 45+declared
        backup = bytes(credentials[45:offset])
        records = []
        for n in lengths:
            records.append(bytes(credentials[offset:offset+n]))
            offset += n
        try:
            album = await run_in_threadpool(open_verified, settings.data_dir, QA_AUTHORITIES,
                                            source, backup, bytes(credentials[2:45]), hasher.digest(),
                                            records, lambda: _authorized(request, kind))
        except (ValueError, IndexError, KeyError, TypeError) as exc:
            if str(exc) in {"locked", "claim_needed", "unsupported", "trust_required",
                            "trust_history", "trust_conflict", "trust_rollback", "history_required",
                            "record_limit", "invalid_updates"}:
                raise
            raise ValueError("invalid_root") from exc
        require(_authorized(request, kind))
        state = player.install(album, "")
        source = None
        return JSONResponse(state, headers=HEADERS)
    except Exception as exc:
        return _fail(exc)
    finally:
        credentials[:] = bytes(len(credentials))
        _loading.release()
        if source is not None:
            source.close()
