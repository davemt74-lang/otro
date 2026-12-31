"""Two real browser views and both HTTP services, on a disposable loopback only.

Set VP3_CLOUD_SOURCE to the corresponding reviewed Cloud checkout. No live
credentials, private content, external calls, physical drives or camera needed.
"""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import hashlib
import json
import os
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import math
import struct
import wave

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from playwright.sync_api import sync_playwright, expect
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
CLOUD = Path(os.environ["VP3_CLOUD_SOURCE"]).resolve(strict=True)
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
assert (CLOUD / "phone-diagnostics-transport-r7.js").read_text() == (ROOT / "ui/phone-peer-r7.js").read_text()


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def snapshot(path):
    return {p.relative_to(path): hashlib.sha256(p.read_bytes()).digest() for p in path.rglob("*") if p.is_file()}


def run(scope, tmp):
    directory = tmp / "data"
    directory.mkdir()
    os.environ.update(HOME=str(tmp), USERPROFILE=str(tmp), LOCALAPPDATA=str(tmp), HOMESERVER_DATA_DIR=str(directory))
    from app.config import settings
    from app import private_storage_api as local, protection_api_r7 as api, phone_diagnostics_r7 as route
    from app.services import protected_disks_r7 as disks, system_health_r7 as health
    from app.services import https_bridge_session, remote_identity
    from app.security import OWNER_SESSION_TOKEN
    from protected_commits_r7 import operation, bindings, KEY

    scope.enter_context(patch.object(disks,"bind",side_effect=bindings))
    scope.enter_context(patch.object(disks,"_volume",side_effect=lambda p:p.name))
    drives = [tmp / name for name in ("one","two")]
    for disk in drives:
        disk.mkdir()
    owner = local._local(True,protected_paths=drives,retained_key=KEY)
    receipt = owner.save(**operation())
    assert receipt["status"] == "saved_protected"
    device = remote_identity.load_or_create_remote_identity()["device_id"]
    token = secrets.token_urlsafe(48)
    https_bridge_session.save_https_session(route._POLL,token)
    before = [snapshot(path) for path in [directory, *drives]]

    site, sessions, database = tmp / "web", tmp / "sessions", tmp / "data.sqlite"
    php = os.environ.get("VP3_PHP_BINARY", "php")
    subprocess.run(["node","--input-type=module","-e",
        "import {preparePhoneSite} from './tests/fixtures/phone-site-v1.mjs';preparePhoneSite(...process.argv.slice(1));",
        str(CLOUD),str(site),str(sessions),php],cwd=CLOUD,check=True)
    seed = json.loads(subprocess.check_output([php,"-r",
        'require $argv[1];echo json_encode(phone_diagnostics_fixture_r7(new PDO("sqlite:".$argv[2])));',
        str(CLOUD/"tests/phone-diagnostics-fixture-r7.php"),str(database)]))
    db = sqlite3.connect(database)
    scope.callback(db.close)
    db.executescript("""CREATE TABLE homeserver_https_sessions(user_id INTEGER,device_id TEXT,
       session_token_hash TEXT,status TEXT,last_seen_at TEXT);
       CREATE TABLE homeserver_connections(user_id INTEGER,device_id TEXT,homeserver_token_enc TEXT,
       relay_token_enc TEXT,status TEXT);""")
    db.execute("INSERT INTO homeserver_https_sessions VALUES(1,?,?,'active',CURRENT_TIMESTAMP)",
               (device,hashlib.sha256(token.encode()).hexdigest()))
    db.execute("INSERT INTO homeserver_connections VALUES(1,?,'test',NULL,'paired')",(device,))
    db.commit()
    def chat():
        return db.execute("SELECT COUNT(*) FROM chat_messages").fetchone()
    initial = chat()
    # Simulate the normal native bridge heartbeat only on this dummy row.
    idle = threading.Event()
    def keep_contact():
        connection = sqlite3.connect(database)
        try:
            while not idle.wait(4):
                connection.execute("UPDATE homeserver_https_sessions SET last_seen_at=CURRENT_TIMESTAMP")
                connection.commit()
        finally:
            connection.close()
    heartbeat = threading.Thread(target=keep_contact,daemon=True)
    heartbeat.start()
    scope.callback(heartbeat.join,5)
    scope.callback(idle.set)
    address = "127.0.0.1:"+str(port())
    cloud_url = "http://"+address
    pool = {"start_new_session":True,"env":dict(os.environ,PHP_CLI_SERVER_WORKERS="4")} if os.name=="posix" else {}
    cloud = subprocess.Popen([php,"-d","session.save_path="+str(sessions),"-d","sys_temp_dir="+str(tmp),
            "-d","display_errors=0","-S",address,"-t",str(site)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,**pool)
    scope.callback(cloud.wait,5)
    if pool:
        scope.callback(os.killpg,cloud.pid,signal.SIGTERM)
    else:
        scope.callback(cloud.terminate)
    # Give the native client its own PHP worker. The phone page may hold
    # connections open, which otherwise stalls the single-threaded CLI host.
    signal_address="127.0.0.1:"+str(port())
    worker = subprocess.Popen([php,"-d","session.save_path="+str(sessions),"-d","sys_temp_dir="+str(tmp),
        "-d","display_errors=0","-S",signal_address,"-t",str(site)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    scope.callback(worker.wait,5)
    scope.callback(worker.terminate)
    scope.enter_context(patch.object(route,"_SIGNAL","http://"+signal_address+"/api/homeserver-phone-r7.php"))
    object.__setattr__(settings,"port",port())
    app = FastAPI()
    app.include_router(api.router)
    app.include_router(route.router)
    app.mount("/assets", StaticFiles(directory=ROOT/"ui"))
    scope.enter_context(health.observing(app))
    server = uvicorn.Server(uvicorn.Config(app,host="127.0.0.1",port=settings.port,log_level="warning"))
    thread = threading.Thread(target=server.run,daemon=True)
    thread.start()
    scope.callback(thread.join,5)
    scope.callback(setattr,server,"should_exit",True)
    base = "http://127.0.0.1:"+str(settings.port)
    pw = scope.enter_context(sync_playwright())
    # A speech-level synthetic input, then a pause. Chromium's default fake
    # mic saturates the Opus output and correctly trips the clipping check.
    probe = tmp / "mic.wav"
    with wave.open(str(probe),"wb") as tone:
        tone.setparams((1,2,48000,0,"NONE","not compressed"))
        tone.writeframes(b"".join(struct.pack("<h",int(4600*math.sin(2*math.pi*340*n/48000)))
                                  for n in range(144000))+bytes(96000))
    browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"),
        args=["--allow-loopback-in-peer-connection","--use-fake-device-for-media-stream","--use-fake-ui-for-media-stream",
              "--use-file-for-fake-audio-capture="+str(probe)])
    scope.callback(browser.close)
    home = browser.new_page(viewport={"width":1024,"height":900})
    phone = browser.new_page(viewport={"width":390,"height":844},is_mobile=True,service_workers="block")
    failures = []
    def only_local(route):
        if route.request.url.startswith((base+"/",cloud_url+"/")):
            return route.continue_()
        return route.abort()
    for page in (home,phone):
        page.set_default_timeout(12500)
        page.on("pageerror",lambda err: failures.append(err.name))
        page.route("**/*",only_local)
    home.context.add_cookies([dict(url=base,name="homeserver_owner",value=OWNER_SESSION_TOKEN,httpOnly=True,sameSite="Strict")])
    phone.context.add_cookies([dict(domain="127.0.0.1",path="/api/phone-location-v1.php",name="vp3_phone_device_v1",
                                    value=seed["token"],httpOnly=True,sameSite="Strict")])
    # This host has only a loopback interface. Allow fake-device permission
    # in Chromium's harness for loopback ICE discovery. Keep real page policy
    # intact and fail any attempt to capture on the receiver.
    home.context.grant_permissions(["camera","microphone"],origin=base)
    home.add_init_script("""window.pcInputs=0; navigator.mediaDevices.getUserMedia=()=>{
        window.pcInputs++; throw new Error("Unexpected PC input");};""")
    phone.context.grant_permissions(["camera","microphone"],origin=cloud_url)
    # Only the virtual lens setting is simulated. Use real capture, encryption,
    # transport, decoding and presentation in separate Chromium contexts.
    phone.add_init_script("""const original=navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
      window.opened=[];navigator.mediaDevices.getUserMedia=async c=>{
        const lens=c.video?.facingMode?.exact;
        const result=await original(lens?{video:true,audio:false}:c);
        window.opened.push(...result.getTracks());
        for(const t of result.getVideoTracks()){
          const read=t.getSettings.bind(t);
          t.getSettings=()=>({...read(),facingMode:lens});
        }
        return result;
      };""")
    try:
        assert home.goto(base+"/assets/phone-check-r7.html").ok
        assert "Saved protected" not in home.inner_text("body")
        home.click("a[href$='#phoneTest']")
        home.get_by_text("Saved protected",exact=True).wait_for()
        assert phone.goto(cloud_url+"/phone-location.php").ok
        phone.click("#phone-tab-connection")
        phone.click("#phone-health summary")
        prefix="#phone-diagnostics-"
        def press(key):
            phone.click(prefix+key)
        def start(lens,sound):
            db.execute("UPDATE homeserver_https_sessions SET last_seen_at=CURRENT_TIMESTAMP")
            db.commit()
            press("open")
            home.click("#findPhones")
            home.wait_for_selector("#phoneOptions")
            if lens:
                home.select_option("#phoneLens",lens)
            if sound:
                home.check("#phoneMic")
            home.click("#phoneInvite")
            home.wait_for_selector("#phoneKey")
            key=home.inner_text("#phoneKey")
            assert len(key.replace(" ",""))==26
            phone.fill(prefix+"key",key)
            press("review")
            phone.wait_for_selector(prefix+"approval")
            assert not phone.evaluate("opened.some(t=>t.readyState==='live')")
            if lens:
                press("video")
                phone.wait_for_selector(prefix+"preview")
            if sound:
                press("audio")
                phone.check(prefix+"sound")
            press("share")
            if lens:
                home.wait_for_selector('#phoneCameraState[data-delivered="true"]')
            if sound:
                home.wait_for_selector('#phoneMicState[data-delivered="true"]')
            assert home.inner_text("#phoneKey")==""
            assert "Saved protected" in home.inner_text("body")
            assert chat()==initial
            assert not failures, failures
            print("PASS real direct peer",lens or "camera off","mic",sound,flush=True)
        def released():
            expect(phone.locator("#phone-diagnostics-lights")).to_contain_text("Camera off · Mic off",timeout=12500)
            assert phone.evaluate("opened.every(t=>t.readyState==='ended')")
            expect(home.locator("#phonePicture")).to_have_js_property("srcObject",None,timeout=12500)
            assert not home.inner_text("#phoneKey")
            assert chat()==initial
            press("close")
        start("environment", True)
        for width in [320,390,1024]:
            home.set_viewport_size({"width":width,"height":850})
            assert home.evaluate("document.documentElement.scrollWidth<=innerWidth")
        press("audio")
        expect(home.locator("#phoneMicState")).to_have_text("Off",timeout=12500)
        home.wait_for_selector('#phoneCameraState[data-delivered="true"]')
        home.click("#phoneStop")
        expect(home.locator("#phoneStatus")).to_contain_text("Phone and HomeServer stopped",timeout=12500)
        released()
        print("PASS independent stop and two-sided release",flush=True)
        start("",True)
        assert phone.evaluate("opened.filter(t=>t.kind==='video').length") == 1
        press("stop")
        released()
        start("user",False)
        settings.restore_dir.mkdir(exist_ok=True)
        (settings.restore_dir/"pending").mkdir()
        home.click("#check")
        home.get_by_text("Recovery takes priority",exact=True).wait_for()
        released()
        assert home.is_disabled("#findPhones")
        assert "Saved protected" not in home.inner_text("body")
        assert [snapshot(path) for path in [directory,*drives]]==before
        assert home.evaluate("pcInputs") == 0
        assert not failures, failures
        print("PASS recovery priority. No Chat posts or changes to protected files, device secrets or local session.",flush=True)
    except Exception:
        for page, selector in [(home,"#phoneStatus"),(home,"#phoneCameraDetail"),(home,"#phoneMicDetail"),
                               (phone,"#phone-diagnostics-status"),(phone,"#phone-diagnostics-remote")]:
            if page.locator(selector).count():
                print(selector, page.text_content(selector)[:180])
        print("Page failures",failures)
        raise


if __name__=="__main__":
    with ExitStack() as scope:
        run(scope, Path(scope.enter_context(TemporaryDirectory(prefix="r7-phone-"))))
