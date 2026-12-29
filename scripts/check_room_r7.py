"""Run the paired R5 Phase 2 development gate in disposable local directories."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
SUITES = ("layout", "store", "interruption", "recovery", "stage", "ingress", "capacity", "isolation")
PIN = "26b343a0e908e335884b8e28eec8f0bc798daf6942aabd84f8c9e295c1f722e7"


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--cloud", type=Path, required=True, help="VP3 Phase 2 checkout")
    cloud = args.parse_args().cloud.resolve(strict=True)
    asset = cloud / "assets/ddd-room-v1/studio.glb"
    if not asset.is_file() or hashlib.sha256(asset.read_bytes()).hexdigest() != PIN:
        args.error("Missing or changed Studio 01 reference")
    node = shutil.which("node")
    if not node:
        args.error("Use Node 22 or later for the paired tests")
    with tempfile.TemporaryDirectory(prefix="studio-r7-") as directory:
        root = Path(directory).resolve()
        env = dict(os.environ, HOME=str(root), USERPROFILE=str(root), LOCALAPPDATA=str(root),
                   TMPDIR=str(root), TEMP=str(root), TMP=str(root), PYTHONIOENCODING="utf-8",
                   HOMESERVER_DATA_DIR=str(root / "isolated"), VP3_OS_HARDWARE_ADAPTER="disabled",
                   VP3_STUDIO_GLB=str(asset), VP3_INTEROP_CLOUD=str(cloud))
        env.pop("PYTHONOPTIMIZE", None)
        subprocess.run([node, "--test", "tests/ddd-studio-package-v1.mjs",
                        "tests/ddd-studio-conflict-v1.mjs"], env=env, cwd=cloud, check=True, timeout=120)
        for name in SUITES:
            test = ROOT / "tests" / f"room_{name}_r7.py"
            print(f"Running {test.name}", flush=True)
            subprocess.run([sys.executable, "-B", str(test), "-v"], cwd=ROOT, env=env,
                           check=True, timeout=360)
        print(f"Passed {len(SUITES)} room suites and the paired Cloud preparation and review tests.")


if __name__ == "__main__":
    main()
