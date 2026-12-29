"""Render the reviewed DDD editor in a disposable, offline owner-only window."""
import asyncio
import hashlib
import json
import math
from pathlib import Path
import secrets

from .room_editor_r7 import RoomEditor
from .private_store import Refused


_ORIGIN = "https://studio01.invalid/"
_HTML = b"""<!doctype html><html lang="en"><head><title>Studio 01 | Private room</title>
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<style>body{margin:0;background:#080f19}</style></head><body></body></html>"""
_POLICY = ("default-src 'none'; connect-src 'self'; script-src 'self'; style-src 'unsafe-inline'; "
           "worker-src 'none'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'")
_BOOT = """async key=>{
 const request=window[key];
 delete window[key];
 const {openStudioTrial}=await import('/modules/ddd-studio-trial-v1.js');
 const ctrl=new AbortController();
 const valid=()=>!ctrl.signal.aborted;
 const ownerPort={request:async input=>{
  const answer=await request(input);
  if(answer.status==='locked')ctrl.abort();
  return answer;
 }};
 openStudioTrial({signal:ctrl.signal,asset:p=>'/'+p,valid,ownerPort})
  .finally(()=>{document.body.hidden=true});
}"""
_EXPIRY = """seconds=>{
 const journal=document.querySelector('dialog > div')?.shadowRoot?.querySelector('aside .journal');
 if(!journal)return;
 let warning=journal.querySelector('.expiry');
 if(!warning){
  warning=document.createElement('div');
  warning.className='expiry warning';
  journal.prepend(warning);
 }
 warning.textContent='Save now. Private window closes in '+seconds+'s.';
}"""


def reviewed_assets(cloud: Path):
    pins = json.loads(Path(__file__).with_name("room_assets_r7.json").read_bytes())
    sources = {}
    for path, fingerprint in pins.items():
        target = cloud / path
        if not target.is_file() or target.stat().st_size > 2_000_000:
            raise Refused("missing_editor_asset")
        raw = target.read_bytes()
        if hashlib.sha256(raw).hexdigest() != fingerprint:
            raise Refused("unreviewed_editor_asset")
        sources[_ORIGIN + path] = raw
    return sources


class RoomDisplay:
    """A dedicated browser context. Only an authenticated HomeServer controller may create it."""
    def __init__(self, editor: RoomEditor):
        self.editor = editor
        self.page = self.context = None
        self.closed = asyncio.Event()
        self._ending = False

    def invalidate(self, *_):
        if not self._ending:
            self._ending = True
            self.editor.close()
            self._closing = asyncio.create_task(self._close())

    async def _close(self):
        try:
            if self.context:
                await self.context.close()
        except Exception:
            if self.page and not self.page.is_closed():
                await self.page.close()
        finally:
            self.closed.set()

    async def _watch(self):
        last = None
        try:
            while not self._ending:
                await asyncio.sleep(.2)
                if self._ending:
                    return
                if (not await asyncio.to_thread(self.editor.current)
                        or await self.page.evaluate("document.body.hidden")):
                    self.invalidate()
                    return
                left = math.ceil(self.editor.access.deadline - self.editor.rooms._clock())
                if left <= 60 and left != last:
                    await self.page.evaluate(_EXPIRY, max(0, left))
                    last = left
        except Exception:
            self.invalidate()

    async def _invoke(self, source, payload):
        if (self._ending or source["page"] != self.page or source["frame"] != self.page.main_frame
                or self.page.url != _ORIGIN):
            self.invalidate()
            return {"status":"locked"}
        try:
            answer = await asyncio.to_thread(self.editor.request, payload)
            if answer["status"] != "locked" and not self._ending:
                return answer
        except Exception:
            pass
        self.invalidate()
        return {"status":"locked"}

    async def open(self, browser, cloud, *, viewport=None, fit_window=False):
        if self.context or not self.editor.current() or browser.browser_type.name != "chromium":
            raise Refused("private_display_unavailable")
        try:
            sources = reviewed_assets(Path(cloud))
            sources[_ORIGIN] = _HTML

            async def serve(route):
                url = route.request.url
                if self._ending or route.request.method != "GET" or url not in sources:
                    await route.abort()
                    self.invalidate()
                    return
                mime = "text/html; charset=utf-8"
                if url.endswith(".js"):
                    mime = "text/javascript; charset=utf-8"
                elif url.endswith(".glb"):
                    mime = "model/gltf-binary"
                elif url.endswith(".css"):
                    mime = "text/css; charset=utf-8"
                await route.fulfill(body=sources.pop(url), content_type=mime,
                                    headers={"Cache-Control":"no-store", "Content-Security-Policy":_POLICY,
                                             "Referrer-Policy":"no-referrer", "X-Content-Type-Options":"nosniff"})

            size = {"no_viewport": True} if fit_window else {"viewport": viewport or {"width":1240, "height":800}}
            self.context = await browser.new_context(offline=True, permissions=[], service_workers="block",
                accept_downloads=True, **size)
            await self.context.route("**/*", serve)
            await self.context.route_web_socket("**/*", self.invalidate)
            self.page = await self.context.new_page()
            for event in ("page", "close", "serviceworker"):
                self.context.on(event, self.invalidate)
            for event in ("close", "crash", "frameattached", "worker", "pageerror"):
                self.page.on(event, self.invalidate)
            await self.page.goto(_ORIGIN, wait_until="load", timeout=10000)
            self.page.on("framenavigated", self.invalidate)
            key = "_room_" + secrets.token_hex(16)
            await self.page.expose_binding(key, self._invoke)
            await self.page.evaluate(_BOOT, key)
            await self.page.locator("aside[aria-label='Room editor'] .readout").wait_for(timeout=14000)
            if sources or self._ending or not self.editor.current():
                raise Refused("unverified_room_display")
            self._watcher = asyncio.create_task(self._watch())
            return self.page
        except BaseException:
            self.invalidate()
            await asyncio.shield(self.closed.wait())
            raise
