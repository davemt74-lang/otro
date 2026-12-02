"""S31 compilation layout regression. Real S31 bootloaders use 0x2000, NOT 0x1000."""
from pathlib import Path
import importlib.util
import json
import hashlib
import tempfile
import unittest
from s31_firmware_fixture import image,partitions
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("s31_flasher", ROOT / "tools/s31-screen-camera/build_and_flash.py")
flash = importlib.util.module_from_spec(spec)
spec.loader.exec_module(flash)

class Layout(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        build = self.project / "build"
        build.mkdir()
        (build / "project_description.json").write_text(json.dumps({"target":"esp32s31","project_version":"0.3.0"}))
        self.args = {"flash_files":flash.EXPECTED_FILES,
                     "extra_esptool_args":{"chip":"esp32s31"},
                     "flash_settings":{"flash_mode":"dio","flash_size":"16MB","flash_freq":"80m"}}
        for offset,name in flash.EXPECTED_FILES.items():
            path=build/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(partitions() if offset=="0x8000" else image(app=offset=="0x10000"))
        self.build = build
        self.save()
    def save(self):
        (self.build / "flasher_args.json").write_text(json.dumps(self.args))
    def test_s31_offsets_verified(self):
        with patch.object(flash,"PROJECT",self.project):
            self.assertEqual(set(flash.validate_built()),{"0x2000","0x8000","0x10000"})
    def test_reject_esp32_old_bootloader(self):
        self.args["flash_files"]={"0x1000":"bootloader/bootloader.bin","0x8000":"partition_table/partition-table.bin","0x10000":"vp3_s31_screen_camera_bench.bin"}
        self.save()
        with patch.object(flash,"PROJECT",self.project),self.assertRaisesRegex(ValueError,"offset"):
            flash.validate_built()
    def test_wrong_chip_and_settings(self):
        self.args["extra_esptool_args"]["chip"]="esp32"
        self.save()
        with patch.object(flash,"PROJECT",self.project),self.assertRaisesRegex(ValueError,"chip"):
            flash.validate_built()
        self.args["extra_esptool_args"]["chip"]="esp32s31"
        self.args["flash_settings"]["flash_size"]="4MB"
        self.save()
        with patch.object(flash,"PROJECT",self.project),self.assertRaisesRegex(ValueError,"settings"):
            flash.validate_built()
    def test_reject_tampered_image(self):
        (self.build / flash.EXPECTED_FILES["0x2000"]).write_bytes(b"not a valid image")
        with patch.object(flash,"PROJECT",self.project),self.assertRaisesRegex(ValueError,"ESP image"):
            flash.validate_built()

if __name__=="__main__":unittest.main()
