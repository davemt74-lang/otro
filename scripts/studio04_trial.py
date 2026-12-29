"""R5 Phase 4. Run a synthetic private comparison. There is no real capture option."""
import argparse
import base64
import hashlib
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/"tests")]
from app.services.room_layout_r7 import STUDIO01_SHA256
from app.services.studio04_jobs import JobQueue, context_for, eligibility, identity, toolchain
from app.services.studio04_worker import (DEFAULT_PINS, Halt, LIMITS, METHODS, capture, check,
                                          digest, encode, fingerprint, parse, read)
import studio04_grade as grader
from studio04_render import generate


def write(path, data):
    with path.open("xb") as dst:
        dst.write(data)
        dst.flush()
        os.fsync(dst.fileno())


def image(path):
    return "data:image/png;base64," + base64.b64encode(read(path, 3_000_000)).decode("ascii")


def report(cloud, snapshot):
    """Only synthetic fixture output is eligible for this local, self-contained view."""
    assets = []
    for suffix in ("css", "js"):
        raw = read(cloud/"modules"/f"ddd-studio-review-v1.{suffix}", 150000)
        name = "modules/ddd-studio-review-v1."+suffix
        check(digest(raw) == parse(read(DEFAULT_PINS, 4096))["review"][name], "unreviewed_display")
        assets.append(raw.decode())
    css, js = assets
    script_hash = base64.b64encode(hashlib.sha256(js.encode()).digest()).decode()
    policy = ("default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; "
              f"script-src 'sha256-{script_hash}'; form-action 'none'; connect-src 'none'")
    data = encode(snapshot).decode().replace("<", r"\u003c")
    return (f'<!doctype html><html lang="en"><meta charset="utf-8">'
            f'<meta http-equiv="Content-Security-Policy" content="{policy}">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>Studio 01 · Reconstruction review</title><style>{css}</style>'
            f'<body><main id="review"></main><script id="snapshot" type="application/json">{data}</script>'
            f'<script>{js}</script></body></html>').encode()


def preflight(cloud, folder, seed):
    sample = cloud/"assets/ddd-room-v1/studio.glb"
    check(digest(read(sample, 2_000_000)) == STUDIO01_SHA256, "unreviewed_source")
    generate(sample, folder, seed=seed)
    return grader.qualify_set(folder)


def run_fits(folder, out, plan, *, priority=lambda: False):
    """No held-out frame, scope, metadata, other candidate or prior pose crosses into a fit."""
    check(plan["status"] == "passed", "inconclusive_evidence")
    sealed = {}
    active = [None]
    queue = JobQueue(lambda: active[0], priority=priority)
    try:
        # Estimated first. Both directions also run in independent, fresh workers.
        for pose in ("B2", "B1"):
            for key in grader.CASES:
                files = capture(folder/key/"inputs", pose == "B1")
                active[0] = context_for(files, revision=plan["cases"][key]["evidenceSha256"])
                for method in METHODS:
                    started = time.monotonic()
                    name = f"{pose}-{method}-{key}"
                    target = out/name
                    target.mkdir(mode=0o700)
                    ticket = queue.submit(active[0], files, method)
                    try:
                        receipt, result, glb = queue.receive(ticket)
                    except (Halt, OSError) as exc:
                        # Retain an explicit refusal. No alternate provider or replay.
                        result, glb = None, None
                        receipt = dict(ticket=ticket, method=method, evidence=fingerprint(files),
                                       elapsedMs=round(1000*(time.monotonic()-started)), glb=None,
                                       unavailable=str(exc) if isinstance(exc, Halt) else "local_runtime")
                    finally:
                        queue.cancel(ticket)
                    write(target/"result.json", encode(result))
                    write(target/"receipt.json", encode(receipt))
                    if glb:
                        write(target/"candidate.glb", glb)
                    sealed[name] = dict(result=digest(encode(result)), receipt=digest(encode(receipt)),
                                        glb=receipt["glb"])
                    print("Closed", name, receipt.get("unavailable", "ok"), receipt["elapsedMs"], "ms", flush=True)
    finally:
        queue.close()
    frozen = encode(sealed)
    write(out/"sealed.json", frozen)
    return digest(frozen)


def read_fit(path, expected):
    result = read(path/"result.json", 131072)
    receipt = read(path/"receipt.json", 65536)
    check(digest(result) == expected["result"] and digest(receipt) == expected["receipt"], "changed_fit")
    if expected["glb"]:
        check(digest(read(path/"candidate.glb", 8*1024**2)) == expected["glb"], "changed_export")
    return parse(receipt), parse(result)


