from __future__ import annotations
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]

def load(name, path):
    spec=importlib.util.spec_from_file_location(name,path);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module
prepare=load('prepare_linked',ROOT/'scripts/prepare_linked_release_v1.py').prepare
certify=load('certify_linked',ROOT/'scripts/linked_release_evidence_v1.py').certify
checks=0

def check(value, label):
    global checks
    assert value,label
    checks+=1

def reject(fn, label):
    try:fn()
    except (ValueError, OSError):check(True,label)
    else:raise AssertionError(label)

with tempfile.TemporaryDirectory() as temporary:
    root=Path(temporary)/'source';root.mkdir();dist=Path(temporary)/'dist';dist.mkdir()
    (root/'VP3_LINKED_RELEASE.json').write_bytes((ROOT/'VP3_LINKED_RELEASE.json').read_bytes())
    subprocess.run(['git','init','-q',str(root)],check=True)
    def git(*args):return subprocess.check_output(['git','-C',str(root),*args],text=True).strip()
    git('add','.');git('-c','user.name=Fixture','-c','user.email=fixture@example.test','commit','-qm','source')
    commit=git('rev-parse','HEAD');identity=prepare(root,commit)
    check(identity['commit']==commit and identity['tree_sha']==git('rev-parse','HEAD^{tree}'),'generated identity binds exact clean Git source')
    for name in ('VP3_RELEASE_IDENTITY.json','VP3_LINKED_RELEASE.json'):shutil.copyfile(root/name,dist/name)
    binary=b'MZ'+b'certified-fixture-binary';(dist/'HomeServer.exe').write_bytes(binary)
    release={'source_commit':commit,'current_schema_version':83,'files':{'HomeServer.exe':hashlib.sha256(binary).hexdigest()}}
    def reset(): (dist/'RELEASE.json').write_text(json.dumps(release))
    reset();evidence=certify(root,dist,commit)
    check(evidence['compiled_identity']==identity and evidence['running_binary_sha256']==release['files']['HomeServer.exe'],'native evidence binds embedded identity to actual certified portable bytes')
    check(evidence['signature_verified'] is False,'source and binary identity does not invent Authenticode certification')
    reject(lambda:prepare(root,'a'*40),'foreign source cannot generate native identity')
    (root/'VP3_LINKED_RELEASE.json').write_text('{}');reject(lambda:prepare(root,commit),'dirty source cannot claim clean embedded identity');(root/'VP3_LINKED_RELEASE.json').write_bytes((ROOT/'VP3_LINKED_RELEASE.json').read_bytes())
    (dist/'HomeServer.exe').write_bytes(b'changed');reset();reject(lambda:certify(root,dist,commit),'changed native binary cannot retain certified digest');(dist/'HomeServer.exe').write_bytes(binary)
    wrong={**identity,'tree_sha':'d'*40};(dist/'VP3_RELEASE_IDENTITY.json').write_text(json.dumps(wrong));reset();reject(lambda:certify(root,dist,commit),'different compiled tree cannot qualify');(dist/'VP3_RELEASE_IDENTITY.json').write_text(json.dumps(identity))
    (dist/'VP3_LINKED_RELEASE.json').write_text('{}');reset();reject(lambda:certify(root,dist,commit),'changed native contract cannot qualify');shutil.copyfile(root/'VP3_LINKED_RELEASE.json',dist/'VP3_LINKED_RELEASE.json')
    # Existing CI exact-tree reuse is preserved: compiled commit and merged commit
    # remain distinct while their certified source tree must be identical.
    git('-c','user.name=Fixture','-c','user.email=fixture@example.test','commit','--allow-empty','-qm','merge metadata');merged=git('rev-parse','HEAD');release['source_commit']=merged;reset();reject(lambda:certify(root,dist,merged),'uncertified source reuse cannot alter compiled identity')
    release.update(certification_reused_without_source_changes=True,certified_build_commit=commit);reset();reused=certify(root,dist,merged)
    check(reused['release_commit']==merged and reused['compiled_identity']['commit']==commit and reused['tree_sha']==identity['tree_sha'],'exact-tree certified reuse preserves actual compiled identity and merged source separately')
    reordered=json.loads((dist/'VP3_LINKED_RELEASE.json').read_bytes())
    (dist/'VP3_LINKED_RELEASE.json').write_bytes((json.dumps(dict(reversed(list(reordered.items()))),indent=2)+'\r\n').encode())
    reset();check(certify(root,dist,merged)['compiled_identity']==identity,'Windows line endings and JSON object order preserve canonical protocol identity')
    (dist/'VP3_RELEASE_IDENTITY.json').write_text(json.dumps({**identity,'PRIVATE_RAW':'hidden'}));reset();reject(lambda:certify(root,dist,merged),'expanded compiled identity cannot enter public release evidence');(dist/'VP3_RELEASE_IDENTITY.json').write_text(json.dumps(identity))
    release['current_schema_version']='83';reset();reject(lambda:certify(root,dist,merged),'producer refuses an untyped migration claim');release['current_schema_version']=83
    tampered={**reordered,'provides':{**reordered['provides'],'https_relay':2}}
    (root/'VP3_LINKED_RELEASE.json').write_text(json.dumps(tampered));(dist/'VP3_LINKED_RELEASE.json').write_text(json.dumps(tampered))
    from app.services.linked_release import policy_digest
    (dist/'VP3_RELEASE_IDENTITY.json').write_text(json.dumps({**identity,'policy_sha256':policy_digest(tampered)}));reset();reject(lambda:certify(root,dist,merged),'dirty disk and distribution contracts cannot override exact committed source')
print(f'LINKED_RELEASE_PRODUCER_V1=PASS {checks} checks')
