"""Embed exact clean source identity before the established PyInstaller build."""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.services.linked_release import contract, policy_digest


def prepare(root: Path, commit: str) -> dict:
    root = root.resolve()
    if re.fullmatch(r"[a-f0-9]{40}", commit) is None:
        raise ValueError("Exact commit required")
    def git(*arguments: str) -> bytes:
        return subprocess.check_output(["git", "-C", str(root), *arguments])
    if git("rev-parse", "HEAD").decode().strip() != commit or git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("A clean exact committed source checkout is required")
    raw = (root / "VP3_LINKED_RELEASE.json").read_bytes()
    policy = contract(json.loads(raw), 'homeserver')
    if policy != contract(json.loads(git('show',commit+':VP3_LINKED_RELEASE.json')), 'homeserver'):
        raise ValueError('The contract differs from committed source')
    if policy.get("contract") != "vp3.linked-release.v1" or policy.get("product") != "homeserver":
        raise ValueError("Native HomeServer policy required")
    identity = {"contract": "vp3.release.identity.v1", "product": "homeserver", "commit": commit,
                "tree_sha": git("rev-parse", "HEAD^{tree}").decode().strip(),
                "policy_sha256": policy_digest(policy)}
    output = root / "VP3_RELEASE_IDENTITY.json"
    if output.is_symlink():
        raise ValueError("Identity output may not be a link")
    output.write_text(json.dumps(identity, sort_keys=True, separators=(",", ":"))+"\n", encoding="utf-8")
    return identity


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path.cwd())
    parser.add_argument("--commit", required=True)
    args = parser.parse_args()
    print(json.dumps(prepare(args.source, args.commit)))
