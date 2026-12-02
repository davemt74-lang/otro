"""S31 source-only board-guarded flashing; does not guess or download firmware."""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

HERE=Path(__file__).resolve()
ROOT=HERE.parents[1] if (HERE.parents[1]/'hardware'/'s31-screen-camera'/'CMakeLists.txt').is_file() else HERE.parents[2]
PROJECT=ROOT/'hardware'/'s31-screen-camera'
BOARD='esp32s31'
EXPECTED_FILES={'0x2000':'bootloader/bootloader.bin','0x8000':'partition_table/partition-table.bin','0x10000':'vp3_s31_screen_camera_bench.bin'}
VALID_OFFSETS=set(EXPECTED_FILES)

def command(argv):
    r=subprocess.run(argv,cwd=PROJECT,check=False)
    if r.returncode:raise SystemExit(r.returncode)

def validate_built():
    build=PROJECT/'build'
    desc=build/'project_description.json'
    flasher=build/'flasher_args.json'
    if not desc.is_file() or not flasher.is_file():raise ValueError('Compiled firmware missing: run build first')
    if json.loads(desc.read_text()).get('target')!=BOARD:raise ValueError('Not an esp32s31 firmware build')
    args=json.loads(flasher.read_text())
    paths=args.get('flash_files') or {}
    if paths!=EXPECTED_FILES:raise ValueError('Unexpected flash offsets or images; refusing')
    if args.get('extra_esptool_args',{}).get('chip')!='esp32s31':raise ValueError('Wrong chip in flash arguments')
    if args.get('flash_settings')!={'flash_mode':'dio','flash_size':'16MB','flash_freq':'80m'}:raise ValueError('Unexpected flash settings')
    hashes={}
    for off,name in paths.items():
        path=(build/name).resolve()
        if not path.is_relative_to(build.resolve()) or not path.is_file():raise ValueError('Missing/unsafe firmware image')
        contents=path.read_bytes()
        limit={'0x2000':0x6000,'0x8000':0x1000,'0x10000':0x300000}[off]
        if not contents or len(contents)>limit:raise ValueError('Invalid firmware image length')
        if off!='0x8000' and contents[0]!=0xE9:raise ValueError('Not an ESP image')
        if off=='0x8000' and contents[:2]!=bytes.fromhex('AA50'):raise ValueError('Not an ESP partition table')
        hashes[off]=hashlib.sha256(contents).hexdigest()
    return hashes

def main(argv=None):
    p=argparse.ArgumentParser(description='S31 V1.1 SDK build/flash; explicit board confirmation')
    p.add_argument('action',choices=['build','flash','monitor','verify'])
    p.add_argument('--port')
    p.add_argument('--confirm-board',default='')
    a=p.parse_args(argv)
    if a.action=='build':
        command(['idf.py','set-target',BOARD]);command(['idf.py','build']);return 0
    if a.action=='verify':
        print(json.dumps(validate_built(),indent=2));return 0
    if not a.port:p.error('Port is required')
    if a.action=='flash':
        if a.confirm_board!='S31-KORVO-1-V1.1':p.error('Board confirmation must be S31-KORVO-1-V1.1')
        try:print('Validated image hashes',validate_built())
        except ValueError as exc:p.error(str(exc))
        command(['idf.py','-p',a.port,'flash'])
    else:command(['idf.py','-p',a.port,'monitor'])
    return 0
if __name__=='__main__':raise SystemExit(main())
