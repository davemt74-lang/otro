"""Bind the existing certified Windows distribution to its embedded runtime identity."""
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


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def certify(source: Path, distribution: Path, commit: str) -> dict:
    source, distribution = source.resolve(), distribution.resolve()
    if re.fullmatch(r'[a-f0-9]{40}', commit) is None:
        raise ValueError('Exact release commit required')
    def git(*args: str) -> str:
        return subprocess.check_output(['git', '-C', str(source), *args], text=True).strip()
    if git('rev-parse', 'HEAD') != commit:
        raise ValueError('Wrong release checkout')
    tree = git('rev-parse', 'HEAD^{tree}')
    release_file = distribution / 'RELEASE.json'
    if release_file.is_symlink() or not release_file.is_file() or release_file.stat().st_size > 32768:
        raise ValueError('Bounded regular native RELEASE.json required')
    release = json.loads(release_file.read_text(encoding='utf-8-sig'))
    identity_file = distribution / 'VP3_RELEASE_IDENTITY.json'
    policy_file = distribution / 'VP3_LINKED_RELEASE.json'
    for path in (identity_file, policy_file):
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 8192:
            raise ValueError('Bounded regular embedded identity and policy required')
    identity = json.loads(identity_file.read_bytes())
    policy = json.loads(policy_file.read_bytes())
    if (not isinstance(identity, dict)
            or set(identity) != {'contract', 'product', 'commit', 'tree_sha', 'policy_sha256'}
            or not isinstance(identity.get('commit'), str) or re.fullmatch(r'[a-f0-9]{40}', identity['commit']) is None
            or identity.get('contract') != 'vp3.release.identity.v1'
            or identity.get('product') != 'homeserver' or identity.get('tree_sha') != tree
            or identity.get('policy_sha256') != policy_digest(policy)
            or policy.get('product') != 'homeserver'
            or contract(policy,'homeserver') != contract(json.loads(git('show', commit+':VP3_LINKED_RELEASE.json')),'homeserver')
            or release.get('source_commit') != commit
            or type(release.get('current_schema_version')) is not int
            or not 1 <= release['current_schema_version'] <= 1_000_000):
        raise ValueError('Compiled and release source/policy differ')
    compiled = identity.get('commit')
    if compiled != commit and not (release.get('certification_reused_without_source_changes') is True
            and release.get('certified_build_commit') == compiled):
        raise ValueError('Reused compiled source lacks the existing exact-tree certification')
    binary = distribution / 'HomeServer.exe'
    if binary.is_symlink() or not binary.is_file():
        raise ValueError('Regular native portable executable required')
    binary_hash = digest(binary)
    if binary_hash != release.get('files', {}).get('HomeServer.exe'):
        raise ValueError('Running binary digest differs from the native distribution')
    evidence = {'contract': 'vp3.linked-release-evidence.v1', 'product': 'homeserver',
                'release_commit': commit, 'tree_sha': tree, 'compiled_identity': identity,
                'protocols': policy, 'running_binary_sha256': binary_hash,
                'signature_verified': False}
    release['linked_release'] = evidence
    release['source_tree'] = tree
    release_file.write_text(json.dumps(release, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    return evidence


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=Path.cwd())
    parser.add_argument('--distribution', type=Path, required=True)
    parser.add_argument('--commit', required=True)
    args = parser.parse_args()
    print(json.dumps(certify(args.source, args.distribution, args.commit)))
