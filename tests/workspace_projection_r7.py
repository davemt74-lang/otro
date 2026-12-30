"""Compare the real PHP workspace field lists and Python receiver before either is deployed.

Set VP3_CLOUD_SOURCE to an isolated Cloud tree with PHP available on PATH.
No database, session, network or pairing is required.
"""
import json
import os
from pathlib import Path
import runpy
import subprocess

root = Path(__file__).resolve().parents[1]
cloud = Path(os.environ['VP3_CLOUD_SOURCE']).resolve(strict=True)
receiver = runpy.run_path(str(root / 'app/services/workspace_sync_fields_r7.py'))
fields = ('CLOUD_FIELDS', 'HOME_FIELDS', 'NESTED_FIELDS', 'KNOWLEDGE_KINDS')
export = r"""
require 'includes/workspace-sync-fields-r7.php';
echo json_encode([VP3_SYNC_CLOUD_FIELDS, VP3_SYNC_HOME_FIELDS,
                  VP3_SYNC_NESTED_FIELDS, VP3_SYNC_KNOWLEDGE_KINDS],JSON_THROW_ON_ERROR);
"""
tables = json.loads(subprocess.check_output([os.getenv('PHP_BINARY', 'php'), '-r', export], cwd=cloud))


def compare(cloud_fields, native_fields, path):
    if isinstance(native_fields, dict):
        assert list(cloud_fields) == list(native_fields), f'{path} source set or order mismatch'
        for source, value in native_fields.items():
            compare(cloud_fields[source], value, path+'/'+source)
    else:
        actual = cloud_fields.split() if isinstance(cloud_fields, str) else cloud_fields
        assert actual == list(native_fields), f'{path} field mismatch'
        assert len(actual) == len(set(actual)), f'{path} duplicate field'


for name, table in zip(fields, tables, strict=True):
    compare(table, receiver[name], name)
    print('PASS', name, len(table), 'entries')
