"""S31 bench image integrity. Checksums do not authenticate a firmware publisher."""
from __future__ import annotations
import hashlib
import struct

CHIP_ID=32  # Espressif esptool ESP32S31ROM.IMAGE_CHIP_ID
FLASH_BYTES=16*1024*1024
PROJECT='vp3_s31_screen_camera_bench'
FIRMWARE='0.3.0'

def validate_image(data:bytes,*,app:bool,version:str=FIRMWARE)->None:
    limit=0x300000 if app else 0x6000
    if not 48<=len(data)<=limit or data[0]!=0xE9 or not 1<=data[1]<=16:
        raise ValueError('Invalid ESP image header or length')
    if struct.unpack_from('<H',data,12)[0]!=CHIP_ID:
        raise ValueError('ESP image targets a different chip; ESP32-S31 required')
    if data[2]!=2 or data[3]!=0x4F:
        raise ValueError('ESP image must use DIO, 16MB, 80MHz')
    if data[23]!=1:raise ValueError('ESP image requires its appended SHA256')
    cursor=24;checksum=0xEF;first=None
    for _ in range(data[1]):
        if cursor+8>len(data):raise ValueError('Truncated ESP image segment')
        address,size=struct.unpack_from('<II',data,cursor);cursor+=8
        if not size or size>FLASH_BYTES or cursor+size>len(data) or address+size>2**32:
            raise ValueError('Invalid ESP image segment bounds')
        segment=data[cursor:cursor+size]
        if first is None:first=segment
        for byte in segment:checksum^=byte
        cursor+=size
    checksum_at=((cursor+16)//16)*16-1;end=checksum_at+1
    if len(data)!=end+32 or any(data[cursor:checksum_at]):
        raise ValueError('Invalid ESP image padding or trailing data')
    if data[checksum_at]!=checksum:raise ValueError('ESP image XOR checksum failed')
    if hashlib.sha256(data[:end]).digest()!=data[end:]:raise ValueError('ESP image appended SHA256 failed')
    if app:
        if first is None or len(first)<80 or struct.unpack_from('<I',first)[0]!=0xABCD5432:
            raise ValueError('Missing ESP-IDF application descriptor')
        def string(at):
            value=first[at:at+32]
            if b'\0' not in value:raise ValueError('Unterminated app identity')
            name,padding=value.split(b'\0',1)
            if any(padding):raise ValueError('Invalid app identity padding')
            try:return name.decode('ascii')
            except UnicodeDecodeError as exc:raise ValueError('Non-ASCII app identity') from exc
        if string(16)!=version or string(48)!=PROJECT:
            raise ValueError('Firmware application project/version does not match the manifest')

def validate_partitions(data:bytes,app_size:int)->None:
    if not data or len(data)>0x1000 or len(data)%32:raise ValueError('Invalid partition table size')
    expected={(1,2):(0x9000,0x6000,b'nvs'),(1,1):(0xF000,0x1000,b'phy_init'),(0,0):(0x10000,0x300000,b'factory')}
    seen=set();digest=False
    for at in range(0,len(data),32):
        entry=data[at:at+32];magic=struct.unpack_from('<H',entry)[0]
        if magic==0xEBEB:
            if digest or entry[2:16]!=b'\xff'*14 or hashlib.md5(data[:at],usedforsecurity=False).digest()!=entry[16:]:
                raise ValueError('Partition table MD5 failed')
            digest=True
            if any(b!=0xFF for b in data[at+32:]):raise ValueError('Invalid partition table padding')
            break
        if magic!=0x50AA:raise ValueError('Invalid partition table entry or missing digest')
        _,kind,subtype,offset,size,name,flags=struct.unpack('<HBBII16sI',entry)
        key=(kind,subtype)
        if key in seen or key not in expected or (offset,size,name.rstrip(b'\0'))!=expected[key] or flags:
            raise ValueError('Unsafe, overlapping or unexpected partition table layout')
        if offset+size>FLASH_BYTES or (kind==0 and app_size>size):raise ValueError('Application exceeds partition')
        seen.add(key)
    if not digest or seen!=set(expected):raise ValueError('Partition table requires NVS/PHY/factory and valid digest')
