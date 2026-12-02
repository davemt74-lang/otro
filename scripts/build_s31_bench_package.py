"""Build a source-bound S31 bench ZIP from actual IDF output; never flash hardware."""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
import zipfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'tools/s31-screen-camera'))
from build_and_flash import built_snapshot, EXPECTED_FILES
from flash_prebuilt import BOARD, CHIP, FIRMWARE, FLASH_MAP, SETTINGS, package_snapshot, regular_bytes, strict_json

SOURCE_PATHS=('.gitignore','hardware/s31-screen-camera','tools/s31-screen-camera','tests/s31-screen-camera',
              'scripts/build_s31_bench_package.py','.github/workflows/s31-screen-camera-bench.yml',
              'docs/SDK-BOUNDARY-AUDIT-2026-12-01.md')
GIT_ID=re.compile(r'[0-9a-f]{40}')
INDEX='package-index.json'

def git_bytes(*args:str)->bytes:
    # IDF containers and checkout can have different users. Trust only this
    # explicitly selected checkout, without changing global Git configuration.
    return subprocess.check_output(['git','-c',f'safe.directory={ROOT}',*args],cwd=ROOT)

def git(*args:str)->str:
    return git_bytes(*args).decode('utf-8').strip()

def source_identity()->tuple[str,str]:
    if git('status','--porcelain','--untracked-files=all','--',*SOURCE_PATHS):
        raise ValueError('Commit the S31 source before recording release provenance')
    commit,tree=git('rev-parse','HEAD'),git('rev-parse','HEAD^{tree}')
    if not GIT_ID.fullmatch(commit) or not GIT_ID.fullmatch(tree):raise ValueError('Invalid source Git identity')
    return commit,tree

def portable(name:str)->None:
    if (not name or '\\' in name or ':' in name or any(ord(c)<32 for c in name)
        or PurePosixPath(name).is_absolute() or any(p in {'','.','..'} for p in name.split('/'))):
        raise ValueError('Unsafe archive path')

