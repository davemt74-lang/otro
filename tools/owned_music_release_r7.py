"""Stage a private QA build with independently checked *public* authorities only.

Run in a reviewed source checkout. The destination is a fresh copy of that
source, before freezing. No request or album can install a new authority.
"""

import argparse
from hashlib import sha256
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.vp3_reader_r7 import Trust, require


def stage(target, authorities):
    target = Path(target).resolve(strict=True)
    source = Path(__file__).resolve().parents[1]
    require(target != source and not (target / ".git").exists(), "fresh_stage_required")
    api = target / "app" / "owned_music_api_r7.py"
    require(api.resolve(strict=True) == api and
            api.read_bytes() == (source / "app" / api.name).read_bytes(), "different_source")
    roots = set()
    grants = set()
    entries = []
    require(1 <= len(authorities) <= 16, "invalid_count")
    for directory, reviewed_fingerprint in authorities:
        base = Path(directory).resolve(strict=True)
        require(not base.is_relative_to(target), "public_inputs_outside_stage")
        with (base / "root").open("rb") as f:
            root = f.read(33)
        require(len(root) == 32 and sha256(root).hexdigest() == reviewed_fingerprint,
                "root_fingerprint_mismatch")
        require(root not in roots, "duplicate_root")
        roots.add(root)
        with (base / "snapshot.vp3t").open("rb") as f:
            snapshot = f.read((1 << 20)+1)
        authority = Trust(root, snapshot)
        roles = {role for _, role, _, state in authority.keys.values() if state != "compromised"}
        require({"publisher", "distribution", "purchase"} <= roles, "incomplete_authority")
        require(not grants.intersection(authority.keys), "overlapping_authorities")
        grants.update(authority.keys)
        entries.append((root, snapshot))
    require(not {sha256(root).digest()[:16] for root in roots}.intersection(grants),
            "root_must_be_independent")
    output = api.with_name("owned_music_pins_r7.py")
    # Publish one inert Python literal in a brand new file. Build and inspect
    # the signed installer from this stage. Never distribute the QA stage.
    with output.open("x", encoding="ascii") as f:
        f.write("# QA only. Reviewed public roots and signed trust snapshots.\n")
        f.write("QA_AUTHORITIES = " + repr(tuple(entries)) + "\n")
    return len(entries)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", type=Path)
    parser.add_argument("--authority", nargs=2, metavar=("PUBLIC_DIR", "REVIEWED_ROOT_SHA256"),
                        action="append", required=True)
    args = parser.parse_args()
    print("Staged QA authorities", stage(args.stage, args.authority))
