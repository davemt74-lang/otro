"""Prebuilt S31 flash contract: no hardware IO in read-only mode."""
from pathlib import Path
import importlib.util
import hashlib
import json
import tempfile
import unittest
from s31_firmware_fixture import image,partitions
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location("s31_prebuilt",ROOT/"tools/s31-screen-camera/flash_prebuilt.py")
f=importlib.util.module_from_spec(spec);spec.loader.exec_module(f)

class Prebuilt(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        images={}
        for offset,name in f.FLASH_MAP.items():
            p=self.root/name;p.parent.mkdir(parents=True,exist_ok=True)
            data=partitions() if offset=="0x8000" else image(app=offset=="0x10000")
            p.write_bytes(data)
            images[offset]={"path":name,"bytes":len(data),"sha256":hashlib.sha256(data).hexdigest()}
        self.manifest={"schema":"vp3.s31.prebuilt.v1","board_id":f.BOARD,"chip":f.CHIP,
                       "firmware_version":"0.3.1","physical_acceptance":"unverified",
                       "flash_settings":f.SETTINGS,"flash_images":images}
        self.save()
    def save(self):
        (self.root/"firmware-manifest.json").write_text(json.dumps(self.manifest))
    def test_good_package(self):
        self.assertEqual(f.validate_package(self.root)["chip"],"esp32s31")
    def test_reject_legacy_bootloader_offset(self):
        self.manifest["flash_images"]["0x1000"]=self.manifest["flash_images"].pop("0x2000")
        self.save()
        with self.assertRaisesRegex(ValueError,"offset"):f.validate_package(self.root)
    def test_reject_tampered_image(self):
        p=self.root/f.FLASH_MAP["0x2000"];p.write_bytes(p.read_bytes()+b"X")
        with self.assertRaisesRegex(ValueError,"hash mismatch"):f.validate_package(self.root)
    def test_reject_wrong_board(self):
        self.manifest["board_id"]="espressif.lyrat-mini.1_2";self.save()
        with self.assertRaisesRegex(ValueError,"board"):f.validate_package(self.root)
    def test_reject_false_physical_claim(self):
        self.manifest["physical_acceptance"]="passed";self.save()
        with self.assertRaisesRegex(ValueError,"physical"):f.validate_package(self.root)
    def test_reject_partition_overrun(self):
        p=self.root/f.FLASH_MAP["0x8000"];p.write_bytes(bytes.fromhex("AA50")+b"\\0"*4096)
        with self.assertRaisesRegex(ValueError,"length"):f.validate_package(self.root)
    def test_reject_unknown_ports(self):
        for port in ("","COM0","COM5 & rm foo","/tmp/device"):
            with self.subTest(port=port),self.assertRaises(ValueError):f.build_command(port,self.root)
        self.assertIn("esp32s31",f.build_command("COM5",self.root))
    def test_verify_and_dry_run_do_not_flash(self):
        with patch.object(f.subprocess,"run",side_effect=AssertionError("Hardware invoked")):
            self.assertEqual(f.main(["verify","--package-dir",str(self.root)]),0)
            self.assertEqual(f.main(["print-command","--port","COM5","--confirm-board",f.CONFIRM,"--package-dir",str(self.root)]),0)
    def test_flash_requires_board_confirmation(self):
        with patch.object(f.subprocess,"run",side_effect=AssertionError("Hardware invoked")):
            with self.assertRaises(SystemExit):
                f.main(["flash","--port","COM5","--package-dir",str(self.root)])

if __name__=="__main__":unittest.main()
