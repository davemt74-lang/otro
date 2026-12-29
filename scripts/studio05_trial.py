"""Create a local Phone rehearsal with a real synthetic transfer and recorded fit."""
import argparse
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/"tests")]
from studio05_lab import run, encode, digest, require


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cloud", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    options = parser.parse_args()
    os.umask(0o077)
    cloud = options.cloud.resolve(strict=True)
    target = options.output.resolve()
    if target.is_relative_to(ROOT) or target.is_relative_to(cloud):
        parser.error("Keep the rehearsal outside both checkouts")
    target.mkdir(mode=0o700)
    evidence = []
    for route in ("direct", "relay"):
        with tempfile.TemporaryDirectory(prefix="studio05-") as root:
            html, result = run(cloud, Path(root), route)
            evidence.append(result)
            print(route, result["maskedFrames"], result["receipt"], result["candidateSha256"], flush=True)
            if route == "direct":
                reference = html
            require(html == reference)
    with (target/"rehearsal.html").open("xb") as dest:
        dest.write(reference)
    with (target/"evidence.json").open("xb") as dest:
        dest.write(encode(dict(runs=evidence, reviewSha256=digest(reference))))


if __name__ == "__main__":
    main()
