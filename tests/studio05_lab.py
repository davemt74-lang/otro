"""Synthetic-only end-to-end test rig. Bind no listener and never request a device."""
from base64 import b64encode, b64decode
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
from playwright.sync_api import sync_playwright

from private_channel_r7 import certificates
from private_store_r7 import KEY
from protected_commits_r7 import bindings, store_at
from room_recovery_r7 import ACTIONS
from studio04_protected_test import OWNER
import studio04_render as renderer
from app.services import private_store as storage, protected_disks_r7 as disks
from app.services.private_access_r7 import Locked, require
from app.services.room_layout_r7 import studio_layout, STUDIO01_SHA256
from app.services.room_store_r7 import RoomStore
from app.services.studio04_jobs import _corners
from app.services.studio04_worker import digest, encode, read
from app.services.studio05_scan import Scan, Scope, pins, erase, K, N, MASKS, placement


def assets(cloud):
    result = {}
    for name, sha in pins()["assets"].items():
        raw = read(cloud/"modules"/name, 128*1024)
        require(digest(raw) == sha)
        result[name] = raw.decode()
    return (result["phone-room-capture-v1.js"].replace("export function ", "function "),
            result["phone-room-rehearsal-v1.js"].split("\n", 1)[1],
            result["phone-room-rehearsal-v1.css"])


def png(image):
    ok, raw = cv2.imencode(".png", image)
    require(ok)
    return bytearray(raw)


def data_url(raw):
    return "data:image/png;base64," + b64encode(raw).decode()


def inputs(base):
    """Render the public images only. Verify identity before sending to the lab client."""
    require(digest(base) == STUDIO01_SHA256)
    origin = np.array([.63, .002, .55])
    scene = renderer._scene(base, origin, dx=220_000)
    targets = pins()["frames"]
    frames = []
    for i, (eye, target) in enumerate(renderer._PUBLIC):
        pose = renderer._look(eye-origin, target-origin)
        rgb, _ = renderer._frame(scene, pose)
        bgr = rgb[:, :, ::-1]
        require(digest(bgr.tobytes()) == targets[i]["raw"])
        frames.append(data_url(png(bgr)))
    require(len(frames) == N)
    return frames


def _policy(js):
    sha = b64encode(hashlib.sha256(js.encode()).digest()).decode()
    return ("default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; "
            f"script-src 'sha256-{sha}'; form-action 'none'; connect-src 'none'; object-src 'none'")


def capture(core, frames, scan):
    """Use the reviewed phone module in offline Chromium. No persistent browser profile."""
    decoded = []
    measures = []
    events = []
    script = core + """
    let session;
    window.begin=async grant=>{
      session=createRoomCapture({grant,current:()=>grant,rig:studioRig(960,720)});
      await session.open({approved:true,handoff:true});
    };
    window.snap=async ([uri,index,masks])=>{
      const img=new Image(), board=document.createElement('canvas');
      img.src=uri;
      board.width=960;board.height=720;
      const ctx=board.getContext('2d',{willReadFrequently:true});
      try{
        await img.decode();
        ctx.drawImage(img,0,0);
        const raw=ctx.getImageData(0,0,960,720);
        ctx.clearRect(0,0,960,720);
        const report=session.frame({index,at:Date.now(),width:960,height:720,pixels:raw.data,
          registered:true,masks},{keep:true});
        if(!report.accepted||!report.quality||!report.floor||!report.coverage||!report.camera||
            raw.data.some(x=>x))throw Error(report.reason||'unqualified');
        ctx.putImageData(new ImageData(report.pixels,960,720),0,0);
        return [board.toDataURL('image/png'),report.K,report.metrics];
      }finally{
        ctx.clearRect(0,0,960,720);board.width=board.height=0;img.removeAttribute('src');
      }
    };
    window.done=()=>{const ok=session.release();session.close();return ok;};
    """
    html = ('<!doctype html><meta http-equiv="Content-Security-Policy" content="'+_policy(script)
            +'"><body><script>'+script+'</script></body>')
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"),
                                         args=["--disable-gpu", "--disable-software-rasterizer"])
            context = browser.new_context(offline=True, permissions=[], accept_downloads=False,
                                          service_workers="block")
            context.on("request", lambda _: events.append("network"))
            page = context.new_page()
            page.on("pageerror", lambda _: events.append("error"))
            page.set_content(html)
            page.evaluate("g => begin(g)", scan.viewer())
            for i, source in enumerate(frames):
                require(scan.valid("capture"))
                uri, k, metrics = page.evaluate("x => snap(x)", [source, i, MASKS])
                require(k == K and uri.startswith("data:image/png;base64,"))
                pic = cv2.imdecode(np.frombuffer(b64decode(uri.split(",")[1], validate=True), np.uint8),
                                   cv2.IMREAD_COLOR)
                require(pic is not None)
                try:
                    require(digest(pic.tobytes()) == pins()["frames"][i]["masked"])
                    decoded.append(png(pic))
                finally:
                    pic.fill(0)
                measures.append(metrics)
            require(page.evaluate("done()") and not events and not context.cookies())
            browser.close()
        require(scan.valid("capture"))
        return decoded, measures
    except Exception:
        erase(decoded)
        scan.cancel()
        raise