def inventory(root:Path)->dict:
    out={};folded=set()
    for path in sorted(root.rglob('*')):
        if path.is_symlink():raise ValueError('Symlinks are not distributable')
        if not path.is_file():continue
        name=path.relative_to(root).as_posix();portable(name)
        if name.casefold() in folded:raise ValueError('Case-colliding package paths')
        folded.add(name.casefold())
        if name==INDEX:continue
        raw=path.read_bytes();out[name]={'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}
    return out

def write_json(path:Path,value:dict)->None:
    path.write_text(json.dumps(value,sort_keys=True,indent=2)+'\n',encoding='utf-8')

def collect_notices(build:Path,destination:Path)->None:
    description=strict_json(regular_bytes(build,'project_description.json',1024*1024))
    idf=Path(description.get('idf_path','')).resolve()
    if not (idf/'LICENSE').is_file():raise ValueError('Missing ESP-IDF license evidence')
    roots={'esp-idf':idf}
    paths=description.get('build_component_paths')
    if not isinstance(paths,list) or not paths:raise ValueError('Missing compiled component paths')
    for value in paths:
        path=Path(value).resolve()
        if path.is_relative_to(idf/'components'):
            roots['esp-idf/components/'+path.relative_to(idf/'components').as_posix()]=path
        elif path.parent.name=='managed_components':roots['managed/'+path.name]=path
    for name,root in roots.items():
        files=[root/'LICENSE'] if name=='esp-idf' else [p for p in root.rglob('*')
            if p.is_file() and not p.is_symlink() and p.name.lower().startswith(('license','notice','copying'))
            and '.git' not in p.parts]
        if name.startswith('managed/') and not files:raise ValueError('Missing managed component notices: '+name)
        for path in files:
            target=destination/'notices'/name/path.relative_to(root)
            target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(path.read_bytes())

def verify(root:Path)->dict:
    index=strict_json(regular_bytes(root,INDEX,2*1024*1024))
    if index.get('schema')!='vp3.s31.package.v1' or index.get('files')!=inventory(root):
        raise ValueError('Package file inventory differs from the reviewed index')
    manifest,_,digest=package_snapshot(root)
    if (index.get('manifest_sha256')!=digest or not GIT_ID.fullmatch(str(index.get('source_commit','')))
        or not GIT_ID.fullmatch(str(index.get('source_tree','')))
        or any(manifest.get(k)!=index.get(k) for k in ('source_commit','source_tree','build_run_id'))):
        raise ValueError('Package source or manifest binding mismatch')
    if index.get('physical_acceptance')!='unverified':raise ValueError('Physical acceptance is not established')
    return index

GUIDE='''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>VP3 Screen + Camera bench</title><style>body{font:17px/1.55 system-ui;max-width:760px;margin:48px auto;padding:0 24px;color:#14283d}code{background:#eef3f7;padding:2px 5px}li{margin:12px 0}</style>
<h1>VP3 Screen + Camera bench</h1><p>For the printed ESP32-S31-Korvo-1 V1.1 board only. This is a local bench with unverified physical acceptance.</p>
<ol><li>Verify the ZIP SHA256 against the reviewed GitHub Actions artifact. Extract the complete archive.</li>
<li>Use Python 3.12 or the ESP-IDF 6.1.1 Python environment. Run <code>python -m pip install -r tools/requirements.txt</code> (pyserial 3.5 and S31-capable esptool 5.6.0). The Audio Starter flasher runtime is a different target.</li>
<li>Open a terminal in the extracted directory. Run <code>python tools/flash_prebuilt.py verify --package-dir .</code>. Review the printed manifest SHA256.</li>
<li>Check the physical PCB and explicit COM port. Follow <a href="source/hardware/s31-screen-camera/README.md">the flashing guide</a>, supplying the exact reviewed manifest SHA256. Flashing changes board firmware; verification alone does not.</li>
<li>Run <code>python tools/s31_gui.py</code>, select the matching port, and explicitly choose each test. Record actual sound, display, touch and camera observations separately.</li></ol>
<p>Camera previews and short audio clips stay in board RAM. There is no production pairing, HomeServer voice transport or authenticated kit telemetry. File hashes do not establish a signing trust root.</p></html>
'''

def assemble(build:Path,destination:Path,run_id:str)->dict:
    if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,100}',run_id):raise ValueError('Invalid build run ID')
    commit,tree=source_identity()
    images,_,_=built_snapshot(build)
    lock=regular_bytes(build.parent,'dependencies.lock',1024*1024)
    if lock!=(ROOT/'hardware/s31-screen-camera/dependencies.lock').read_bytes():
        raise ValueError('Build dependency lock differs from the committed reviewed lock')
    destination.mkdir(parents=True,exist_ok=False)
    for source_name in git('ls-tree','-r','--name-only','HEAD','--',*SOURCE_PATHS).splitlines():
        portable(source_name)
        target=destination/'source'/source_name;target.parent.mkdir(parents=True,exist_ok=True)
        # Copy committed bytes only, never untracked caches/builds or credentials.
        target.write_bytes(git_bytes('show',f'HEAD:{source_name}'))
    tools=destination/'tools';tools.mkdir()
    for name in ('s31_bench.py','s31_gui.py','flash_prebuilt.py','s31_image_validation.py','requirements.txt'):
        (tools/name).write_bytes((destination/'source/tools/s31-screen-camera'/name).read_bytes())
    declarations={}
    for offset,name in FLASH_MAP.items():
        raw=images[offset];target=destination/name;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(raw)
        declarations[offset]={'path':name,'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}
    evidence=destination/'build-evidence';evidence.mkdir()
    for name in ('project_description.json','flasher_args.json'):
        (evidence/name).write_bytes(regular_bytes(build,name,1024*1024))
    (evidence/'dependencies.lock').write_bytes(lock)
    (evidence/'sdkconfig').write_bytes(regular_bytes(build.parent,'sdkconfig',1024*1024))
    collect_notices(build,destination)
    (destination/'START-HERE.html').write_text(GUIDE,encoding='utf-8')
    manifest={'schema':'vp3.s31.prebuilt.v1','board_id':BOARD,'chip':CHIP,'firmware_version':FIRMWARE,
              'physical_acceptance':'unverified','flash_settings':SETTINGS,'flash_images':declarations,
              'source_commit':commit,'source_tree':tree,'build_run_id':run_id}
    write_json(destination/'firmware-manifest.json',manifest)
    index={'schema':'vp3.s31.package.v1','source_commit':commit,'source_tree':tree,'build_run_id':run_id,
           'physical_acceptance':'unverified','manifest_sha256':hashlib.sha256((destination/'firmware-manifest.json').read_bytes()).hexdigest(),
           'files':inventory(destination)}
    write_json(destination/INDEX,index);verify(destination)
    return index

def archive(root:Path,output:Path)->None:
    verify(root)
    if output.resolve().is_relative_to(root.resolve()):raise ValueError('Archive must be outside the package')
    with zipfile.ZipFile(output,'x',zipfile.ZIP_DEFLATED,compresslevel=9) as z:
        for path in sorted(p for p in root.rglob('*') if p.is_file()):
            name=path.relative_to(root).as_posix();portable(name)
            info=zipfile.ZipInfo(name,(1980,1,1,0,0,0));info.create_system=3;info.external_attr=0o100644<<16
            z.writestr(info,path.read_bytes(),compress_type=zipfile.ZIP_DEFLATED,compresslevel=9)
    with zipfile.ZipFile(output) as z,tempfile.TemporaryDirectory(prefix='vp3-s31-roundtrip-') as directory:
        if z.testzip() is not None:raise ValueError('Archive CRC check failed')
        for name in z.namelist():portable(name)
        z.extractall(directory);verify(Path(directory))

def main()->int:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build-dir',type=Path);parser.add_argument('--output',type=Path)
    parser.add_argument('--build-run-id');parser.add_argument('--check',type=Path)
    args=parser.parse_args()
    if args.check:print(json.dumps(verify(args.check),sort_keys=True));return 0
    if not args.build_dir or not args.output or not args.build_run_id:parser.error('Build directory, output and build run ID are required')
    with tempfile.TemporaryDirectory(prefix='vp3-s31-package-') as directory:
        root=Path(directory)/'package';index=assemble(args.build_dir.resolve(),root,args.build_run_id)
        archive(root,args.output.resolve())
    raw=args.output.read_bytes()
    print(json.dumps({'zip':args.output.name,'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest(),
                      'source_commit':index['source_commit'],'source_tree':index['source_tree'],'files':len(index['files'])+1},sort_keys=True))
    return 0

if __name__=='__main__':raise SystemExit(main())
