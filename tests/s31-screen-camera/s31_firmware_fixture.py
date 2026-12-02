"""Synthetic, structurally valid S31 image fixtures; never flashed."""
import hashlib
import struct

def image(*,app=False,chip=32,version='0.3.0',project='vp3_s31_screen_camera_bench'):
    header=bytearray(struct.pack('<BBBBI',0xE9,1,2,0x4F,0x2F0800C6)+b'\0'*16)
    struct.pack_into('<H',header,12,chip);header[23]=1
    payload=bytearray(b'\x12\x34\x56\x78'*64)
    if app:
        payload[:80]=b'\0'*80;struct.pack_into('<I',payload,0,0xABCD5432)
        payload[16:16+len(version)]=version.encode();payload[48:48+len(project)]=project.encode()
    data=header+struct.pack('<II',0x40070020,len(payload))+payload
    checksum=0xEF
    for byte in payload:checksum^=byte
    while len(data)%16!=15:data+=b'\0'
    data+=bytes([checksum]);return bytes(data+hashlib.sha256(data).digest())

def partitions(*,offset=0x10000,extra=False):
    items=[(1,2,0x9000,0x6000,'nvs'),(1,1,0xF000,0x1000,'phy_init'),(0,0,offset,0x300000,'factory')]
    if extra:items.append((0,0x10,0x320000,0x300000,'ota_0'))
    data=b''.join(struct.pack('<HBBII16sI',0x50AA,k,s,o,n,label.encode(),0) for k,s,o,n,label in items)
    data+=b'\xeb\xeb'+b'\xff'*14+hashlib.md5(data,usedforsecurity=False).digest()
    return data.ljust(0xC00,b'\xff')
