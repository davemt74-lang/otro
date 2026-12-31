"""Stage public QA inputs and open both store copies through the real local route.

Generate disposable bundles using the VP3 checkout's tests/vp3m-updates.mjs.
No publisher identity is patched at runtime and no real audio is emitted.
"""
import argparse
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = Path(__file__).resolve()
BRANDS = ("VP3", "Stoneward")
PATH = "/api/v1/control/owned-music-r7"


def prepare(qa, stage):
    for directory in ("app", "ui"):
        shutil.copytree(ROOT/directory, stage/directory,
                        ignore=shutil.ignore_patterns("__pycache__", "owned_music_pins_r7.py"))
    # Disposable test roots only. A reviewed build requires independent digests.
    cmd = [sys.executable, str(ROOT/"tools"/"owned_music_release_r7.py"), str(stage)]
    for brand in BRANDS:
        folder = qa/brand
        cmd += ["--authority", str(folder), sha256((folder/"root").read_bytes()).hexdigest()]
    output = stage/"app"/"owned_music_pins_r7.py"
    for args in [cmd[:-1]+["00"*32], cmd[:-3]+cmd[3:6]]:
        assert subprocess.run(args, capture_output=True).returncode and not output.exists()
    subprocess.run(cmd, check=True)
    assert subprocess.run(cmd, capture_output=True).returncode
    assert set(p.name for p in stage.iterdir()) == {"app", "ui"}
    print("PASS reviewed build, incorrect pin, duplicate root, no overwrite", flush=True)


class Output:
    count = 0

    def __init__(self, rate, channels):
        self.bps = 2*rate*channels

    def write(self, data):
        type(self).count += len(data)
        time.sleep(len(data)/self.bps)

    def close(self):
        pass


