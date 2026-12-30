"""Real loopback reader, local test identity, disposable audio sink, browser UI."""
import argparse
from pathlib import Path
import os
import socket
import sys
import tempfile
import threading
import time
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
import uvicorn
from playwright.sync_api import sync_playwright, expect

from owned_music_r7 import issue

ROOT = Path(__file__).resolve().parents[1]


class Output:
    def __init__(self, rate, n):
        self.bps = 2*n*rate

    def write(self, data):
        time.sleep(len(data)/self.bps)

    def close(self):
        pass


def main(panel=None):
    with tempfile.TemporaryDirectory() as work, socket.socket() as sock:
        root = Path(work)
        os.environ["HOMESERVER_DATA_DIR"] = str(root)
        from app import security, owned_music_api_r7 as api
        api.player.output = Output
        copy = issue(seconds=32)
        app = FastAPI()
        app.include_router(api.router)
        app.mount("/assets", StaticFiles(directory=ROOT/"ui"))
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        object.__setattr__(api.settings, "port", port)
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        deadline = time.monotonic()+15
        while not server.started:
            if time.monotonic() > deadline:
                raise TimeoutError("Test server failed to start")
            time.sleep(.05)
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
                ctx = browser.new_context(viewport={"width": 390, "height": 780})
                ctx.add_cookies([{"name": "homeserver_owner", "value": security.OWNER_SESSION_TOKEN, "url": origin}])
                page = ctx.new_page()
                page.set_default_timeout(12000)
                outside, errors = [], []
                page.on("pageerror", lambda error: errors.append(error))
                page.on("request", lambda r: outside.append(r.url) if not r.url.startswith(origin) else None)
                with patch.object(api, "QA_AUTHORITIES", ()):
                    page.goto(origin+"/assets/owned-music-r7.html")
                    page.wait_for_selector("#open:visible")
                    assert page.locator("#unlock").is_disabled()
                with patch.object(api, "QA_AUTHORITIES", ((copy.root, copy.snapshot),)):
                    page.reload()
                    page.wait_for_selector("#open:visible")
                    (root/"clip.vp3").write_bytes(copy.media)
                    (root/"owner.vp3b").write_bytes(copy.backup)
                    page.locator("#media").set_input_files(root/"clip.vp3")
                    page.locator("#backup").set_input_files(root/"owner.vp3b")
                    page.locator("#secret").fill(copy.password.decode())
                    page.locator("#unlock").click()
                    page.wait_for_selector("#active:visible")
                    page.locator("#tabs button").first.click()
                    assert page.locator("img").count() == 0
                    page.locator("#play").click()
                    for _ in range(150):
                        if int(page.locator("#seek").input_value()) > 12000:
                            break
                        time.sleep(.06)
                    assert int(page.locator("#seek").input_value()) > 12000
                    initial = api.player.sample
                    page.reload()
                    page.wait_for_selector("#active:visible")
                    assert api.player.sample > initial and api.player.index == 0
                    expect(page.locator("#details")).to_contain_text("VP3M 1.0")
                    page.locator("#controls summary").click()
                    page.locator("#allow").click()
                    frame = page.frame_locator("#controller iframe")
                    expect(frame.locator("#play")).to_have_text("Pause")
                    assert frame.locator("body").evaluate("""() => {
                      try { return !parent.document; } catch (e) { return e.name === 'SecurityError'; }
                    }""")
                    assert "Private" not in frame.locator("body").inner_text()
                    frame.locator("#play").click()
                    expect(frame.locator("#play")).to_have_text("Play")
                    assert not api.player.playing
                    frame.locator("#next").click()
                    expect(frame.locator("#next")).to_be_enabled()
                    assert api.player.index == 1
                    frame.locator("#previous").click()
                    frame.locator("#seek").click()
                    assert api.player.index == 0
                    frame.locator("#play").click()
                    expect(frame.locator("#play")).to_have_text("Pause")
                    page.locator("#disconnect").click()
                    expect(page.locator("#controller iframe")).to_have_count(0)
                    expect(page.locator("#allow")).to_be_visible()
                    assert api.player.playing and api.player.controls.active() is None
                    page.locator("#allow").click()
                    expect(frame.locator("#play")).to_have_text("Pause")
                    page.locator("#controls summary").click()
                    expect(page.locator("#controller iframe")).to_have_count(0)
                    page.locator("#controls summary").click()
                    expect(page.locator("#allow")).to_be_visible()
                    assert api.player.playing and api.player.controls.active() is None
                    if panel:
                        # Exercise a trusted build of the storefront's
                        # independent client in the same opaque sandbox.
                        page.route(origin+"/assets/owned-controller-r7.html",
                                   lambda route: route.fulfill(path=panel, content_type="text/html"))
                        page.locator("#allow").click()
                        expect(frame.locator("output")).to_have_text("Playing")
                        frame.locator("button[value=pause]").click()
                        expect(frame.locator("output")).to_have_text("Paused")
                        assert not api.player.playing
                        frame.locator("button[value=play]").click()
                        expect(frame.locator("output")).to_have_text("Playing")
                        page.locator("#disconnect").click()
                        expect(page.locator("#allow")).to_be_visible()
                        assert api.player.playing and api.player.controls.active() is None
                        print("PASS storefront controller on native host")
                    page.locator("#tracks").select_option("1")
                    expect(page.locator("#tabs")).to_contain_text("Notes")
                    page.locator("#tabs button").first.click()
                    expect(page.locator("#content")).to_contain_text("Private")
                    assert not page.evaluate("document.body.scrollWidth > innerWidth")
                    page.locator("#close").click()
                    page.wait_for_selector("#open:visible")
                    assert not outside and not errors and api.player.album is None
                browser.close()
                print("PASS mobile owner unlock, play, isolated controller, disconnect, refresh, repeated occurrence, passive tabs and lock")
        finally:
            api.player.close()
            server.should_exit = True
            worker.join(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--panel", type=Path, help="trusted local controller.php HTML rendering")
    main(parser.parse_args().panel)
