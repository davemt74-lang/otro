from __future__ import annotations
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DATA = tempfile.TemporaryDirectory()
os.environ['HOMESERVER_DATA_DIR'] = DATA.name
from app.services import linked_release

checks = 0

def check(value, label):
    global checks
    assert value, label
    checks += 1

home = json.loads((ROOT / 'VP3_LINKED_RELEASE.json').read_text())
cloud = {**home, 'product': 'cloud', 'peer': 'homeserver'}
check(linked_release.compatibility(cloud, home)['compatible'], 'two-sided declared protocol compatibility')
check(linked_release.compatibility(None, home)['state'] == 'unverified', 'missing evidence stays unknown')
for bad in (True, 0, '1', 1.5, 1_000_001):
    value = copy.deepcopy(home); value['provides']['https_relay'] = bad
    check(linked_release.compatibility(cloud, value)['state'] == 'unverified', 'strict protocol version types')
value = copy.deepcopy(home); value['provides']['https_relay'] = 2
check(linked_release.compatibility(cloud, value)['state'] == 'incompatible', 'unsupported peer is blocked')
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory); (root / 'app/services').mkdir(parents=True)
    policy_raw = json.dumps(home).encode(); (root / 'VP3_LINKED_RELEASE.json').write_bytes(policy_raw)
    identity = {'contract': 'vp3.release.identity.v1', 'product': 'homeserver', 'commit': 'a' * 40,
                'tree_sha': 'b' * 40, 'policy_sha256': linked_release.policy_digest(home)}
    identity_path = root / 'VP3_RELEASE_IDENTITY.json'
    with patch.object(linked_release, '__file__', str(root / 'app/services/linked_release.py')):
        check(linked_release.report()['state'] == 'unverified', 'legacy/manual builds do not invent embedded source')
        identity_path.write_text(json.dumps(identity))
        with patch.object(linked_release, 'runtime_build_id', return_value='c' * 64):
            report = linked_release.report()
            check(report['state'] == 'development_build' and report['mode'] == 'source', 'source execution cannot masquerade as frozen binary')
            with patch.object(sys, 'frozen', True, create=True):
                report = linked_release.report()
                check(report['state'] == 'reported' and report['identity'] == identity and report['running_build_sha256'] == 'c' * 64, 'frozen identity retains exact compiled source, policy and running digest')
                check(not report['signature_verified'] and not report['runtime_health_verified'] and report['provenance'] == 'paired_device_report', 'authenticated report is not attestation, signature or health certification')
                check(str(root) not in json.dumps(report) and 'token' not in json.dumps(report), 'report excludes filesystem and credential details')
            for replacements in ({'commit': 'wrong'}, {'tree_sha': 'bad'}, {'policy_sha256': 'd' * 64}, {'product': 'cloud'}, {'extra': 'PRIVATE_RAW'}):
                identity_path.write_text(json.dumps({**identity, **replacements}))
                check(linked_release.report()['state'] == 'unverified', 'unbound or expanded build identity is withheld')
            identity_path.write_text('x' * 8193)
            check(linked_release.report()['state'] == 'unverified', 'identity read is bounded')
            identity_path.unlink(); identity_path.symlink_to(root / 'VP3_LINKED_RELEASE.json')
            check(linked_release.report()['state'] == 'unverified', 'identity links are refused')
from app import config
schema_path = Path(DATA.name) / 'read only # schema.db'
with patch.object(config, 'settings', SimpleNamespace(db_path=schema_path)):
    check(linked_release.schema_version() is None and not schema_path.exists(), 'missing schema read never creates a database')
    connection = sqlite3.connect(schema_path)
    connection.execute('CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY)')
    connection.executemany('INSERT INTO schema_migrations VALUES(?)', [(1,), (83,)])
    connection.commit(); connection.close()
    before = schema_path.read_bytes()
    check(linked_release.schema_version() == 83 and schema_path.read_bytes() == before, 'actual migration version is observed read-only without running migrations')
    connection = sqlite3.connect(schema_path)
    connection.execute('BEGIN EXCLUSIVE')
    check(linked_release.schema_version() is None, 'busy database stays unknown without breaking pairing')
    connection.rollback(); connection.close()
    check(schema_path.read_bytes() == before, 'schema observation and lock failure preserve all database bytes')
DATA.cleanup()
print(f'LINKED_RELEASE_NATIVE_V1=PASS {checks} checks')
