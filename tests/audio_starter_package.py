"""Extracted package, image target, and explicit-flash boundary tests (no device writes)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "audio-starter"))

import bench_protocol as bp
import flash
import package_validation as pv


def esp_image(*, app=False, chip=0, version="0.1.0", project="vp3_audio_bench"):
    header = bytearray(struct.pack("<BBBBI", 0xE9, 1, 2, 0x20, 0x40080000) + b"\0" * 16)
    struct.pack_into("<H", header, 12, chip)
    header[23] = 1
    data = bytearray(b"\x12\x34\x56\x78" * 64)
    if app:
        data[:80] = b"\0" * 80
        struct.pack_into("<I", data, 0, 0xABCD5432)
        data[16:16 + len(version)] = version.encode("ascii")
        data[48:48 + len(project)] = project.encode("ascii")
    content = header + struct.pack("<II", 0x3F400020 if app else 0x3FFF0030, len(data)) + data
    checksum = 0xEF
    for byte in data:
        checksum ^= byte
    while len(content) % 16 != 15:
        content += b"\0"
    content += bytes([checksum])
    return bytes(content + hashlib.sha256(content).digest())


def partition_table(*, app_offset=0x10000, overlap=False, extra_app=False):
    entries = [(1, 2, 0x9000, 0x6000, "nvs"), (1, 1, 0xE000 if overlap else 0xF000, 0x1000, "phy_init"),
               (0, 0, app_offset, 0x3F0000, "factory")]
    if extra_app:
        entries.append((0, 0x10, 0x20000, 0x10000, "ota_0"))
    content = b"".join(struct.pack("<HBBII16sI", 0x50AA, kind, subtype, offset, size, name.encode(), 0)
                       for kind, subtype, offset, size, name in entries)
    content += b"\xeb\xeb" + b"\xff" * 14 + hashlib.md5(content, usedforsecurity=False).digest()
    return content.ljust(0xC00, b"\xff")


def write_index(root, **changes):
    files = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.name in {pv.MANIFEST_NAME, "SHA256SUMS.txt"}:
            continue
        data = path.read_bytes()
        files[path.relative_to(root).as_posix()] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    manifest = {"schema": pv.MANIFEST_SCHEMA, "board_id": bp.BOARD_ID, "chip": "esp32",
                "firmware_version": bp.FIRMWARE_VERSION, "protocol": bp.PROTOCOL,
                "source_commit": "a" * 40, "source_tree": "b" * 40, "build_run_id": "test-123",
                "files": files, "flash_args": "firmware/flasher_args.json", "physical_acceptance": "unverified",
                "esptool_version": "4.8.1"}
    manifest.update(changes)
    manifest_data = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("ascii")
    (root / pv.MANIFEST_NAME).write_bytes(manifest_data)
    digests = {name: declaration["sha256"] for name, declaration in manifest["files"].items()}
    digests[pv.MANIFEST_NAME] = hashlib.sha256(manifest_data).hexdigest()
    (root / "SHA256SUMS.txt").write_text("".join(f"{digest}  {name}\n" for name, digest in sorted(digests.items())), encoding="ascii")
    return manifest


def make_package(root):
    payloads = {"firmware/bootloader/bootloader.bin": esp_image(),
                "firmware/partition_table/partition-table.bin": partition_table(),
                "firmware/vp3_audio_bench.bin": esp_image(app=True),
                "runtime/esptool.exe": b"MZ synthetic runtime fixture; never executed",
                "START-HERE.txt": b"Local bench fixture. Physical acceptance unverified.\n"}
    flash_files = {"0x1000": "bootloader/bootloader.bin", "0x8000": "partition_table/partition-table.bin",
                   "0x10000": "vp3_audio_bench.bin"}
    args = {"write_flash_args": ["--flash_mode", "dio", "--flash_freq", "40m", "--flash_size", "4MB"],
            "flash_settings": pv.FLASH_SETTINGS, "flash_files": flash_files,
            "extra_esptool_args": {"after": "hard_reset", "before": "default_reset", "stub": True, "chip": "esp32"}}
    for offset, role in (("0x1000", "bootloader"), ("0x8000", "partition-table"), ("0x10000", "app")):
        args[role] = {"offset": offset, "file": flash_files[offset], "encrypted": "false"}
    payloads["firmware/flasher_args.json"] = json.dumps(args).encode("ascii")
    for name, data in payloads.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    write_index(root)
    return root


class AudioPackageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = make_package(Path(self.temporary.name))

    def tearDown(self):
        self.temporary.cleanup()

    def change_args(self, edit):
        path = self.root / "firmware/flasher_args.json"
        args = json.loads(path.read_text())
        edit(args)
        path.write_text(json.dumps(args), encoding="ascii")
        write_index(self.root)

    def test_full_package_provenance_and_images(self):
        verified = pv.validate_package(self.root)
        self.assertEqual([image.offset for image in verified.images], [0x1000, 0x8000, 0x10000])
        self.assertEqual(verified.summary()["physical_acceptance"], "unverified")
        self.assertEqual(verified.summary()["publisher_signature"], "not_provided")
        self.assertEqual(verified.manifest_sha256, hashlib.sha256((self.root / pv.MANIFEST_NAME).read_bytes()).hexdigest())

    def test_unlisted_missing_modified_and_replaced_payloads_fail(self):
        path = self.root / "injected.py"
        path.write_text("print('unexpected')")
        with self.assertRaises(pv.PackageError):
            pv.validate_package(self.root)
        path.unlink()
        path = self.root / "START-HERE.txt"
        original = path.read_bytes()
        path.write_bytes(b"X" * len(original))
        with self.assertRaises(pv.PackageError):
            pv.validate_package(self.root)
        path.unlink()
        with self.assertRaises(pv.PackageError):
            pv.validate_package(self.root)

    def test_duplicate_json_unknown_manifest_and_wrong_provenance_rejected(self):
        path = self.root / pv.MANIFEST_NAME
        raw = path.read_text()
        path.write_text(raw.replace('"chip": "esp32"', '"chip": "esp32", "chip": "esp32"'))
        with self.assertRaises(pv.PackageError):
            pv.validate_package(self.root)
        for changes in ({"extra": "unsafe"}, {"source_commit": "short"}, {"chip": "esp32s3"},
                        {"physical_acceptance": "passed"}, {"esptool_version": "latest"}):
            with self.subTest(changes=changes):
                write_index(self.root, **changes)
                with self.assertRaises(pv.PackageError):
                    pv.validate_package(self.root)

    def test_path_escape_and_reserved_names_rejected(self):
        for path in ("../payload.bin", "/tmp/payload", "firmware/../app.bin", "C:/app.bin", "a\\b", "a//b", "NUL", "AUX.txt", "name. "):
            with self.subTest(path=path), self.assertRaises(pv.PackageError):
                pv.safe_path(path)

    def test_case_colliding_manifest_paths_rejected_on_any_filesystem(self):
        manifest = write_index(self.root)
        declarations = dict(manifest["files"])
        declarations["start-here.txt"] = dict(declarations["START-HERE.txt"])
        write_index(self.root, files=declarations)
        with self.assertRaisesRegex(pv.PackageError, "reserved or duplicate path"):
            pv.validate_package(self.root)

    def test_distinct_case_colliding_filesystem_entries_rejected(self):
        original = self.root / "START-HERE.txt"
        alternate = self.root / "start-here.txt"
        alternate.write_text("case collision")
        if original.samefile(alternate):
            self.skipTest("This filesystem aliases differently cased names; manifest collision coverage runs separately")
        write_index(self.root)
        with self.assertRaisesRegex(pv.PackageError, "Case-colliding package paths"):
            pv.validate_package(self.root)

    @unittest.skipUnless(hasattr(os, "symlink") and os.name != "nt", "Unprivileged Unix symlink fixture")
    def test_symlink_files_and_directories_rejected(self):
        link = self.root / "linked"
        link.symlink_to(self.root / "firmware", target_is_directory=True)
        with self.assertRaises(pv.PackageError):
            pv.validate_package(self.root)
        link.unlink()
        link.symlink_to(self.root / "START-HERE.txt")
        with self.assertRaises(pv.PackageError):
            pv.validate_package(self.root)

    def test_wrong_chip_and_wrong_app_identity_fail_even_with_valid_manifest_hash(self):
        app = self.root / "firmware/vp3_audio_bench.bin"
        for data in (esp_image(app=True, chip=9), esp_image(app=True, version="9.9.9"), esp_image(app=True, project="unrelated_app")):
            with self.subTest(image_sha=hashlib.sha256(data).hexdigest()):
                app.write_bytes(data)
                write_index(self.root)
                with self.assertRaises(pv.PackageError):
                    pv.validate_package(self.root)

    def test_app_xor_and_appended_sha_both_checked(self):
        app = self.root / "firmware/vp3_audio_bench.bin"
        original = app.read_bytes()
        altered = bytearray(original)
        altered[120] ^= 1
        app.write_bytes(altered)
        write_index(self.root)
        with self.assertRaisesRegex(pv.PackageError, "XOR"):
            pv.validate_package(self.root)
        altered = bytearray(original)
        altered[-1] ^= 1
        app.write_bytes(altered)
        write_index(self.root)
        with self.assertRaisesRegex(pv.PackageError, "SHA-256"):
            pv.validate_package(self.root)

    def test_partition_digest_bounds_and_overlap_checked(self):
        path = self.root / "firmware/partition_table/partition-table.bin"
        for table in (partition_table(overlap=True), partition_table(app_offset=0x20000), partition_table(extra_app=True)):
            path.write_bytes(table)
            write_index(self.root)
            with self.assertRaises(pv.PackageError):
                pv.validate_package(self.root)
        table = bytearray(partition_table())
        table[120] ^= 1
        path.write_bytes(table)
        write_index(self.root)
        with self.assertRaisesRegex(pv.PackageError, "MD5"):
            pv.validate_package(self.root)

    def test_extra_erase_force_or_data_image_is_never_accepted(self):
        edits = [lambda args: args["write_flash_args"].append("--force"),
                 lambda args: args["extra_esptool_args"].update(force=True),
                 lambda args: args["flash_files"].update({"0x9000": "nvs.bin"}),
                 lambda args: args["flash_settings"].update(flash_mode="qio"),
                 lambda args: args["flash_files"].update({"0x10000": "../outside.bin"})]
        for edit in edits:
            with self.subTest(edit=edit):
                make_package(self.root)
                self.change_args(edit)
                with self.assertRaises(pv.PackageError):
                    pv.validate_package(self.root)

    def test_encrypted_metadata_only_accepts_false_boolean_or_idf_false_string(self):
        for value in (True, "true", 0, 1, None):
            with self.subTest(value=value):
                self.change_args(lambda args: args["app"].update(encrypted=value))
                with self.assertRaises(pv.PackageError):
                    pv.validate_package(self.root)
        self.change_args(lambda args: args["app"].update(encrypted=False))
        self.assertEqual(len(pv.validate_package(self.root).images), 3)

    def test_full_sha_list_required_when_present(self):
        path = self.root / "SHA256SUMS.txt"
        lines = path.read_text().splitlines(True)
        path.write_text("".join(lines[:-1]))
        with self.assertRaises(pv.PackageError):
            pv.validate_package(self.root)
        path.write_text("".join(lines + [lines[0]]))
        with self.assertRaises(pv.PackageError):
            pv.validate_package(self.root)
        path.unlink()
        self.assertEqual(pv.validate_package(self.root).manifest["chip"], "esp32")

    def test_flash_requires_exact_reviewed_manifest_and_board_confirmation_before_vendor(self):
        verified = pv.validate_package(self.root)
        def must_not_run(*args, **kwargs):
            self.fail("Vendor must not run before explicit, unchanged approval")
        with self.assertRaises(pv.PackageError):
            flash.flash_package(self.root, "COM4", board_confirmed=False,
                                expected_manifest_sha256=verified.manifest_sha256, vendor_runner=must_not_run)
        write_index(self.root, source_commit="c" * 40)
        with self.assertRaisesRegex(pv.PackageError, "changed after review"):
            flash.flash_package(self.root, "COM4", board_confirmed=True,
                                expected_manifest_sha256=verified.manifest_sha256, vendor_runner=must_not_run)

    def test_flash_stages_verified_bytes_only_and_reconstructs_safe_exact_port_argv(self):
        verified = pv.validate_package(self.root)
        invocations = []
        stage = None
        def runner(argv, *, cwd, timeout, output=None):
            nonlocal stage
            stage = cwd
            self.assertTrue(cwd.exists())
            invocations.append(argv)
            if argv[-1] == "version":
                self.assertEqual(Path(argv[0]).read_bytes(), b"MZ synthetic runtime fixture; never executed")
                # Replacing an original image after verification cannot change the staged snapshot.
                (self.root / "firmware/vp3_audio_bench.bin").write_bytes(b"changed after review")
                return "esptool.py v4.8.1\n4.8.1\n"
            self.assertNotIn("--force", argv)
            self.assertNotIn("erase_flash", argv)
            self.assertNotIn("--erase-all", argv)
            self.assertEqual(argv[argv.index("--port") + 1], "COM4")
            self.assertEqual(argv[-6::2], ["0x1000", "0x8000", "0x10000"])
            for image, path in zip(verified.images, argv[-5::2]):
                self.assertEqual(Path(path).read_bytes(), image.data)
            return "Hash of data verified.\n"
        result = flash.flash_package(self.root, "com4", board_confirmed=True, expected_manifest_sha256=verified.manifest_sha256,
                                    frozen=True, vendor_runner=runner)
        self.assertEqual(len(invocations), 2)
        self.assertEqual(result["flash_result"], "esptool_reported_success")
        self.assertEqual(result["audio_acceptance"], "unverified")
        self.assertFalse(stage.exists())

    def test_remote_port_is_rejected_without_vendor_io(self):
        verified = pv.validate_package(self.root)
        with self.assertRaises(bp.BenchError):
            flash.flash_package(self.root, "rfc2217://remote:23", board_confirmed=True,
                                expected_manifest_sha256=verified.manifest_sha256,
                                vendor_runner=lambda *args, **kwargs: self.fail("No vendor call expected"))

    def test_runtime_verification_only_uses_staged_version_command(self):
        calls = []
        def runner(argv, **kwargs):
            calls.append(argv)
            self.assertEqual(argv[-1], "version")
            self.assertNotIn("--port", argv)
            self.assertNotIn("write_flash", argv)
            return "esptool.py v4.8.1\n4.8.1\n"
        result = flash.verify_runtime(self.root, frozen=True, vendor_runner=runner)
        self.assertEqual(result["device_io"], "not_performed")
        self.assertEqual(len(calls), 1)
        with self.assertRaises(pv.PackageError):
            flash.verify_runtime(self.root, frozen=True, vendor_runner=lambda *args, **kwargs: "esptool.py v5.0.0\n5.0.0\n")

    @unittest.skipUnless(importlib.util.find_spec("esptool") is not None, "Pinned esptool runtime installed for integration check")
    def test_real_source_runtime_version_runs_without_device_args(self):
        result = flash.verify_runtime(self.root, frozen=False)
        self.assertEqual(result["esptool_runtime"], "4.8.1")
        self.assertEqual(result["device_io"], "not_performed")

    def test_vendor_process_has_clean_pyinstaller_environment(self):
        captured = {}
        class Process:
            def __init__(self, argv, **kwargs):
                import io
                captured.update(kwargs)
                self.stdout = io.StringIO("esptool.py v4.8.1\n4.8.1\n")
            def wait(self, timeout):
                return 0
        with patch.object(flash.subprocess, "Popen", Process):
            output = flash.run_vendor(["runtime", "version"], cwd=self.root, timeout=1)
        self.assertEqual(captured["env"]["PYINSTALLER_RESET_ENVIRONMENT"], "1")
        self.assertFalse(captured["shell"])
        self.assertIn("4.8.1", output)

    def test_source_package_root_finds_optional_tools_layout(self):
        source = self.root / "tools/flash.py"
        source.parent.mkdir(exist_ok=True)
        source.write_text("# Source entrypoint fixture")
        with patch.object(flash, "__file__", str(source)):
            self.assertEqual(flash.default_package_root().resolve(), self.root.resolve())


if __name__ == "__main__":
    unittest.main(verbosity=2)
