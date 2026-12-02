"""Reproducible source build and staged, board-guarded S31 flashing."""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
sys.path.insert(0,str(Path(__file__).resolve().parent))
from flash_prebuilt import FIRMWARE,CONFIRM,LIMITS,SETTINGS,regular_bytes,strict_json,verify_images,flash_snapshot,build_command

HERE=Path(__file__).resolve()
ROOT=HERE.parents[1] if (HERE.parents[1]/'hardware'/'s31-screen-camera'/'CMakeLists.txt').is_file() else HERE.parents[2]
PROJECT=ROOT/'hardware'/'s31-screen-camera'
BOARD='esp32s31'
EXPECTED_FILES={'0x2000':'bootloader/bootloader.bin','0x8000':'partition_table/partition-table.bin','0x10000':'vp3_s31_screen_camera_bench.bin'}
VALID_OFFSETS=set(EXPECTED_FILES)

def command(argv):
    result=subprocess.run(argv,cwd=PROJECT,check=False)
    if result.returncode:raise SystemExit(result.returncode)

def built_snapshot(build:Path|None=None):
    build=(build if build is not None else PROJECT/'build').resolve()
    desc=strict_json(regular_bytes(build,'project_description.json',1024*1024))
    args=strict_json(regular_bytes(build,'flasher_args.json',16384))
    if desc.get('target')!=BOARD:raise ValueError('Not an esp32s31 firmware build')
    if desc.get('project_version')!=FIRMWARE:raise ValueError('Compiled application version does not match the current SDK')
    if args.get('flash_files')!=EXPECTED_FILES:raise ValueError('Unexpected flash offsets or images')
    if not isinstance(args.get('extra_esptool_args'),dict) or args['extra_esptool_args'].get('chip')!=BOARD:raise ValueError('Wrong chip in flash arguments')
    if args.get('flash_settings')!=SETTINGS:raise ValueError('Unexpected flash settings')
    # Do not execute any package/build-supplied flashing arguments. These
    # fields are checked as evidence; the vendor argv is reconstructed safely.
    images={off:regular_bytes(build,name,LIMITS[off]) for off,name in EXPECTED_FILES.items()}
    verify_images(images)
    hashes={off:hashlib.sha256(data).hexdigest() for off,data in images.items()}
    digest=hashlib.sha256(json.dumps({'chip':BOARD,'version':FIRMWARE,'hashes':hashes},sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return images,hashes,digest

def validate_built():return built_snapshot()[1]

def main(argv=None):
    parser=argparse.ArgumentParser(description='S31 V1.1 source build/flash; explicit board and snapshot review')
    parser.add_argument('action',choices=['build','flash','monitor','verify']);parser.add_argument('--port')
    parser.add_argument('--confirm-board',default='');parser.add_argument('--expected-manifest-sha256',default='')
    args=parser.parse_args(argv)
    if args.action=='build':command(['idf.py','set-target',BOARD]);command(['idf.py','build']);return 0
    try:
        if args.action=='verify':
            _,hashes,digest=built_snapshot();print(json.dumps({'image_hashes':hashes,'snapshot_sha256':digest},indent=2));return 0
        if not args.port:parser.error('Port is required')
        build_command(args.port,Path('.')) # Validate the local serial selector before any I/O.
        if args.action=='flash':
            if args.confirm_board!=CONFIRM:parser.error('Board confirmation must be '+CONFIRM)
            images,_,digest=built_snapshot()
            flash_snapshot(images,args.port,args.expected_manifest_sha256,digest)
        else:command(['idf.py','-p',args.port,'monitor'])
        return 0
    except (ValueError,OSError,RuntimeError,subprocess.TimeoutExpired) as exc:parser.error(str(exc))
if __name__=='__main__':raise SystemExit(main())
