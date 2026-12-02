"""Integrity-checked S31 local bench flashing; no publisher authentication claim."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

sys.dont_write_bytecode=True
sys.path.insert(0,str(Path(__file__).resolve().parent))
from s31_image_validation import FIRMWARE,validate_image,validate_partitions

BOARD='espressif.s31-korvo-1.1_1'
CHIP='esp32s31'
CONFIRM='S31-KORVO-1-V1.1'
FLASH_MAP={'0x2000':'firmware/bootloader/bootloader.bin','0x8000':'firmware/partition_table/partition-table.bin',
           '0x10000':'firmware/vp3_s31_screen_camera_bench.bin'}
LIMITS={'0x2000':0x6000,'0x8000':0x1000,'0x10000':0x300000}
SETTINGS={'flash_mode':'dio','flash_size':'16MB','flash_freq':'80m'}

def regular_bytes(root:Path,name:str,limit:int)->bytes:
    path=root/name
    for component in [path,*path.parents]:
        if component==root:break
        if component.is_symlink():raise ValueError('Unsafe symlink in firmware package')
    info=path.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0<info.st_size<=limit:raise ValueError('Invalid firmware file length')
    with path.open('rb') as source:
        opened=os.fstat(source.fileno())
        if (info.st_dev,info.st_ino)!=(opened.st_dev,opened.st_ino):raise ValueError('Firmware file changed during verification')
        data=source.read(limit+1)
    if len(data)!=info.st_size or len(data)>limit:raise ValueError('Firmware file length changed during verification')
    return data

def strict_json(data:bytes)->dict:
    def pairs(items):
        out={}
        for key,value in items:
            if key in out:raise ValueError('Duplicate JSON field')
            out[key]=value
        return out
    value=json.loads(data.decode('utf-8'),object_pairs_hook=pairs,
                     parse_constant=lambda value:(_ for _ in ()).throw(ValueError('Invalid JSON number')))
    if not isinstance(value,dict):raise ValueError('Firmware metadata must be an object')
    return value

def verify_images(images:dict[str,bytes],version:str=FIRMWARE)->None:
    if set(images)!=set(FLASH_MAP):raise ValueError('Unexpected flash offsets')
    validate_image(images['0x2000'],app=False)
    validate_image(images['0x10000'],app=True,version=version)
    validate_partitions(images['0x8000'],len(images['0x10000']))

def package_snapshot(root:Path)->tuple[dict,dict[str,bytes],str]:
    root=root.resolve();raw=regular_bytes(root,'firmware-manifest.json',16384);manifest=strict_json(raw)
    allowed={'schema','board_id','chip','firmware_version','physical_acceptance','flash_settings','flash_images',
             'source_commit','source_tree','build_run_id'}
    if set(manifest)-allowed or manifest.get('schema')!='vp3.s31.prebuilt.v1':raise ValueError('Unsupported firmware manifest')
    if manifest.get('board_id')!=BOARD or manifest.get('chip')!=CHIP:raise ValueError('Wrong board or chip')
    if manifest.get('firmware_version')!=FIRMWARE:raise ValueError('Unknown or incompatible firmware version')
    if manifest.get('physical_acceptance')!='unverified':raise ValueError('No physical acceptance is certified')
    if manifest.get('flash_settings')!=SETTINGS:raise ValueError('Unexpected flashing settings')
    declarations=manifest.get('flash_images')
    if not isinstance(declarations,dict) or set(declarations)!=set(FLASH_MAP):raise ValueError('Unexpected flash offsets')
    images={}
    for offset,name in FLASH_MAP.items():
        spec=declarations[offset]
        if not isinstance(spec,dict) or set(spec)!={'path','bytes','sha256'} or spec['path']!=name:
            raise ValueError('Unexpected image declaration')
        data=regular_bytes(root,name,LIMITS[offset])
        if type(spec['bytes']) is not int or spec['bytes']!=len(data) or spec['sha256']!=hashlib.sha256(data).hexdigest():
            raise ValueError('Image hash mismatch: '+name)
        images[offset]=data
    verify_images(images)
    return manifest,images,hashlib.sha256(raw).hexdigest()

def validate_package(root:Path)->dict:
    return package_snapshot(root)[0]

def build_command(port:str,root:Path)->list[str]:
    if not re.fullmatch(r'COM[1-9][0-9]{0,2}|/dev/(?:ttyUSB|ttyACM|cu[.]usbserial|cu[.]wchusbserial)[A-Za-z0-9_.-]{0,60}',port):
        raise ValueError('Select an explicit supported COM/serial port')
    # Isolated Python prevents a package-supplied esptool.py/PYTHONPATH from
    # becoming executable flashing code. Use the installed S31-capable runtime.
    return [sys.executable,'-I','-m','esptool','--chip',CHIP,'--port',port,'--baud','460800',
            '--before','default-reset','--after','hard-reset','--no-stub','write-flash',
            '--flash-mode','dio','--flash-freq','80m','--flash-size','16MB',
            *[item for off,name in FLASH_MAP.items() for item in (off,str((root/name).resolve()))]]

def flash_snapshot(images:dict[str,bytes],port:str,expected:str,actual:str)->None:
    if not re.fullmatch(r'[a-f0-9]{64}',expected) or expected!=actual:raise ValueError('Review and supply the exact manifest SHA256 before flashing')
    verify_images(images)
    with tempfile.TemporaryDirectory(prefix='vp3-s31-flash-') as directory:
        stage=Path(directory)
        for off,name in FLASH_MAP.items():
            dest=stage/name;dest.parent.mkdir(parents=True,exist_ok=True)
            with dest.open('xb') as output:output.write(images[off])
        command=build_command(port,stage)
        result=subprocess.run(command,check=False,cwd=stage,timeout=180)
        if result.returncode:raise RuntimeError(f'esptool exited {result.returncode}; flash outcome unverified')

def main(argv:list[str]|None=None)->int:
    parser=argparse.ArgumentParser(description='S31 V1.1 bench firmware integrity and explicit flashing')
    parser.add_argument('action',choices=('verify','print-command','flash'));parser.add_argument('--port')
    parser.add_argument('--confirm-board',default='');parser.add_argument('--expected-manifest-sha256',default='')
    parser.add_argument('--package-dir',type=Path,default=(Path(__file__).resolve().parent if (Path(__file__).resolve().parent/'firmware-manifest.json').is_file() else Path(__file__).resolve().parent.parent))
    args=parser.parse_args(argv)
    try:
        root=args.package_dir.resolve();manifest,images,digest=package_snapshot(root)
        print(f'Integrity checked S31 {manifest["firmware_version"]}; manifest SHA256 {digest}.')
        print('Publisher authentication and physical acceptance remain unverified.')
        if args.action=='verify':return 0
        if args.confirm_board!=CONFIRM:parser.error('Confirm physical S31 Korvo V1.1 PCB with --confirm-board '+CONFIRM)
        if not args.port:parser.error('Explicit COM/serial port required')
        if args.action=='print-command':print('Not executed:', ' '.join(build_command(args.port,root)));return 0
        flash_snapshot(images,args.port,args.expected_manifest_sha256,digest)
        print('Flash process finished. Real LCD, camera, touch and audio acceptance remains unverified.')
        return 0
    except (ValueError,OSError,RuntimeError,KeyError,json.JSONDecodeError,subprocess.TimeoutExpired) as exc:
        parser.exit(1,'Firmware verification/flash rejected: '+str(exc)+'\n')
if __name__=='__main__':raise SystemExit(main())