def perspective(fit):
    """Render the submitted boxes from a new camera. Colors are illustrative."""
    palette = dict(chair=[66,212,201], monitorLeft=[121,190,250], monitorRight=[121,190,250],
                   desk=[245,184,110], coffeeTable=[242,155,100], floor=[48,67,83],
                   back=[35,48,65], side=[30,43,60], lines=[72,95,111])
    triangles, colors, indices = [], [], []
    records = {key: dict(index=i) for i, key in enumerate(palette, 1)}
    def add(key, box):
        pts = np.array(list(_corners(box)))
        for ids, shade in [([0,1,3,2],.63), ([4,6,7,5],.72), ([0,4,5,1],.48),
                           ([2,3,7,6],1.), ([0,2,6,4],.92), ([1,5,7,3],.86)]:
            quad = pts[ids]
            triangles.extend(quad[[[0,1,2],[2,3,0]]])
            indices.extend([records[key]["index"]]*2)
            colors.extend([np.array(palette[key])*shade]*2)
    center = np.array(fit["shellCenter"])
    w, h, d = fit["shell"]
    origin = center-[0,h/2,0]
    def slab(key, xyz, size):
        add(key, dict(center=origin+xyz, size=size, yaw=0))
    slab("floor", [0,-.02,0],[w,.04,d])
    slab("back", [0,h/2,-d/2],[w,h,.02])
    slab("side", [-w/2,h/2,0],[.02,h,d])
    for x in np.arange(-w/2,w/2,.5):
        slab("lines",[x,.001,0],[.007,.002,d])
    for z in np.arange(-d/2,d/2,.5):
        slab("lines",[0,.001,z],[w,.002,.007])
    for obj in fit["objects"]:
        for part in obj.get("parts",[obj]):
            add(obj["id"],part)
    pose = renderer._look(origin+[1.85,2.35,2.88],origin+[-.12,.66,-.68])
    image, layers = renderer._frame((records, np.array(triangles), indices, colors), pose)
    image[layers["labels"] == 0] = [11,23,35]
    return data_url(png(image[:,:,::-1]))


def compile_review(sources, frames, fit, fingerprint):
    core, ui, css = sources
    js = core + "\n" + ui
    data = encode(dict(frames=frames, candidate=dict(image=perspective(fit), shell=fit["shell"],
                                 objects=len(fit["objects"]), receipt=fingerprint))).decode()
    require("<" not in data)
    return (f'<!doctype html><html lang="en"><meta charset="utf-8">'
            f'<meta http-equiv="Content-Security-Policy" content="{_policy(js)}">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>Studio 01 · Private scan rehearsal</title><style>{css}</style>'
            f'<body><main id="scan"></main><script id="fixture" type="application/json">{data}</script>'
            f'<script type="module">{js}</script></body></html>').encode()