def evaluate(folder, out, plan, seal):
    """Reveal the private comparisons only after every raw output is frozen."""
    raw = read(out/"sealed.json", 65536)
    check(digest(raw) == seal, "changed_trial")
    sealed = parse(raw)
    check(len(sealed) == 2*len(METHODS)*len(grader.CASES), "incomplete_trial")
    check(grader.qualify_set(folder) == plan, "changed_evidence")
    reports = []
    for pose in ("B1", "B2"):
        cameras = {}
        for method in METHODS:
            trial, cases = {}, {}
            for key in grader.CASES:
                name = f"{pose}-{method}-{key}"
                target = out/name
                receipt, answer = read_fit(target, sealed[name])
                files = capture(folder/key/"inputs", pose == "B1")
                ctx = context_for(files, revision=plan["cases"][key]["evidenceSha256"])
                check(receipt["evidence"] == fingerprint(files) and receipt["method"] == method
                      and receipt["ticket"] == identity(ctx, method),
                      "stale_evidence")
                if answer is not None:
                    check(receipt["raw"] == digest(encode(answer)) and receipt["model"] == toolchain(),
                          "stale_model")
                    if pose == "B1":
                        cameras[key] = [f["pose"] for f in parse(files["capture.json"])["frames"]]
                    check(answer["poses"] == cameras.setdefault(key, answer["poses"]), "different_poses")
                trial[key] = answer
                overlay = target/"comparison.png"
                scores = grader.grade(folder/key, answer, overlay=overlay)
                if answer is not None:
                    check(scores.get("evidenceSha256") == plan["cases"][key]["evidenceSha256"]
                          and scores.get("resultSha256") == sealed[name]["result"], "unverified_grade")
                cases[key] = dict(grade=scores, fit=answer, blender=bool(receipt["glb"]),
                                  elapsedMs=receipt["elapsedMs"], corrected="not_run",
                                  reference=image(folder/key/"private/h00.png"),
                                  overlay=image(overlay) if overlay.is_file() else None)
                write(target/"metrics.json", encode(scores))
            summary = grader.compare(folder, trial)
            if all(v is not None for v in trial.values()):
                check(summary.get("planSha256") == plan["planSha256"], "evidence_changed_during_grade")
            reports.append(dict(pose=pose, method=method, summary=summary, cases=cases))
            print(pose, method, summary["status"], flush=True)
        simple, refined, hints = reports[-3:]
        for previous, trial in ((simple, refined), (refined, hints)):
            trial["decision"] = eligibility(previous, trial, plan["planSha256"], privacy_ok=True)
    return reports


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cloud", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path, help="New local directory outside both checkouts")
    args = parser.parse_args()
    os.umask(0o077)
    cloud = args.cloud.resolve(strict=True)
    report(cloud, {})  # Verify both local display assets before any rendering.
    output = args.output.resolve()
    if output.is_relative_to(ROOT) or output.is_relative_to(cloud):
        parser.error("Keep test results outside both checkouts")
    output.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(prefix="studio04-grader-") as work:
        root = Path(work)
        seed = secrets.randbits(64)
        pre = preflight(cloud, root, seed)
        rules = dict(seed=seed, scope="synthetic only", limits=LIMITS, manualCorrections=0,
                     pinned=toolchain(), inputs=pre, python=sys.version.split()[0],
                     generator=digest((ROOT/"tests/studio04_render.py").read_bytes()),
                     control="P3 direct copy, no inference credit")
        write(output/"protocol.json", encode(rules))
        print("Qualification", pre["status"], pre.get("reasons"), flush=True)
        if pre["status"] != "passed":
            return 2
        seal = run_fits(root, output, pre)
        check(toolchain() == rules["pinned"] and encode(rules) == (output/"protocol.json").read_bytes(),
              "trial_changed")
        rows = evaluate(root, output, pre, seal)
        snapshot = dict(revision=pre["planSha256"][:12], runs=rows)
        summary = parse(encode(snapshot))
        for row in summary["runs"]:
            for item in row["cases"].values():
                for field in ("reference", "overlay", "fit"):
                    item.pop(field)
        write(output/"summary.json", encode(dict(**summary, seal=seal, scope="synthetic only",
                                                promotion=False, live=False)))
        write(output/"review.html", report(cloud, snapshot))
        # Completion means measurements are available. Only each graded status conveys accuracy.
        return 0 if all(row["summary"]["status"] in ("passed", "failed") for row in rows) else 3


if __name__ == "__main__":
    sys.exit(main())
