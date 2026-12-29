"""Run the R5 Phase 2 and Phase 3 paired tests without a configured owner or devices."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SUITES = ("motion", "editor_port", "editor_recovery", "editor_abandon", "editor_browser", "editor_launcher")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cloud", type=Path, required=True, help="Matching VP3 Phase 3 checkout")
    cloud = parser.parse_args().cloud.resolve(strict=True)
    node = shutil.which("node")
    if not node:
        parser.error("Node 22 or later is required")
    if "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH" not in os.environ:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as driver:
            chromium = driver.chromium.executable_path
    else:
        chromium = os.environ["PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"]
    with tempfile.TemporaryDirectory(prefix="studio-editor-") as directory:
        scratch = Path(directory).resolve()
        env = dict(os.environ, HOME=str(scratch), USERPROFILE=str(scratch), LOCALAPPDATA=str(scratch),
                   TMPDIR=str(scratch), TEMP=str(scratch), TMP=str(scratch), PYTHONIOENCODING="utf-8",
                   HOMESERVER_DATA_DIR=str(scratch / "isolated"), VP3_OS_HARDWARE_ADAPTER="disabled",
                   VP3_STUDIO_GLB=str(cloud / "assets/ddd-room-v1/studio.glb"),
                   VP3_INTEROP_CLOUD=str(cloud), PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH=chromium)
        env.pop("PYTHONOPTIMIZE", None)
        env.pop("STUDIO_EDITOR_SHOTS", None)

        def run(*args, cwd=ROOT):
            print("Running", args[2] if len(args) > 2 else args[1], flush=True)
            subprocess.run(args, cwd=cwd, env=env, check=True, timeout=600)

        run(sys.executable, "-B", "scripts/check_room_r7.py", "--cloud", str(cloud))
        run(node, "--test", "--test-concurrency=1",
            *(f"tests/ddd-studio-{part}-v1.mjs" for part in ("motion", "edits", "roomfile")), cwd=cloud)
        for part in ("viewport", "editor"):
            run(node, f"tests/ddd-studio-{part}-v1.mjs", cwd=cloud)
        for part in SUITES:
            run(sys.executable, "-B", f"tests/room_{part}_r7.py", "-v")
        if env.get("VP3_TRACKY2"):
            run(sys.executable, "-B", "tests/room_tracky2_r7.py", "-v")
        print("Paired Studio 01 storage and editor checks passed.")


if __name__ == "__main__":
    main()
