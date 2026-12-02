"""Verified, board-confirmed prebuilt firmware flash for ESP32-S31-Korvo-1 V1.1.

This is a local bench tool: it does not provide Cloud enrollment, remote camera
activation, software signing, or physical hardware acceptance. To flash, use the
ESP-IDF 6.1.1 Python environment with an esptool that supports esp32s31.
"""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

BOARD = "espressif.s31-korvo-1.1_1"
CHIP = "esp32s31"
CONFIRM = "S31-KORVO-1-V1.1"
FLASH_MAP = {
    "0x2000": "firmware/bootloader/bootloader.bin",
    "0x8000": "firmware/partition_table/partition-table.bin",
    "0x10000": "firmware/vp3_s31_screen_camera_bench.bin",
}
LIMITS = {"0x2000": 0x6000, "0x8000": 0x1000, "0x10000": 0x300000}
SETTINGS = {"flash_mode": "dio", "flash_size": "16MB", "flash_freq": "80m"}

def validate_package(root: Path) -> dict:
    """No device I/O. Check every image, its flash address and manifest."""
    root = root.resolve()
    source = root / "firmware-manifest.json"
    if not source.is_file():
        raise ValueError("Missing firmware-manifest.json")
    manifest = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema") != "vp3.s31.prebuilt.v1":
        raise ValueError("Unsupported firmware manifest")
    if manifest.get("board_id") != BOARD or manifest.get("chip") != CHIP:
        raise ValueError("Wrong board or chip")
    if manifest.get("physical_acceptance") != "unverified":
        raise ValueError("No physical acceptance is certified")
    if manifest.get("flash_settings") != SETTINGS:
        raise ValueError("Unexpected flashing settings")
    images = manifest.get("flash_images")
    if not isinstance(images, dict) or set(images) != set(FLASH_MAP):
        raise ValueError("Unexpected flash offsets")
    for offset, name in FLASH_MAP.items():
        spec = images[offset]
        if not isinstance(spec, dict) or spec.get("path") != name:
            raise ValueError("Unexpected image name")
        path = root / name
        if path.is_symlink() or not path.resolve().is_relative_to(root) or not path.is_file():
            raise ValueError("Missing/unsafe image " + name)
        data = path.read_bytes()
        if not (0 < len(data) <= LIMITS[offset]):
            raise ValueError("Image length exceeds partition")
        if offset != "0x8000" and data[:1] != bytes((0xE9,)):
            raise ValueError("Invalid bootable ESP image")
        if offset == "0x8000" and data[:2] != bytes.fromhex("AA50"):
            raise ValueError("Invalid ESP partition table")
        if spec.get("bytes") != len(data) or spec.get("sha256") != hashlib.sha256(data).hexdigest():
            raise ValueError("Image hash mismatch: " + name)
    return manifest

def build_command(port: str, root: Path) -> list[str]:
    if not re.fullmatch(r"COM[1-9][0-9]{0,2}|/dev/(?:ttyUSB|ttyACM|cu[.]usbserial|cu[.]wchusbserial)[A-Za-z0-9_.-]{0,60}", port):
        raise ValueError("Select an explicit supported COM/serial port")
    return [sys.executable, "-m", "esptool", "--chip", CHIP, "--port", port,
            "--baud", "460800", "--before", "default-reset", "--after", "hard-reset",
            "--no-stub", "write-flash", "--flash-mode", "dio", "--flash-freq", "80m",
            "--flash-size", "16MB",
            *[v for offset, name in FLASH_MAP.items() for v in
              (offset, str((root / name).resolve()))]]

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="VP3 S31 V1.1 prebuilt bench firmware")
    parser.add_argument("action", choices=("verify", "print-command", "flash"))
    parser.add_argument("--port")
    parser.add_argument("--confirm-board", default="")
    parser.add_argument("--package-dir", type=Path, default=Path(__file__).resolve().parent)
    args = parser.parse_args(argv)
    try:
        root = args.package_dir.resolve()
        manifest = validate_package(root)
        print(f"Verified S31 {manifest['firmware_version']} binary images; physical acceptance remains unverified.")
        if args.action == "verify":
            return 0
        if args.confirm_board != CONFIRM:
            parser.error("Confirm physical S31 Korvo V1.1 PCB with --confirm-board " + CONFIRM)
        if not args.port:
            parser.error("Explicit COM/serial port required")
        command = build_command(args.port, root)
        if args.action == "print-command":
            print("Not executed:", " ".join(command))
            return 0
        result = subprocess.run(command, check=False)
        if result.returncode:
            raise RuntimeError(f"esptool exited {result.returncode}")
        print("Flash process finished. Real LCD, camera, touch and audio tests remain unverified.")
        return 0
    except (ValueError, OSError, RuntimeError, KeyError, json.JSONDecodeError) as exc:
        parser.exit(1, "Firmware verification/flash rejected: " + str(exc) + chr(10))

if __name__ == "__main__":
    raise SystemExit(main())
