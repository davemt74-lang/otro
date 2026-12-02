"""S31 image/partition integrity and checked-bytes flashing regressions. No I/O."""
import hashlib
import importlib.util
import json
from pathlib import Path
import struct
import tempfile
import types
import unittest
from unittest.mock import patch
from s31_firmware_fixture import image,partitions
import test_flash_prebuilt as fixture_module
f=fixture_module.f

class Integrity(unittest.TestCase):
    def setUp(self):
        self.fixture=fixture_module.Prebuilt();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.root=self.fixture.root;self.manifest=self.fixture.manifest
    def replace_image(self,offset,data):
        name=f.FLASH_MAP[offset];(self.root/name).write_bytes(data)
        self.manifest['flash_images'][offset]={'path':name,'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest()}
        self.fixture.save()
    def test_resealed_wrong_chip_is_rejected(self):
        self.replace_image('0x10000',image(app=True,chip=0))
        with self.assertRaisesRegex(ValueError,'chip'):f.validate_package(self.root)
    def test_resealed_wrong_project_is_rejected(self):
        self.replace_image('0x10000',image(app=True,project='other_firmware'))
        with self.assertRaisesRegex(ValueError,'project'):f.validate_package(self.root)
    def test_resealed_descriptor_version_mismatch_is_rejected(self):
        self.replace_image('0x10000',image(app=True,version='1'))
        with self.assertRaisesRegex(ValueError,'version'):f.validate_package(self.root)
    def test_magic_only_bytes_never_become_a_valid_image(self):
        self.replace_image('0x2000',bytes.fromhex('E902')+b'\0'*200)
        with self.assertRaises(ValueError):f.validate_package(self.root)
    def test_payload_xor_and_appended_hash_are_independent(self):
        data=bytearray(image(app=True));data[180]^=1
        data[-32:]=hashlib.sha256(data[:-32]).digest()
        self.replace_image('0x10000',bytes(data))
        with self.assertRaisesRegex(ValueError,'XOR'):f.validate_package(self.root)
        data=bytearray(image(app=True));data[-1]^=1;self.replace_image('0x10000',bytes(data))
        with self.assertRaisesRegex(ValueError,'SHA256'):f.validate_package(self.root)
    def test_segment_overrun_resealed_is_rejected(self):
        data=bytearray(image(app=True));struct.pack_into('<I',data,28,0xFFFFFFFF)
        self.replace_image('0x10000',bytes(data))
        with self.assertRaisesRegex(ValueError,'segment bounds'):f.validate_package(self.root)
    def test_partition_md5_and_resealed_layout_are_checked(self):
        data=bytearray(partitions());data[16]^=1;self.replace_image('0x8000',bytes(data))
        with self.assertRaises(ValueError):f.validate_package(self.root)
        self.replace_image('0x8000',partitions(offset=0x9000))
        with self.assertRaisesRegex(ValueError,'partition table layout'):f.validate_package(self.root)
        self.replace_image('0x8000',partitions(extra=True))
        with self.assertRaisesRegex(ValueError,'partition table layout'):f.validate_package(self.root)
    def test_duplicate_metadata_fields_rejected(self):
        p=self.root/'firmware-manifest.json'
        p.write_text(p.read_text().replace('"chip": "esp32s31"','"chip": "esp32s31", "chip": "esp32s31"'))
        with self.assertRaisesRegex(ValueError,'Duplicate'):f.validate_package(self.root)
    def test_no_unknown_version_or_false_attestation(self):
        self.manifest['firmware_version']='99.0.0';self.fixture.save()
        with self.assertRaisesRegex(ValueError,'version'):f.validate_package(self.root)
    def test_symlink_parent_rejected(self):
        with tempfile.TemporaryDirectory() as other:
            path=self.root/'firmware/bootloader';original=path/'bootloader.bin'
            backup=Path(other)/'bootloader.bin';backup.write_bytes(original.read_bytes());original.unlink();path.rmdir()
            try:path.symlink_to(other,target_is_directory=True)
            except OSError:self.skipTest('Symlink creation unavailable for this Windows account')
            with self.assertRaisesRegex(ValueError,'symlink'):f.validate_package(self.root)
    def test_flash_uses_isolated_staged_bytes_after_original_replacement(self):
        manifest,images,digest=f.package_snapshot(self.root)
        expected=images['0x10000'];called=[]
        original=f.flash_snapshot
        def replaced(snapshot,port,reviewed,actual):
            (self.root/f.FLASH_MAP['0x10000']).write_bytes(b'changed after verification')
            return original(snapshot,port,reviewed,actual)
        def runner(argv,**kwargs):
            called.append(argv);stage=Path(kwargs['cwd'])
            self.assertNotEqual(stage,self.root);self.assertIn('-I',argv)
            self.assertEqual((stage/f.FLASH_MAP['0x10000']).read_bytes(),expected)
            self.assertEqual(argv.count('write-flash'),1);self.assertEqual(kwargs['timeout'],180)
            return types.SimpleNamespace(returncode=0)
        with patch.object(f,'flash_snapshot',side_effect=replaced),patch.object(f.subprocess,'run',side_effect=runner):
            self.assertEqual(f.main(['flash','--package-dir',str(self.root),'--port','COM5','--confirm-board',f.CONFIRM,
                '--expected-manifest-sha256',digest]),0)
        self.assertEqual(len(called),1)
    def test_missing_review_hash_rejects_before_vendor(self):
        with patch.object(f.subprocess,'run',side_effect=AssertionError('Hardware invoked')):
            with self.assertRaises(SystemExit):f.main(['flash','--package-dir',str(self.root),'--port','COM5','--confirm-board',f.CONFIRM])
    def test_failed_vendor_is_not_retried_or_reported_successful(self):
        _,_,digest=f.package_snapshot(self.root)
        with patch.object(f.subprocess,'run',return_value=types.SimpleNamespace(returncode=2)) as run:
            with self.assertRaises(SystemExit):f.main(['flash','--package-dir',str(self.root),'--port','COM5','--confirm-board',f.CONFIRM,
                '--expected-manifest-sha256',digest])
            self.assertEqual(run.call_count,1)

if __name__=='__main__':unittest.main()
