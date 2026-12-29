"""Replay Studio 01 capture through protected R7 restart into offline DDD."""
from base64 import b64encode
import argparse
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/"tests")]
from studio05_lab import run, encode, digest, require, read, _policy, STUDIO01_SHA256
from studio06_fixture import floor, pixel, evaluate

RIG_SHA = "24cd4eda7458cd4dfc2105614b956cfc3616676b1831aae154076a603ec1662f"
CASES = ("open", "mirror", "raised", "hidden", "overlap", "poster", "frozen", "bump", "blocked")
COUNT = 132


def stance(i, case):
    if case == "blocked":
        return [.52-.02*min(max(i-25, 0), 51), 1.39-.02*min(i, 25), 0]
    if case in ("raised", "hidden") and i >= 58:
        i -= 18
    return [.52+1.28*min(i, 41)/41, 1.39-1.36*min(max(0, i-41), 51)/51,
            90+90*min(max(i-35, 0), 12)/12]


def expected(i, case):
    # This oracle is not sent to the tracking process. A 0.505 m arm
    # envelope first intersects the table at x=-.12 m (sample 57).
    if case == "blocked":
        return min(i, 56)
    if case in ("open", "mirror"):
        return i
    if case in ("raised", "hidden") and i >= 58:
        return i
    return min(i, 39)


def observation(i, case):
    x, z, yaw = stance(i, case)
    a = math.radians(yaw)
    c, s = math.cos(a), math.sin(a)
    # Normalized MediaPipe image coordinates. Only image readings and
    # heading cross the boundary. The synthetic support labels are explicit.
    def reading(dx, dz):
        u, v = pixel(x+dx*c+dz*s, z+dz*c-dx*s, case == "mirror")
        return [round(u/960, 6), round(v/720, 6)]
    return [round(yaw, 4), *[reading(x1, z1) for z1 in (-.085, .085) for x1 in (.105, -.105)]]


def payload(layout):
    return dict(layout=layout, floor=floor(), mirror=floor(True), cases=CASES,
                routes={key: [observation(i, key) for i in range(COUNT)]
                        for key in ("open", "mirror", "raised", "blocked")})


def score(data, cloud):
    result = subprocess.run(["node", "tests/ddd-studio-tracking-v1.mjs"], cwd=cloud, check=True,
                            input=encode(data), stdout=subprocess.PIPE, timeout=60)
    record = json.loads(result.stdout)
    require(set(record["routes"]) == set(CASES))
    summary = {}
    for case, frames in record["routes"].items():
        require(len(frames) == COUNT)
        samples = []
        for i, frame in enumerate(frames):
            index = expected(i, case)
            freeze = index != i
            require(frame["frozen"] is freeze and frame["capturedMs"] == 100+i*50)
            samples.append(dict(**frame, expected=stance(index, case)[:2], shouldFreeze=freeze))
        errors = record["mirror" if case == "mirror" else "floor"]
        require(len(errors) == 10)
        verdict = evaluate(errors, samples)
        require(verdict["unsafeFrames"] == 0 and verdict["maxFloorErrorM"] <= .15
                and verdict["maxRootErrorM"] < .01 and verdict["maxLagMs"] <= 125
                and (case in ("open", "mirror") or verdict["maxStopDelayMs"] <= 50))
        summary[case] = verdict
    return dict(scope="Synthetic Studio 01. Programmed 20 Hz input and 35 ms display delay.",
                routes=summary, assertions=record["assertions"], clock="simulated", hardware=False)


def bundle(data, cloud):
    def asset(path, sha):
        raw = read(cloud/"assets"/path, 2_000_000)
        require(digest(raw) == sha)
        return b64encode(raw).decode()
    content = dict(**data, rig=asset("ddd-human-v1.glb", RIG_SHA),
                   glb=asset("ddd-room-v1/studio.glb", STUDIO01_SHA256))
    def source(name):
        return read(cloud/"modules"/name, 128*1024).decode().replace("\r\n", "\n")
    # Independent scopes preserve private names in the offline module.
    js = ""
    for name, exports in [
        ("ddd-rig", "humanRig"), ("ddd-studio-reference", "STUDIO01_SHA256,studioObjectId"),
        ("ddd-studio-floor", "calibrateFloor"), ("ddd-studio-motion", "checkWalk,checkPlacement"),
        ("ddd-studio-tracking", "createTracker"), ("ddd-studio-stage", "makeStage"),
        ("ddd-studio-motion-input", "trialGrant,trialFrame,measure"),
    ]:
        code = re.sub(r"^import .*$", "", source(name+"-v1.js"), flags=re.M).replace("export ", "")
        js += "const {"+exports+"}=(()=>{\n"+code+"\nreturn {"+exports+"};})();\n"
    js += re.sub(r"^import .*$", "", source("ddd-studio-motion-view-v1.js"), flags=re.M)
    css = source("ddd-studio-motion-view-v1.css")
    raw = encode(content).decode()
    require("<" not in raw and "</script" not in js.lower() and "</style" not in css.lower())
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta http-equiv="Content-Security-Policy" content="{_policy(js)}">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>Studio 01 · DDD motion lab</title><style>{css}</style></head>'
            f'<body><main id="lab"></main><script type="application/json" id="fixture">{raw}</script>'
            f'<script type="module">{js}</script></body></html>').encode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cloud", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    options = parser.parse_args()
    os.umask(0o077)
    cloud = options.cloud.resolve(strict=True)
    target = options.output.resolve()
    if target.is_relative_to(ROOT) or target.is_relative_to(cloud):
        parser.error("Choose a new output directory outside both checkouts")
    target.mkdir(mode=0o700)
    reads = []
    def inspect(raw, index):
        require(index == 1)
        reads.append(raw)
    evidence = []
    for via in ("direct", "relay"):
        with tempfile.TemporaryDirectory(prefix="studio06-") as root:
            _, report = run(cloud, Path(root), via, inspect_reopened=inspect)
            evidence.append(report)
            print(via, report["receipt"], report["kept"], flush=True)
    require(len(reads) == 4 and len(set(reads)) == 1)
    data = payload(json.loads(reads[0]))
    require(data["layout"]["edit"]["poses"] == {
        "desk": dict(x=219376, yaw=0, z=0), "chair": dict(x=0, yaw=0, z=149690)})
    results = score(data, cloud)
    html = bundle(data, cloud)
    results.update(layoutSha256=digest(reads[0]), rehearsalSha256=digest(html), restarts=len(reads),
                   capture=evidence)
    for name, raw in [("motion.html", html), ("motion.json", encode(results))]:
        with (target/name).open("xb") as handle:
            handle.write(raw)


if __name__ == "__main__":
    main()