@contextmanager
def server(stage):
    import uvicorn
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles
    from app import security, owned_music_api_r7 as api

    assert Path(api.__file__).resolve() == stage/"app"/"owned_music_api_r7.py"
    assert len(api.QA_AUTHORITIES) == 2
    api.player.output = Output
    app = FastAPI()
    app.include_router(api.router)
    app.mount("/assets", StaticFiles(directory=stage/"ui"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        object.__setattr__(api.settings, "port", port)
        svc = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        worker = threading.Thread(target=svc.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic()+30
            while not svc.started:
                assert time.monotonic() < deadline
                time.sleep(.05)
            yield f"http://127.0.0.1:{port}", security.OWNER_SESSION_TOKEN
        finally:
            api.player.close()
            svc.should_exit = True
            worker.join(10)


def read(c, f, *updates, current=None, incident=None, proof=None, original=None,
         fail=None, alter=False, malformed=False):
    def raw(a):
        return (a if isinstance(a, bytes) else (f/a).read_bytes()) if a else b""
    backup = raw("backup.vp3b")
    files = [raw(p) for p in (original, current, incident, proof, *updates)]
    media = raw("media.vp3")
    if alter:
        media = media[:-1]+bytes([media[-1]^1])
    body = len(backup).to_bytes(2, "big")+raw("secret")+backup+b"".join(files)+media
    headers = {"Content-Type": "application/octet-stream", "X-VP3-Records":
               "0,0,0,0,1048577" if malformed else ",".join(str(len(x)) for x in files)}
    reply = c.post(PATH+"/open", headers=headers, content=body)
    if fail:
        assert reply.status_code == 409 and reply.json()["error"] == fail, reply.text
        return
    assert reply.status_code == 200, reply.text
    session = reply.json()
    assert "no-store" in reply.headers["cache-control"]
    def command(action, **kwargs):
        result = c.post(PATH, json=dict(ticket=session["ticket"], action=action, **kwargs))
        assert result.status_code == 200, result.text
        return result.json()
    views = [command("describe", track=i) for i in (0, 1, 2)]
    assert views[0] == views[2]
    assert "secret" not in repr(views) and "listener" not in repr(views)
    assert command("close", epoch=session["epoch"], value=None)["state"] == "empty"
    return views[:2]


def inspect(views, names, state, generation=1):
    a, b = views
    assert [x["credit"] for x in a["evidence"]] == names, a
    assert [x["credit"] for x in b["evidence"]] == ["B only"], b
    assert a["generation"] == generation
    assert a["history"][0]["state"] == state, a["history"]
    assert a["gap"] == (state in ("fork", "pending", "disputed"))
    return a


def check_browser(origin, token, qa):
    from playwright.sync_api import sync_playwright, expect

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        ctx = browser.new_context(viewport={"width": 390, "height": 780})
        ctx.add_cookies([{"name": "homeserver_owner", "value": token, "url": origin}])
        page = ctx.new_page()
        faults = []
        page.on("request", lambda r: faults.append(r.url) if not r.url.startswith(origin+"/") else None)
        page.on("pageerror", lambda e: faults.append(str(e)))
        page.set_default_timeout(15000)
        page.goto(origin+"/assets/owned-music-r7.html")
        for brand in BRANDS:
            f = qa/brand
            expect(page.locator("#unlock")).to_be_enabled()
            page.locator("#media").set_input_files(f/"media.vp3")
            page.locator("#backup").set_input_files(f/"backup.vp3b")
            page.locator("#secret").fill((f/"secret").read_text())
            page.locator("#records summary").click()
            page.locator("#corrections").set_input_files([f/"02.vp3u", f/"01.vp3u"])
            for field, file in [("original", "snapshot.vp3t"), ("latest", "current.vp3t"),
                                ("incident", "incident"), ("proof", "proof")]:
                page.locator("#"+field).set_input_files(f/file)
            page.locator("#unlock").click()
            expect(page.locator("#active")).to_be_visible()
            expect(page.locator("#details")).to_contain_text("independent pre-incident proof")
            assert not page.locator("#secret").input_value()
            page.locator("#recording summary").click()
            expect(page.locator("#evidence")).to_contain_text("Withdrawn")
            expect(page.locator("#evidence")).to_contain_text("A new keys")
            expect(page.locator("#evidence")).not_to_contain_text("A first")
            page.locator("#tracks").select_option("1")
            expect(page.locator("#evidence")).to_contain_text("B only")
            page.locator("#tracks").select_option("2")
            expect(page.locator("#evidence")).to_contain_text("A new keys")
            before = Output.count
            page.locator("#play").click()
            expect(page.locator("#play")).to_have_text("Pause")
            expect(page.locator("#seek")).not_to_have_value("0")
            assert Output.count > before
            assert not page.evaluate("document.documentElement.scrollWidth > innerWidth")
            page.locator("#close").click()
            expect(page.locator("#open")).to_be_visible()
        assert not faults, faults
        browser.close()
        print("PASS staged owner interface, both publishers, simulated audio and no off-host requests")


def check(stage, qa, task):
    import httpx
    sys.path.insert(0, str(stage))
    with server(stage) as (origin, token):
        if task == "browser":
            return check_browser(origin, token, qa)
        headers = {"Origin": origin, "X-VP3-Local": "owned-music-r7"}
        with httpx.Client(base_url=origin, headers=headers, trust_env=False, timeout=30) as c:
            assert c.post(PATH, json={"action": "status"}).status_code == 403
            c.cookies.set("homeserver_owner", token)
            for i, brand in enumerate(BRANDS):
                f, other = qa/brand, qa/BRANDS[1-i]
                if task == "ingest":
                    inspect(read(c, f), ["A first", "A other"], "original")
                    read(c, f, malformed=True, fail="record_limit")
                    read(c, f, (other/"01.vp3u").read_bytes(), fail="invalid_updates")
                    read(c, f, current=(other/"retired.vp3t").read_bytes(), fail="trust_required")
                    inspect(read(c, f, "02.vp3u", "01.vp3u", "02.vp3u"),
                            ["A new keys"], "withdrawn")
                    inspect(read(c, f, current="retired.vp3t"), ["A new keys"], "withdrawn", 2)
                    read(c, f, current="snapshot.vp3t", fail="trust_rollback")
                    read(c, f, current="current.vp3t", fail="history_required")
                    read(c, f, fail="history_required")
                    read(c, f, incident="incident", proof="proof", alter=True, fail="history_required")
                    read(c, f, incident="incident", proof=(other/"proof").read_bytes(), fail="history_required")
                    a = inspect(read(c, f, incident="incident", proof="proof"), ["A new keys"], "withdrawn", 3)
                    assert a["recovery"] == "witness" and a["history"][0]["serial"] == 64
                elif task == "restart":
                    a = inspect(read(c, f), ["A new keys"], "withdrawn", 3)
                    assert a["recovery"] == "witness"
                    read(c, f, current="retired.vp3t", fail="trust_rollback")
                    read(c, f, current="hidden.vp3t", fail="history_required")
                    a, b = read(c, f, incident="hidden-incident", proof="proof")
                    assert a["generation"] == 4 and not a["evidence"] and not b["evidence"] and a["gap"]
                elif task == "gap":
                    inspect(read(c, f, "confirm.vp3u"), ["A other"], "pending")
                    inspect(read(c, f), ["A other"], "pending")
                    inspect(read(c, f, "dispute.vp3u"), ["A first", "A other"], "confirmed")
                elif task == "fork":
                    a = inspect(read(c, f, "narrow.vp3u"), ["Shorter", "A other"], "corrected")
                    assert a["evidence"][0]["scope"] == [[0, 960000]]
                    inspect(read(c, f, "fork.vp3u"), ["A other"], "fork")
                    inspect(read(c, f, "narrow.vp3u"), ["A other"], "fork")
                print("PASS", brand, task, flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("qa", type=Path)
    parser.add_argument("--stage", type=Path)
    parser.add_argument("--task")
    parser.add_argument("--browser", action="store_true")
    args = parser.parse_args()
    qa = args.qa.resolve(strict=True)
    if args.stage:
        return check(args.stage, qa, args.task)
    with tempfile.TemporaryDirectory() as target:
        base = Path(target).resolve()
        stage = base/"stage"
        prepare(qa, stage)
        tasks = ["ingest", "restart", "gap", "fork"]
        if args.browser:
            tasks.append("browser")
        for task in tasks:
            profile = base/("ingest" if task == "restart" else task)
            subprocess.run([sys.executable, str(SCRIPT), str(qa), "--stage", str(stage), "--task", task],
                           cwd=stage, env=dict(os.environ, HOMESERVER_DATA_DIR=str(profile)), check=True)
            for artifact in (profile/"security"/"music-history-r7").glob("*"):
                raw = artifact.read_bytes()
                for brand in BRANDS:
                    for name in ("secret", "backup.vp3b", "media.vp3"):
                        assert (qa/brand/name).read_bytes() not in raw
                assert b"A new keys" not in raw


if __name__ == "__main__":
    main()
