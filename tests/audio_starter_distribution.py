"""Release boundary tests: provenance and exact artifact inventories."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location(
    "audio_distribution", ROOT / "scripts/build_audio_starter_package.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class DistributionTests(unittest.TestCase):
    def test_changed_missing_or_extra_payload_fails_evidence_check(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            binary = root / "application.bin"
            binary.write_bytes(b"compiled bytes")
            evidence = {"files": module.inventory(root)}
            module.write_json(root / "evidence.json", evidence)
            module.check_inventory(root, evidence, "evidence.json")
            binary.write_bytes(b"replaced bytes")
            with self.assertRaises(ValueError):
                module.check_inventory(root, evidence, "evidence.json")
            binary.write_bytes(b"compiled bytes")
            (root / "unexpected.bin").write_bytes(b"extra")
            with self.assertRaises(ValueError):
                module.check_inventory(root, evidence, "evidence.json")
            (root / "unexpected.bin").unlink()
            binary.unlink()
            with self.assertRaises(ValueError):
                module.check_inventory(root, evidence, "evidence.json")

    def test_portable_paths_cannot_escape_or_change_windows_semantics(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertEqual(module.safe_child(root, "firmware/bootloader.bin"),
                             root / "firmware/bootloader.bin")
            for name in ("../outside", "/absolute", r"C:\outside", "file:stream",
                         "a/../b", "a//b", "./b", "a\x00b", r"a\b", "a\nb"):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    module.safe_child(root, name)

    @unittest.skipIf(sys.platform == "win32", "Windows runner symlink privilege varies")
    def test_symlink_bytes_cannot_enter_distribution(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "package"
            root.mkdir()
            outside = root.parent / "secret"
            outside.write_text("not a payload", encoding="utf-8")
            (root / "linked").symlink_to(outside)
            with self.assertRaises(ValueError):
                module.inventory(root)
            with self.assertRaises(ValueError):
                module.safe_child(root, "linked")

    def test_same_tree_different_commit_is_not_silently_substituted(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            firmware = root / "firmware"
            firmware.mkdir()
            module.write_json(firmware / "firmware-build-evidence.json", {
                "source_commit": "a" * 40, "source_tree": "c" * 40,
                "build_run_id": "local", "physical_acceptance": "unverified", "files": {},
            })
            with patch.object(module, "source_identity", return_value=("b" * 40, "c" * 40)):
                with self.assertRaisesRegex(ValueError, "exact source/build"):
                    module.assemble(firmware, root / "windows", root / "output")
            self.assertFalse((root / "output").exists())

    def test_physical_verified_artifact_cannot_be_promoted_as_release_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            firmware = root / "firmware"
            firmware.mkdir()
            module.write_json(firmware / "firmware-build-evidence.json", {
                "source_commit": "a" * 40, "source_tree": "c" * 40,
                "build_run_id": "local", "physical_acceptance": "passed", "files": {},
            })
            with patch.object(module, "source_identity", return_value=("a" * 40, "c" * 40)):
                with self.assertRaisesRegex(ValueError, "exact source/build"):
                    module.assemble(firmware, root / "windows", root / "output")

    def test_committed_source_is_required_for_release_provenance(self):
        with patch.object(module, "run", return_value=" M tools/audio-starter/bench.py"):
            with self.assertRaisesRegex(ValueError, "Commit the bench source"):
                module.source_identity()


if __name__ == "__main__":
    unittest.main(verbosity=2)
