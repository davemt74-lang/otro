"""Read-only R7 dependency inventory. No installer, model loader or network I/O.

Run without arguments for the manifest report. To verify already-staged files
use e.g. --option pose --root ../software/assets/mediapipe. A staged check
fails on every missing or unpinned requirement. It can never enable a worker.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import stat
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.services.component_packages import safe_path

CATALOG = ROOT / "contracts" / "vision"
# Anchor the reviewed source files here, never to a manifest in the inspected
# directory. This protects against accidentally dropping whole requirements.
PINS = {
    "desktop-r7.json": "c91bace894967c6afb470a39fd32c536503dd2f248cde6750dd8a2d339bd7f11",
    "windows-cpu.lock.json": "c9fae73ac51b49b853831d2f39afd610b055bdaeabecd533bf97e3ae4f8b5ed7",
}


def _load(name: str) -> dict:
    # Git may check out text with CRLF, but pinned payloads are binary exact.
    source = (CATALOG / name).read_text(encoding="utf-8")
    if hashlib.sha256(source.encode()).hexdigest() != PINS[name]:
        raise ValueError(f"Unreviewed dependency manifest {name}")
    return json.loads(source)


def catalog() -> dict:
    data = _load("desktop-r7.json")
    for row in _load("windows-cpu.lock.json").values():
        data["groups"].setdefault(row["group"], []).append(row)
    return data


def _check(root: Path, entry: dict) -> str | None:
    try:
        # Never inspect a symlink, junction or other reparse point, even
        # when pointing at a file inside the same staging area.
        path = root / safe_path(entry["path"])
        for item in [*reversed(path.parents), path]:
            info = item.lstat()
            if (stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return "redirected"
        if not stat.S_ISREG(info.st_mode) or info.st_size != entry["bytes"]:
            return "wrong type or size"
        with path.open("rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != entry["sha256"]:
                return "SHA-256 mismatch"
    except OSError:
        return "missing or unreadable"
    return None


def assess(data: dict, option: str, root: Path | None = None) -> dict:
    selection = data["options"][option]
    files = [f for key in selection["groups"] for f in data["groups"][key]]
    blockers = {}
    verified = 0
    for entry in files:
        reason = None
        if not all(entry[k] for k in ("version", "origin", "license", "bytes", "sha256")):
            reason = "incomplete release identity or notice"
        elif root is not None:
            reason = _check(root.absolute(), entry)
            if reason is None:
                verified += 1
        if reason:
            blockers[entry["path"]] = reason
    remaining = ["offline CPU sample"]
    if "python" in selection["groups"]:
        remaining.extend(["bounded worker", "bundled notices review", "extracted and peak sizes"])
    return {
        "option": option,
        "required_files": len(files),
        "known_bytes_lower_bound": sum(f["bytes"] or 0 for f in files),
        "verified_files": verified,
        "file_blockers": blockers,
        "staged_files_verified": bool(files) and verified == len(files),
        "pending_qualification": remaining,
        "offline_cpu_check": selection["offline_cpu_check"],
        "installation_enabled": False,
    }


def main() -> int:
    data = catalog()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--option", choices=sorted(data["options"]))
    parser.add_argument("--root", type=Path)
    args = parser.parse_args()
    if args.root is not None and not args.option:
        parser.error("--root requires exactly one --option")
    options = [args.option] if args.option else data["options"]
    reports = [assess(data, name, args.root) for name in options]
    print(json.dumps(reports, indent=2))
    return int(args.root is not None and not reports[0]["staged_files_verified"])


if __name__ == "__main__":
    sys.exit(main())
