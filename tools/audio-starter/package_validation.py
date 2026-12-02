"""Offline verification for the extracted VP3 Audio Starter bench package.

Checksums establish package consistency, not publisher signatures or physical
board identity. No package-supplied command line is executed by this module.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import struct
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from bench_protocol import BOARD_ID, FIRMWARE_VERSION, PROTOCOL, ProtocolError, strict_json

MANIFEST_NAME = "audio-starter-package.json"
MANIFEST_SCHEMA = "vp3.audio-starter.package.v1"
ESPTOOL_VERSION = "4.8.1"
FLASH_SETTINGS = {"flash_mode": "dio", "flash_freq": "40m", "flash_size": "4MB"}
FLASH_BYTES = 4 * 1024 * 1024
MAX_PACKAGE_BYTES = 768 * 1024 * 1024
MAX_FILE_BYTES = 256 * 1024 * 1024
MAX_FILES = 10000


class PackageError(Exception):
    pass


@dataclass(frozen=True)
class FlashImage:
    offset: int
    path: str
    sha256: str
    size: int
    data: bytes


@dataclass(frozen=True)
class VerifiedPackage:
    root: Path
    manifest: dict[str, Any]
    images: tuple[FlashImage, ...]
    flash_settings: dict[str, str]
    manifest_sha256: str

    def summary(self) -> dict[str, Any]:
        return {"schema": self.manifest["schema"], "board_id": self.manifest["board_id"],
                "firmware_version": self.manifest["firmware_version"],
                "source_commit": self.manifest["source_commit"], "source_tree": self.manifest["source_tree"],
                "build_run_id": self.manifest["build_run_id"], "files_verified": len(self.manifest["files"]),
                "manifest_sha256": self.manifest_sha256,
                "flash_images": [{"offset": hex(i.offset), "path": i.path, "sha256": i.sha256,
                                  "bytes": i.size} for i in self.images],
                "physical_acceptance": "unverified", "publisher_signature": "not_provided"}


def safe_path(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 240 or "\\" in value or "\x00" in value:
        raise PackageError("Invalid package path")
    pure = PurePosixPath(value)
    if pure.is_absolute() or pure.as_posix() != value:
        raise PackageError("Package paths must be canonical relative paths")
    for part in value.split("/"):
        if part in {"", ".", ".."} or part[-1:] in {".", " "} or any(ord(c) < 32 or ord(c) > 126 or c in '<>:"|?*' for c in part):
            raise PackageError("Unsafe package path")
        if part.split(".", 1)[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(10)), *(f"LPT{i}" for i in range(10))}:
            raise PackageError("Reserved Windows package path")
    return value


def _regular(path: Path) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError as exc:
        raise PackageError(f"Cannot inspect package file: {path.name}") from exc
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise PackageError("Symlinks and reparse points are not permitted in a flash package")
    if not stat.S_ISREG(info.st_mode):
        raise PackageError("The package contains a non-regular file")
    return info


def _inventory(root: Path) -> dict[str, Path]:
    result: dict[str, Path] = {}
    folded: set[str] = set()
    stack = [root]
    count = 0
    while stack:
        directory = stack.pop()
        for entry in directory.iterdir():
            count += 1
            if count > MAX_FILES * 2:
                raise PackageError("Too many package entries")
            relative = safe_path(entry.relative_to(root).as_posix())
            if relative.casefold() in folded:
                raise PackageError("Case-colliding package paths")
            folded.add(relative.casefold())
            info = entry.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise PackageError("Symlinks and reparse points are not permitted in a flash package")
            if stat.S_ISDIR(info.st_mode):
                stack.append(entry)
            elif stat.S_ISREG(info.st_mode):
                result[relative] = entry
            else:
                raise PackageError("The package contains a special file")
    return result


def _read_json(path: Path, maximum: int = 2 * 1024 * 1024) -> Any:
    if _regular(path).st_size > maximum:
        raise PackageError(f"{path.name} is too large")
    try:
        return strict_json(path.read_bytes())
    except (ProtocolError, OSError) as exc:
        raise PackageError(f"Invalid {path.name}: {exc}") from exc


def _keys(value: Any, required: set[str], name: str, optional: set[str] | None = None) -> None:
    if not isinstance(value, dict) or not required <= set(value) or set(value) - required - (optional or set()):
        raise PackageError(f"Unexpected {name} fields")


def _hex(value: Any, length: int, name: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{" + str(length) + "}", value):
        raise PackageError(f"Invalid {name}")


def checked_bytes(root: Path, relative: str, declaration: dict[str, Any]) -> bytes:
    """Read a bounded verified snapshot (also used immediately before staging)."""
    relative = safe_path(relative)
    path = root.joinpath(*relative.split("/"))
    for parent in path.parents:
        if parent == root:
            break
        info = parent.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PackageError("Package parent changed to a symlink/reparse point")
    info = _regular(path)
    if info.st_size != declaration["bytes"] or info.st_size > MAX_FILE_BYTES:
        raise PackageError(f"Package size mismatch: {relative}")
    with path.open("rb") as source:
        opened = os.fstat(source.fileno())
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise PackageError("Package file changed during verification")
        data = source.read(MAX_FILE_BYTES + 1)
    if len(data) != declaration["bytes"] or hashlib.sha256(data).hexdigest() != declaration["sha256"]:
        raise PackageError(f"Package checksum mismatch: {relative}")
    return data


def _verify_stream(path: Path, relative: str, declaration: dict[str, Any]) -> None:
    info = _regular(path)
    if info.st_size != declaration["bytes"]:
        raise PackageError(f"Package size mismatch: {relative}")
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as source:
        opened = os.fstat(source.fileno())
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise PackageError("Package file changed during verification")
        for block in iter(lambda: source.read(1024 * 1024), b""):
            total += len(block)
            if total > declaration["bytes"]:
                raise PackageError(f"Package file grew during verification: {relative}")
            digest.update(block)
    if total != declaration["bytes"] or digest.hexdigest() != declaration["sha256"]:
        raise PackageError(f"Package checksum mismatch: {relative}")


def _verify_image(data: bytes, *, app: bool) -> None:
    if not 32 <= len(data) <= FLASH_BYTES or data[0] != 0xE9 or not 1 <= data[1] <= 16:
        raise PackageError("Invalid ESP firmware image header")
    if struct.unpack_from("<H", data, 12)[0] != 0:
        raise PackageError("Image targets a different chip; ESP32 is required")
    if data[2] != 2 or data[3] != 0x20:
        raise PackageError("Image must target DIO, 40 MHz, 4 MB flash")
    if data[23] != 1:
        raise PackageError("Firmware image must contain its appended SHA-256 digest")
    cursor = 24
    checksum = 0xEF
    first_segment: bytes | None = None
    for _ in range(data[1]):
        if cursor + 8 > len(data):
            raise PackageError("Truncated ESP image segment header")
        address, size = struct.unpack_from("<II", data, cursor)
        cursor += 8
        if size > FLASH_BYTES or cursor + size > len(data) or address + size > 2**32:
            raise PackageError("Invalid ESP image segment bounds")
        segment = data[cursor:cursor + size]
        if first_segment is None:
            first_segment = segment
        for byte in segment:
            checksum ^= byte
        cursor += size
    checksum_position = ((cursor + 16) // 16) * 16 - 1
    image_end = checksum_position + 1
    if len(data) != image_end + 32 or any(data[cursor:checksum_position]):
        raise PackageError("Invalid ESP image padding or unexpected trailing data")
    if data[checksum_position] != checksum:
        raise PackageError("ESP image XOR checksum failed")
    if hashlib.sha256(data[:image_end]).digest() != data[image_end:]:
        raise PackageError("ESP image appended SHA-256 failed")
    if app:
        if not first_segment or len(first_segment) < 80 or struct.unpack_from("<I", first_segment)[0] != 0xABCD5432:
            raise PackageError("Missing ESP-IDF application descriptor")
        try:
            version = first_segment[16:48].split(b"\0", 1)[0].decode("ascii")
            project = first_segment[48:80].split(b"\0", 1)[0].decode("ascii")
        except UnicodeDecodeError as exc:
            raise PackageError("Invalid firmware application descriptor") from exc
        if version != FIRMWARE_VERSION or project != "vp3_audio_bench":
            raise PackageError("Application project or version does not match the known bench firmware")


def _verify_partition_table(data: bytes, app_size: int) -> None:
    if not data or len(data) > 0x1000 or len(data) % 32:
        raise PackageError("Invalid partition table size")
    entries = []
    md5_seen = False
    for position in range(0, len(data), 32):
        entry = data[position:position + 32]
        if entry == b"\xff" * 32:
            if not md5_seen or any(byte != 0xFF for byte in data[position:]):
                raise PackageError("Missing partition digest or unexpected partition padding")
            break
        magic = struct.unpack_from("<H", entry)[0]
        if magic == 0xEBEB:
            if md5_seen or entry[2:16] != b"\xff" * 14 or hashlib.md5(data[:position], usedforsecurity=False).digest() != entry[16:]:
                raise PackageError("Partition table MD5 failed")
            md5_seen = True
            if any(byte != 0xFF for byte in data[position + 32:]):
                raise PackageError("Unexpected data after partition digest")
            break
        if magic != 0x50AA or md5_seen:
            raise PackageError("Invalid partition table entry")
        _, kind, subtype, offset, size, name, flags = struct.unpack("<HBBII16sI", entry)
        if flags != 0 or offset < 0x9000 or offset % 0x1000 or size == 0 or size % 0x1000 or offset + size > FLASH_BYTES:
            raise PackageError("Unsafe partition bounds or flags")
        if kind == 0:
            if subtype != 0 or offset != 0x10000 or size < app_size:
                raise PackageError("Only a factory app at 0x10000 is supported")
        elif kind != 1 or subtype not in {1, 2}:
            raise PackageError("Only NVS/PHY data partitions and one factory application are supported")
        if any(offset < other[2] + other[3] and other[2] < offset + size for other in entries):
            raise PackageError("Overlapping flash partitions")
        if any((kind, subtype) == other[:2] for other in entries):
            raise PackageError("Duplicate partition role")
        entries.append((kind, subtype, offset, size))
    if not md5_seen or len([entry for entry in entries if entry[0] == 0]) != 1:
        raise PackageError("Partition table must have a valid digest and exactly one factory application")


def _flash_images(root: Path, manifest: dict[str, Any]) -> tuple[FlashImage, ...]:
    filename = manifest["flash_args"]
    args = strict_json(checked_bytes(root, filename, manifest["files"][filename]))
    _keys(args, {"write_flash_args", "flash_settings", "flash_files", "extra_esptool_args"}, "flasher arguments",
          {"bootloader", "partition-table", "app"})
    if args["flash_settings"] != FLASH_SETTINGS:
        raise PackageError("Unexpected flash settings; DIO/40m/4MB is required")
    expected_extra = {"after": "hard_reset", "before": "default_reset", "stub": True, "chip": "esp32"}
    if args["extra_esptool_args"] != expected_extra or type(args["extra_esptool_args"].get("stub")) is not bool:
        raise PackageError("Unsafe esptool configuration")
    flags = args["write_flash_args"]
    if not isinstance(flags, list) or len(flags) != 6 or any(not isinstance(v, str) for v in flags):
        raise PackageError("Invalid write_flash arguments")
    decoded = {}
    for flag, value in zip(flags[::2], flags[1::2]):
        if flag not in {"--flash_mode", "--flash_freq", "--flash_size"} or flag in decoded:
            raise PackageError("Unsafe or duplicate write_flash argument")
        decoded[flag] = value
    if decoded != {"--" + key: value for key, value in FLASH_SETTINGS.items()}:
        raise PackageError("Inconsistent flash arguments")
    files = args["flash_files"]
    if not isinstance(files, dict) or set(files) != {"0x1000", "0x8000", "0x10000"}:
        raise PackageError("Exactly bootloader, partition table, and factory app images are required")
    base = PurePosixPath(filename).parent
    images = []
    for offset_text, role in (("0x1000", "bootloader"), ("0x8000", "partition-table"), ("0x10000", "app")):
        relative_image = safe_path(files[offset_text])
        relative = safe_path((base / relative_image).as_posix())
        if not relative.endswith(".bin") or relative not in manifest["files"]:
            raise PackageError("Flash image is missing from the package manifest")
        if role in args:
            metadata = args[role]
            _keys(metadata, {"offset", "file", "encrypted"}, "flash image metadata")
            unencrypted = metadata["encrypted"] is False or (type(metadata["encrypted"]) is str and metadata["encrypted"] == "false")
            if metadata["offset"] != offset_text or metadata["file"] != relative_image or not unencrypted:
                raise PackageError("Inconsistent or encrypted flash image metadata")
        declaration = manifest["files"][relative]
        data = checked_bytes(root, relative, declaration)
        images.append(FlashImage(int(offset_text, 16), relative, declaration["sha256"], len(data), data))
    if images[0].size > 0x7000:
        raise PackageError("Bootloader overlaps the partition table")
    _verify_image(images[0].data, app=False)
    _verify_image(images[2].data, app=True)
    _verify_partition_table(images[1].data, images[2].size)
    return tuple(images)


def validate_package(root: Path | str) -> VerifiedPackage:
    root = Path(root).absolute()
    try:
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PackageError("Choose an extracted package directory, not a symlink or archive")
        inventory = _inventory(root)
        if MANIFEST_NAME not in inventory:
            raise PackageError("Missing audio-starter-package.json")
        if _regular(inventory[MANIFEST_NAME]).st_size > 2 * 1024 * 1024:
            raise PackageError("Package manifest is too large")
        manifest_data = inventory[MANIFEST_NAME].read_bytes()
        manifest_digest = hashlib.sha256(manifest_data).hexdigest()
        manifest = strict_json(manifest_data)
        _keys(manifest, {"schema", "board_id", "chip", "firmware_version", "protocol", "source_commit", "source_tree",
                         "build_run_id", "files", "flash_args", "physical_acceptance", "esptool_version"}, "package manifest")
        expected = {"schema": MANIFEST_SCHEMA, "board_id": BOARD_ID, "chip": "esp32", "firmware_version": FIRMWARE_VERSION,
                    "protocol": PROTOCOL, "flash_args": "firmware/flasher_args.json", "physical_acceptance": "unverified",
                    "esptool_version": ESPTOOL_VERSION}
        if any(manifest[key] != value for key, value in expected.items()):
            raise PackageError("Manifest does not describe the supported unverified Audio Starter bench package")
        _hex(manifest["source_commit"], 40, "source commit")
        _hex(manifest["source_tree"], 40, "source tree")
        if not isinstance(manifest["build_run_id"], str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", manifest["build_run_id"]):
            raise PackageError("Invalid build run identity")
        files = manifest["files"]
        if not isinstance(files, dict) or not 4 <= len(files) <= MAX_FILES:
            raise PackageError("Invalid manifest file inventory")
        total = 0
        folded = set()
        for relative, declaration in files.items():
            safe_path(relative)
            if relative in {MANIFEST_NAME, "SHA256SUMS.txt"} or relative.casefold() in folded:
                raise PackageError("Manifest contains a reserved or duplicate path")
            folded.add(relative.casefold())
            _keys(declaration, {"sha256", "bytes"}, "file checksum")
            _hex(declaration["sha256"], 64, "file checksum")
            if type(declaration["bytes"]) is not int or not 0 <= declaration["bytes"] <= MAX_FILE_BYTES:
                raise PackageError("Invalid file size")
            total += declaration["bytes"]
        if total > MAX_PACKAGE_BYTES:
            raise PackageError("Package exceeds the permitted size")
        payload_paths = set(inventory) - {MANIFEST_NAME, "SHA256SUMS.txt"}
        if payload_paths != set(files):
            raise PackageError("Package inventory differs from the manifest (missing or unlisted files)")
        if manifest["flash_args"] not in files:
            raise PackageError("Flasher arguments are not manifest-indexed")
        for relative, declaration in files.items():
            _verify_stream(inventory[relative], relative, declaration)
        if "SHA256SUMS.txt" in inventory:
            checksum_file = inventory["SHA256SUMS.txt"]
            if _regular(checksum_file).st_size > 2 * 1024 * 1024:
                raise PackageError("Checksum list is too large")
            listed = {}
            for line in checksum_file.read_text(encoding="ascii").splitlines():
                match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
                if not match or match[2] in listed:
                    raise PackageError("Invalid or duplicate checksum list entry")
                safe_path(match[2])
                listed[match[2]] = match[1]
            expected_digests = {path: declaration["sha256"] for path, declaration in files.items()}
            expected_digests[MANIFEST_NAME] = manifest_digest
            if listed != expected_digests:
                raise PackageError("SHA256SUMS.txt must cover the complete payload and package manifest")
        return VerifiedPackage(root, manifest, _flash_images(root, manifest), dict(FLASH_SETTINGS), manifest_digest)
    except PackageError:
        raise
    except (OSError, ProtocolError, UnicodeError, KeyError, TypeError, ValueError, struct.error) as exc:
        raise PackageError(f"Invalid or unreadable package: {exc}") from exc
