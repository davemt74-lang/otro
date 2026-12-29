"""Host a ReviewedBuild.verify() result in an offline, disposable Chromium context.

The caller owns the trusted browser process and verified connection. Never point
an ordinary browser at this address. It has no DNS, HTTP or Cloud delivery path.
Only the three signed byte strings are served, once, to a single top-level page.
"""
from __future__ import annotations

import asyncio
import secrets
import time

from .private_access_r7 import (
    CONTROL_LIMIT, FILES, MAX_SESSION, PROTOCOL, REMOTE, Locked, encode, fields, require, valid_id,
)

ORIGIN = "https://vp3-private.invalid"
ENTRY = ORIGIN + "/index.html"
_POLL = 5
_TIMEOUT = 4
_ASSETS = {
    "index.html": ("document", "text/html"),
    "client.js": ("script", "text/javascript"),
    "client.css": ("stylesheet", "text/css"),
}
_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-DNS-Prefetch-Control": "off",
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), display-capture=(), geolocation=(), "
                          "usb=(), hid=(), serial=(), clipboard-read=(), clipboard-write=(), payment=()",
    # No allow-same-origin. The top-level document gets a unique opaque origin,
    # so the engine itself denies cookies, storage and worker registration.
    "Content-Security-Policy": "sandbox allow-scripts; default-src 'none'; base-uri 'none'; "
                               "form-action 'none'; connect-src 'none'; script-src 'self'; "
                               "style-src 'self'; img-src 'none'; worker-src 'none'; object-src 'none'; "
                               "frame-ancestors 'none'; frame-src 'none'",
}

# Only the trusted host receives a handle to lock(). Remove the temporary
# Playwright binding before loading any client code. No private fields in
# attributes, events, URL parameters, diagnostics or global objects.
_BOOT = """
async key => {
    const invoke = window[key];
    delete window[key];
    if (key in window || self !== top || opener || document.referrer || !isSecureContext ||
        self.origin !== 'null' || document.scripts.length || document.hidden || document.readyState !== 'complete')
        throw Error('Locked');
    for (const name of ['RTCPeerConnection','webkitRTCPeerConnection']) {
        Object.defineProperty(window, name, {value:undefined, writable:false, configurable:false});
    }
    let locked = false;
    const listeners = new Set();
    function lock() {
        if (locked) return;
        locked = true;
        for (const fn of [...listeners]) { try { fn(); } catch {} }
        listeners.clear();
    }
    function close() {
        if (locked) return;
        lock();
        invoke(['close']).catch(()=>{});
    }
    async function call(...args) {
        if (!locked) {
            try {
                const value = await invoke(args);
                if (!locked && value !== null) return value;
            } catch {}
        }
        // A refused binding has already closed the host. Do not issue
        // another call into a context that is being destroyed.
        lock();
        throw Error('Locked');
    }
    // A real document teardown also closes or navigates the host page.
    // Clear immediately without a binding call into the disappearing realm.
    addEventListener('pagehide', e => e.isTrusted && !e.persisted ? lock() : close(), true);
    document.addEventListener('visibilitychange', () => { if (document.hidden) close(); }, true);
    document.addEventListener('freeze', close, true);
    document.addEventListener('securitypolicyviolation', close, true);
    const {mountPrivateClient} = await import('/client.js');
    const mounted = await mountPrivateClient(Object.freeze({
        authorize: () => call('authorize'),
        request: (action, body) => call('request',action,body),
        subscribe: fn => {
            if (locked) fn(); else listeners.add(fn);
            return () => listeners.delete(fn);
        }, close
    }));
    if (mounted !== true || locked) throw Error('Locked');
    return lock;
}
"""


