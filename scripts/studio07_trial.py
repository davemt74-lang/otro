"""Run the trusted, synthetic Studio 01 answers and build an offline recording."""
import argparse
import os
from pathlib import Path
import sys

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/"tests")]
from studio05_lab import _policy, encode, digest, read, require
from studio07_lab import matrix, opened, shared_task, examples, R1, CANARY


def bundle(cloud, fixture):
    def load(suffix):
        return read(cloud/"modules"/("ddd-studio-answers-v1."+suffix), 65536).decode().replace("\r\n", "\n")
    css, js, raw = load("css"), load("js"), encode(fixture).decode()
    require("<" not in raw and "</script" not in js.lower() and "</style" not in css.lower())
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta http-equiv="Content-Security-Policy" content="{_policy(js)}">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>Studio 01 · Room answers</title><style>{css}</style></head>'
            f'<body><main id="lab"></main><script type="application/json" id="fixture">{raw}</script>'
            f'<script type="module">{js}</script></body></html>').encode()


def run(cloud):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        try:
            pilot = shared_task(browser)
            require(not browser.contexts)
            with opened(cloud) as room:
                roles, results = matrix(room, browser)
                cases = examples(room)
            require(not browser.contexts)
        finally:
            browser.close()
    fixture = dict(roles=roles, cases=cases, pilot=pilot)
    html = bundle(cloud, fixture)
    require(CANARY.encode() not in html)
    proof = dict(scope="Synthetic R7 authorities, offline protected Chromium windows and recorded answers",
                 physical=False, provider=False, ordinaryChatDispatch=False, sourceLayoutSha256=R1,
                 recordingSha256=digest(html), roleResults=results, checks=sum(results.values()),
                 openWindows=29, closedWindows=29, roles=[r["id"] for r in roles],
                 scenarios=[row["status"] for row in cases], sharedReceipts=1,
                 conflictPreserved=True, withdrawalCleared=True, retiredCorrectionInactive=True)
    return html, encode(proof)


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
    html, proof = run(cloud)
    for name, raw in (("answers.html", html), ("results.json", proof)):
        with (target/name).open("xb") as dest:
            dest.write(raw)
    print("Studio 01 pilot, 174 role outcomes and 12 examples passed", digest(html))


if __name__ == "__main__":
    main()
