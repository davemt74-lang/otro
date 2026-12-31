"""Run the signed display assets on Chromium with a disposable, synthetic host.

No external server, media permissions, production certificate or private account.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from playwright.async_api import async_playwright, Error as BrowserError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from app.services.private_access_r7 import FILES, PROTOCOL, Locked, ReviewedBuild, digest, encode
from app.services.private_display_r7 import ENTRY, open_display

MARKER = "private-display-fixture"
ACTIONS = ["chat.save","chat.read","status.read","alerts.read","alerts.ack","playback.control"]


def fixture_release():
    assets = {key:(ROOT / "private-client-r7" / key).read_bytes() for key in FILES}
    issuer = Ed25519PrivateKey.generate()
    now = int(time.time())
    manifest = encode(dict(client=PROTOCOL, build=1, revision=1, assets={k:digest(v) for k,v in assets.items()}))
    policy = ReviewedBuild(issuer.public_key().public_bytes_raw(), 1, digest(manifest), now+180, 1)
    return policy.verify(assets, manifest, issuer.sign(manifest), now=now)


class Fixture:
    def __init__(self, assets, **changes):
        self.assets = assets
        self.grant = dict(account="account", profile="profile", person="listener", device="test_device",
                          revision=1, client=PROTOCOL, session="session", actions=ACTIONS,
                          expires=int(time.time())+120) | changes
        self.calls = []
        self.authorized = self.closed = 0
        self.revoked = self.replace = self.fail = False
        self.done = asyncio.Event()

    async def authorize(self):
        self.authorized += 1
        if self.revoked:
            raise RuntimeError(MARKER)
        return self.grant

    async def request(self, action, body):
        self.calls.append((action,body))
        if self.fail:
            raise RuntimeError(MARKER)
        if self.replace:
            self.grant["account"] = "other_account"
        if action == "chat.save":
            return dict(status="saved_locally", operation=body["operation"], revision=1)
        if action == "chat.read":
            return dict(operation=body["operation"], revision=1, text=MARKER)
        if action == "status.read":
            return dict(state="unprotected", level="local", pending=False, copies=1, required=1,
                        backup_age_seconds=4, proof_seconds=20,
                        checked_at=int(time.time()), zero_loss_certified=False)
        if action == "alerts.read":
            return {"items":[dict(incident="i", delivery="d", state="attention", revision=1)]}
        if action == "alerts.ack":
            return {"acknowledged":True}
        if action == "playback.control":
            return {"accepted":True}
        raise AssertionError("unexpected action")

    async def close(self):
        self.closed += 1
        self.done.set()


async def closed(page, fixture, timeout=4):
    async with asyncio.timeout(timeout):
        await fixture.done.wait()
        while not page.is_closed() or page.context in page.context.browser.contexts:
            await asyncio.sleep(.01)
    assert fixture.closed == 1


async def denied(browser, assets, fixture):
    try:
        page = await open_display(browser,assets,fixture)
    except Locked as exc:
        assert MARKER not in str(exc)
    else:
        await page.close()
        raise AssertionError("Unverified display opened")
    assert fixture.closed == 1


async def inspect(browser, assets):
    # Test the real mount and UI. A trusted page gets no browser account,
    # ambient network, saved state, extra permissions or global bridge.
    fixture = Fixture(assets)
    page = await open_display(browser, assets, fixture)
    page.set_default_timeout(3500)
    context = page.context
    diagnostics = []
    page.on("console", lambda item: diagnostics.append(item.text))
    page.on("pageerror", lambda item: diagnostics.append(str(item)))
    context.on("request", lambda item: diagnostics.append(item.url))
    assert page.url == ENTRY and context.pages == [page]
    assert await page.evaluate("""() => {
        if (!isSecureContext || self.origin !== 'null' || window.opener ||
            Object.getOwnPropertyNames(window).some(k=>k.startsWith('_display_'))) return false;
        const blocked = [()=>localStorage,()=>sessionStorage,()=>indexedDB.open('test'),
                         ()=>caches,()=>document.cookie,()=>navigator.serviceWorker];
        return blocked.every(fn=>{try{fn();return false}catch(e){return e.name==='SecurityError'}});
    }""")
    assert not context.service_workers
    await page.locator("#text").fill(MARKER)
    await page.locator("#text").press("Enter")
    await page.locator("#save").evaluate("button=>button.click()")
    assert not fixture.calls
    await page.locator("#save").click()
    await page.locator("#read").click()
    await page.locator("#content").wait_for()
    assert await page.locator("#content").text_content() == MARKER
    assert fixture.calls[0][1]["text"] == MARKER+"\n"
    await page.locator("[data-screen=protection]").click()
    await page.locator("#check").click()
    await page.locator("#summary").wait_for()
    assert await page.locator("#health").inner_text() == "Unprotected"
    await page.locator("[data-screen=alerts]").click()
    await page.locator("#refresh").click()
    await page.locator("#incidents button").click()
    await page.locator("[data-screen=player]").click()
    await page.locator("[data-command=play]").click()
    await page.get_by_text("Playback command accepted.").wait_for()
    assert [name for name, _ in fixture.calls] == ACTIONS
    assert fixture.authorized >= 1+len(ACTIONS)*2
    assert not await context.cookies()
    assert not diagnostics and MARKER not in page.url and MARKER not in await page.title()
    await page.locator("#lock").click()
    await closed(page,fixture)
    print("PASS reviewed assets, opaque secure context, isolated storage, worker denial, six explicit commands, lock")


async def run():
    assets = fixture_release()
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or None)
        try:
            await inspect(browser,assets)
            await denied(SimpleNamespace(browser_type=SimpleNamespace(name="unknown")),assets,Fixture(assets))
            await denied(browser,dict(assets, **{"client.js":b"changed"}),Fixture(assets))
            missing = Fixture(assets)
            del missing.assets
            await denied(browser,assets,missing)
            assert not missing.authorized
            await denied(browser,dict(assets,worker=b"unapproved"),Fixture(assets))
            for changed in ({"actions":["storage.restore"]}, {"client":"old"}, {"revision":True},
                            {"expires":int(time.time())-1}, {"session":" "}, {"extra":MARKER}):
                await denied(browser,assets,Fixture(assets, **changed))
            print("PASS unsupported browser, changed bundle, extra worker, wrong and expired grants")

            for mode in ("replace","fail","revoked","timeout","frame","connect","reload","hide","closed"):
                fixture = Fixture(assets,actions=["status.read"])
                if mode == "timeout":
                    fixture.grant["expires"] = int(time.time())+2
                page = await open_display(browser,assets,fixture)
                page.set_default_timeout(3000)
                assert await page.locator("#text").is_disabled() and not fixture.calls
                diagnostics = []
                page.on("console",lambda message: diagnostics.append(message.text))
                page.on("pageerror",lambda message: diagnostics.append(str(message)))
                try:
                    if mode in ("replace","fail"):
                        setattr(fixture,mode,True)
                        await page.locator("#check").click()
                    elif mode == "revoked":
                        fixture.revoked = True
                    elif mode == "frame":
                        await page.evaluate("document.body.append(document.createElement('iframe'))")
                    elif mode == "connect":
                        await page.evaluate("fetch('/blocked').catch(()=>{})")
                    elif mode == "reload":
                        await page.reload()
                    elif mode == "hide":
                        await page.evaluate("window.dispatchEvent(new Event('pagehide'))")
                    elif mode == "closed":
                        await page.close()
                except BrowserError:
                    # A denied navigation may already have torn down the page.
                    pass
                await closed(page,fixture,8 if mode == "revoked" else 4)
                assert len(fixture.calls) == int(mode in ("replace","fail"))
                assert MARKER not in repr(diagnostics)
            assert not browser.contexts
            print("PASS in-flight account change, adapter failure, idle revocation, expiry, frame, fetch, reload and exit")
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(run())