class _Display:
    def __init__(self, connection):
        self.connection = connection
        self.context = self.page = self.lock = None
        self.closed = self.watch = self.expires = None
        self.claim = self.deadline = None
        self.serial = asyncio.Lock()
        self.assets = {}

    def invalidate(self, *_):
        if self.closed is None:
            self.closed = asyncio.create_task(self._shutdown())

    async def _shutdown(self):
        if self.watch:
            self.watch.cancel()
        if self.expires:
            self.expires.cancel()
        async def finish(work):
            try:
                await asyncio.wait_for(work(), timeout=2)
            except Exception:
                pass
        if self.lock:
            await finish(lambda: self.lock.evaluate("lock => lock()"))
        elif self.page and not self.page.is_closed():
            # Flush a refused bootstrap binding before disposing its realm.
            await finish(lambda: self.page.evaluate("() => undefined"))
        await asyncio.gather(finish(self.connection.close),
                             *([finish(self.context.close)] if self.context else []))

    def _top(self):
        require(not self.closed and self.context.pages == [self.page] and not self.page.is_closed()
                and self.page.frames == [self.page.main_frame] and self.page.url == ENTRY
                and not self.context.service_workers)

    async def serve(self, route):
        try:
            req = route.request
            name = req.url.rsplit("/",1)[-1]
            require(not self.closed and req.method == "GET" and req.frame == self.page.main_frame
                    and req.url == ORIGIN + "/" + name and name in self.assets
                    and req.resource_type == _ASSETS[name][0] and req.redirected_from is None)
            if name != "index.html":
                self._top()
            headers = await req.all_headers()
            require("cookie" not in headers and "authorization" not in headers)
            response = dict(_HEADERS)
            if name == "client.js":
                # Only this request from the opaque document needs CORS.
                require(headers.get("origin") == "null")
                response["Access-Control-Allow-Origin"] = "null"
            await route.fulfill(status=200, headers=response, body=self.assets.pop(name),
                                content_type=_ASSETS[name][1] + "; charset=utf-8")
        except Exception:
            self.invalidate()
            try:
                await route.abort()
            except Exception:
                pass

    async def _authorize(self):
        self._top()
        claim = await asyncio.wait_for(self.connection.authorize(), timeout=_TIMEOUT)
        self._top()
        ids = ("account","profile","person","device","session")
        fields(claim,*ids,"actions","expires","client","revision")
        actions = claim["actions"]
        require(claim["client"] == PROTOCOL and all(valid_id(claim[key]) for key in ids)
                and type(claim["revision"]) is int and claim["revision"] > 0
                and type(claim["expires"]) is int and type(actions) is list
                and actions and set(actions) <= REMOTE and len(set(actions)) == len(actions))
        claim = dict(claim, actions=sorted(actions))
        remaining = claim["expires"] - time.time()
        require(0 < remaining <= MAX_SESSION)
        if self.claim is None:
            self.claim = claim
            self.deadline = time.monotonic() + remaining
            self.expires = asyncio.get_running_loop().call_later(remaining, self.invalidate)
        require(self.claim == claim and time.monotonic() < self.deadline)
        return claim

    async def invoke(self, source, args):
        try:
            self._top()
            require(source["context"] == self.context and source["page"] == self.page
                    and source["frame"] == self.page.main_frame)
            require(type(args) is list)
            if args == ["close"]:
                self.invalidate()
                return None
            async with self.serial:
                if args == ["authorize"]:
                    return await self._authorize()
                require(self.claim and len(args) == 3 and args[0] == "request")
                _, action, body = args
                require(action in self.claim["actions"] and type(body) is dict)
                require(len(encode(body)) <= (65536 if action in ("chat.read","chat.save") else CONTROL_LIMIT))
                await self._authorize()
                # A protected commit includes a bounded local disk query.
                # Revocation and the original session deadline still apply.
                timeout = 17 if action == "chat.save" else _TIMEOUT
                response = await asyncio.wait_for(self.connection.request(action,body), timeout=timeout)
                await self._authorize()
                require(type(response) is dict)
                return response
        except Exception:
            self.invalidate()
            return None

    async def monitor(self):
        try:
            while not self.closed:
                await asyncio.sleep(_POLL)
                async with self.serial:
                    await self._authorize()
        except Exception:
            self.invalidate()

    async def start(self, browser, assets):
        self.assets = dict(assets)
        require(self.assets.keys() == FILES and all(type(v) is bytes and 0 < len(v) <= 1_048_576
                                                     for v in self.assets.values()))
        # The production Client carries the exact release pinned at handshake.
        # A later caller cannot substitute a different signed build.
        require(self.assets == getattr(self.connection, "assets", None))
        require(browser.browser_type.name == "chromium" and browser.is_connected())
        # A fresh context has no previous workers. The document sandbox and
        # worker-src 'none' deny worker access before any client code can run.
        self.context = await browser.new_context(offline=True, permissions=[], accept_downloads=False)
        await self.context.route("**/*", self.serve)
        await self.context.route_web_socket("**/*", self.invalidate)
        self.page = page = await self.context.new_page()
        for event in ("page", "serviceworker", "close"):
            self.context.on(event, self.invalidate)
        for event in ("close", "crash", "worker", "download", "frameattached", "pageerror"):
            page.on(event, self.invalidate)
        await page.goto(ENTRY, wait_until="load", timeout=8000)
        self._top()
        require(self.assets.keys() == {"client.js"})
        page.on("framenavigated", self.invalidate)
        name = "_display_" + secrets.token_hex(16)
        await page.expose_binding(name, self.invoke)
        self.lock = await asyncio.wait_for(page.evaluate_handle(_BOOT, name), timeout=12)
        self._top()
        require(not self.assets and self.claim)
        self.watch = asyncio.create_task(self.monitor())
        return page


async def open_display(browser, assets, connection):
    """Consume reviewed bytes and one authorized adapter. The returned page owns both."""
    host = _Display(connection)
    try:
        return await host.start(browser, assets)
    except asyncio.CancelledError:
        host.invalidate()
        await asyncio.shield(host.closed)
        raise
    except Exception:
        host.invalidate()
        await asyncio.shield(host.closed)
        raise Locked() from None