def reopen(control):
    store = storage.PrivateStore(control, OWNER.account, KEY)
    rooms = RoomStore(store, current=lambda scope, site, action:
                      scope == OWNER and site == "office" and action in ACTIONS)
    return rooms, rooms.open(OWNER, site="office", actions=ACTIONS, owner_confirmed=True)


@contextmanager
def disposable_store(path):
    with patch.object(disks, "bind", side_effect=bindings), \
         patch.object(disks, "_volume", side_effect=lambda p: p.name):
        _, paths = store_at(path)
        yield paths[0]


def run(cloud, root, via, *, inspect_reopened=None):
    sources = assets(cloud)
    base = read(cloud/"assets/ddd-room-v1/studio.glb", 2_000_000)
    samples = inputs(base)
    (home, h), (phone, p), _ = certificates(root)
    with disposable_store(root) as control:
        rooms, access = reopen(control)
        r0 = rooms.save(access, operation="create", base=base, layout=studio_layout(base), parent=None)
        current = Scope(OWNER.account, OWNER.profile, "StudioPhone", "R7Lab", "office",
                        rooms.record(access), r0["head"], access.writer, p, h, 1, OWNER.device)
        source = payload = ()
        scan = Scan(current, lambda: current, approved=True, released=True)
        try:
            source, metrics = capture(sources[0], samples, scan)
            binding = scan.handoff(source, approved=True)
            token = scan.send(binding, source, home=home, phone=phone, via=via)
            require(scan.send(binding, source, home=home, phone=phone, via=via) == token)
            scan.seal(token, process=True, continue_locally=False, seconds=120)
            payload = scan._payload  # Audit the underlying buffers after release.
            scan.reconstruct()
            require(all(not any(b) for b in (*source, *payload)))
            rooms.close(access)
            access = rooms.open(OWNER, site="office", actions=ACTIONS, owner_confirmed=True)
            fit, sha = scan.review(rooms, access, owner=True)
            require(rooms.read(access)["head"] == r0["head"])
            plan = placement(fit, studio_layout(base), r0["head"])
            moves = {item["id"]: item["value"] for item in plan["steps"]}
            require(set(moves) == {"desk", "chair"} and abs(moves["desk"]["x"]-220000) <= 10000
                    and abs(moves["chair"]["z"]-155000) <= 10000)
            try:
                scan.keep(rooms, access, expected=sha, approved=False)
                raise AssertionError("transfer cannot grant retention")
            except Locked:
                require(rooms.read(access)["head"] == r0["head"])
            r1 = scan.keep(rooms, access, expected=sha, approved=True)
            require(r1["status"] == "saved_protected")
            rooms.reset()
            for _ in range(2):
                rooms, access = reopen(control)
                stored = rooms.read(access)
                require(stored["head"] == r1["head"] and stored["index"] == 1)
                require(rooms.receipt(access, operation=r1["operation"]) == r1)
                require(stored["history"][-1]["editor"] == plan)
                require(set(stored["history"][-1]["layout"]["objects"]) == set(studio_layout(base)["objects"]))
                require(b".png" not in encode(stored["history"]) and b"data:image" not in encode(stored["history"]))
                if inspect_reopened is not None:
                    # Only the public synthetic geometry goes to the next rehearsal.
                    inspect_reopened(encode(stored["layout"]), stored["index"])
                    require(rooms.read(access)["head"] == r1["head"])
                rooms.reset()
            summary = dict(scope="synthetic Studio 01 only", via=via, maskedFrames=N, metrics=metrics,
                           inputBytes=sum(n for n,_ in binding.parts), candidateSha256=sha,
                           shell=fit["shell"], objects=[i["id"] for i in fit["objects"]],
                           kept=plan["steps"], receipt=r1["status"], acceptedRevisions=1,
                           directDevice=False, simulatedDisks=True, reopened=2, purgedBuffers=True)
            return compile_review(sources, samples, fit, sha), summary
        finally:
            scan.cancel()
            erase(source)
            erase(payload)
            rooms.reset()
