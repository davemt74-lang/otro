"""Collect real build evidence and assemble a verified Audio Starter bench ZIP."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "hardware/audio-starter/toolchain.lock.json"
SOURCE_PATHS = [
    "hardware/audio-starter", "tools/audio-starter",
    "scripts/build_audio_starter_package.py", "scripts/build_audio_starter_windows.py",
    "tests/audio_starter_bench.py", "tests/audio_starter_package.py",
    "tests/audio_starter_distribution.py", "docs/AUDIO-STARTER-BENCH.md",
    ".github/workflows/audio-starter-bench.yml",
]
HASH = re.compile(r"^[0-9a-f]{40}$")


def run(args: list[str], cwd: Path = ROOT) -> str:
    return subprocess.check_output(args, cwd=cwd, text=True, encoding="utf-8").strip()


def digest(path: Path) -> dict:
    with path.open("rb") as stream:
        return {"sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
                "bytes": path.stat().st_size}


def inventory(root: Path, *, excluded: tuple[str, ...] = ()) -> dict:
    files = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"Symlinks are not distributable: {path}")
        if path.is_file():
            relative = path.relative_to(root).as_posix()
            if relative not in excluded:
                files[relative] = digest(path)
    return files


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def source_identity() -> tuple[str, str]:
    if run(["git", "status", "--porcelain", "--", *SOURCE_PATHS]):
        raise ValueError("Commit the bench source before recording release provenance")
    commit = run(["git", "rev-parse", "HEAD"])
    tree = run(["git", "rev-parse", "HEAD^{tree}"])
    if not HASH.fullmatch(commit) or not HASH.fullmatch(tree):
        raise ValueError("Source commit/tree are not full Git object IDs")
    return commit, tree


def safe_child(root: Path, name: str) -> Path:
    """Accept portable, relative POSIX artifact paths only."""
    if (not isinstance(name, str) or not name or "\\" in name or ":" in name
            or "\x00" in name or any(ord(c) < 32 for c in name)):
        raise ValueError("Unsafe artifact path")
    pure = PurePosixPath(name)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in name.split("/")):
        raise ValueError("Unsafe artifact path")
    path = root.joinpath(*pure.parts)
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("Artifact escapes its root")
    if any(p.is_symlink() for p in [path, *path.parents] if p != root.parent):
        raise ValueError("Symlink in artifact path")
    return path


def check_inventory(root: Path, evidence: dict, evidence_name: str) -> None:
    if evidence.get("files") != inventory(root, excluded=(evidence_name,)):
        raise ValueError(f"{evidence_name}: artifact bytes or file inventory changed")


def copy_notices(source: Path, destination: Path) -> None:
    """Retain component notices, including nested licenses from used IDF code."""
    if not source.is_dir():
        raise ValueError(f"Missing SDK source for notice collection: {source}")
    for path in source.rglob("*"):
        if ".git" in path.parts or path.is_symlink() or not path.is_file():
            continue
        if path.name.lower().startswith(("license", "copying", "notice")):
            target = destination / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)

def check_used_submodules(sdk: Path, component_paths: list[str]) -> dict[str, str]:
    used = [Path(p).resolve() for p in component_paths
            if Path(p).resolve().is_relative_to(sdk.resolve())]
    status = subprocess.check_output(
        ["git", "submodule", "status", "--recursive"], cwd=sdk, text=True, encoding="utf-8")
    checked = {}
    for line in status.splitlines():
        if len(line) < 43:
            raise ValueError("Invalid SDK submodule status")
        relative = line[42:].split(" ", 1)[0]
        path = sdk / relative
        if not any(path.resolve().is_relative_to(component)
                   or component.is_relative_to(path.resolve()) for component in used):
            continue
        if line[0] != " " or not HASH.fullmatch(line[1:41]):
            raise ValueError(f"Used SDK submodule is not at its pinned commit: {relative}")
        if run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=path):
            raise ValueError(f"Used SDK submodule has modified or untracked files: {relative}")
        checked[relative] = line[1:41]
    return checked


def firmware_evidence(build: Path, output: Path) -> None:
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    commit, tree = source_identity()
    description = json.loads((build / "project_description.json").read_text(encoding="utf-8"))
    if (description.get("project_name") != lock["project_name"]
            or description.get("project_version") != lock["firmware_version"]
            or description.get("target") != lock["idf_target"]):
        raise ValueError("Compiled project metadata does not match the pinned board project")
    config = json.loads((build / "config/sdkconfig.json").read_text(encoding="utf-8"))
    expected = {
        "IDF_TARGET": "esp32", "ESPTOOLPY_FLASHSIZE": "4MB",
        "ESPTOOLPY_FLASHMODE": "dio", "ESPTOOLPY_FLASHFREQ": "40m",
        "PARTITION_TABLE_OFFSET": 0x8000,
        "ESP_LYRAT_MINI_V1_1_BOARD": True,
    }
    for key, value in expected.items():
        if config.get(key) != value:
            raise ValueError(f"Compiled sdkconfig mismatch: {key}")
    if config.get("BT_ENABLED") or config.get("ESP_WIFI_ENABLED"):
        raise ValueError("This local-only bench must not enable a radio")
    sdk_paths = {}
    for key, env in (("esp_adf", "ADF_PATH"), ("esp_idf", "IDF_PATH")):
        source = Path(os.environ[env]).resolve()
        if run(["git", "rev-parse", "HEAD"], cwd=source) != lock[key]["commit"]:
            raise ValueError(f"Unexpected {key} source revision")
        # Unknown files can shadow included vendor headers, so reject them as
        # well as tracked modifications. Used submodules are checked below.
        if run(["git", "status", "--porcelain", "--untracked-files=all",
                "--ignore-submodules=all"], cwd=source):
            raise ValueError(f"Modified or untracked {key} source")
        sdk_paths[key] = source
    boot_description = json.loads(
        (build / "bootloader/project_description.json").read_text(encoding="utf-8"))
    used_submodules = check_used_submodules(
        sdk_paths["esp_idf"],
        description.get("build_component_paths", []) + boot_description.get("build_component_paths", []))
    arguments = json.loads((build / "flasher_args.json").read_text(encoding="utf-8"))
    images = arguments.get("flash_files")
    if not isinstance(images, dict) or {int(k, 16) for k in images} != {0x1000, 0x8000, 0x10000}:
        raise ValueError("Build must contain exactly the bootloader, table and factory app")
    output.mkdir(parents=True, exist_ok=False)
    target = output / "firmware"
    target.mkdir()
    shutil.copyfile(build / "flasher_args.json", target / "flasher_args.json")
    for name in images.values():
        origin = safe_child(build, name)
        destination = safe_child(target, name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(origin, destination)
    # Capture sanitized compiled settings, not machine-specific absolute paths.
    write_json(target / "compiled-settings.json", {
        "project_name": description["project_name"],
        "firmware_version": description["project_version"],
        "target": description["target"],
        "settings": {key: config.get(key) for key in (
            *expected, "SPIRAM", "SPIRAM_IGNORE_NOTFOUND",
            "ESP_MAIN_TASK_STACK_SIZE", "ESP_CONSOLE_UART_BAUDRATE",
            "COMPILER_OPTIMIZATION_SIZE", "BT_ENABLED", "ESP_WIFI_ENABLED",
        )},
        "build_components": sorted(c for c in description.get("build_components", []) if c),
    })
    shutil.copyfile(LOCK, target / "toolchain.lock.json")
    for name, sdk in sdk_paths.items():
        shutil.copyfile(sdk / "LICENSE", output / f"{name}-LICENSE.txt")
    adf_sources = (
        "components/audio_board/lyrat_mini_v1_1/board_pins_config.c",
        "components/audio_hal/driver/es8311/es8311.c",
        "components/audio_hal/driver/es7243/es7243.c",
        "components/audio_hal/audio_volume.c", "components/audio_sal/audio_mem.c",
        "components/audio_sal/audio_mutex.c",
        "components/esp_peripherals/driver/i2c_bus/i2c_bus_v2.c",
    )
    adf_headers = (
        "components/audio_board/lyrat_mini_v1_1", "components/audio_board/include",
        "components/audio_hal/include", "components/audio_hal/driver/include",
        "components/audio_hal/driver/es8311", "components/audio_hal/driver/es7243",
        "components/audio_sal/include", "components/esp_peripherals/driver/i2c_bus",
    )
    adf_root = sdk_paths["esp_adf"]
    preserved = [adf_root / path for path in adf_sources]
    preserved += [header for folder in adf_headers for header in (adf_root / folder).glob("*.h")]
    for origin in preserved:
        destination = output / "source/esp-adf" / origin.relative_to(adf_root)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(origin, destination)
    # Only the small, source-only ADF adapter is linked. Include its preserved
    # notices and all licenses of the IDF components actually selected by CMake.
    notices = output / "licenses/firmware"
    compiler_path = shutil.which("xtensa-esp32-elf-gcc")
    if not compiler_path:
        raise ValueError("The actual ESP32 compiler must be on PATH")
    compiler_notices = Path(compiler_path).resolve().parent.parent / "share/licenses"
    for folder, filenames in (
        ("newlib", ("COPYING.NEWLIB", "COPYING.LIBGLOSS", "COPYING.LIB", "COPYING3.LIB")),
        ("gcc", ("COPYING.RUNTIME", "COPYING3", "COPYING3.LIB")),
    ):
        for filename in filenames:
            origin = compiler_notices / folder / filename
            destination = notices / "compiler-runtime" / folder / filename
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(origin, destination)
    for component in description.get("build_components", []):
        if not component:
            continue
        candidate = sdk_paths["esp_idf"] / "components" / component
        if candidate.is_dir():
            copy_notices(candidate, notices / "esp-idf" / component)
    shutil.copyfile(sdk_paths["esp_adf"] / "LICENSE", output / "esp_adf-LICENSE.txt")
    tools = {
        "compiler": run(["xtensa-esp32-elf-gcc", "--version"]).splitlines()[0],
        "cmake": run(["cmake", "--version"]).splitlines()[0],
        "ninja": run(["ninja", "--version"]),
        "python": sys.version.split()[0],
        "esptool": run([sys.executable, "-m", "esptool", "version"]).splitlines()[-1],
    }
    if tools["esptool"] != lock["esptool_build_version"]:
        raise ValueError("Firmware image generator must use its pinned esptool version")
    write_json(output / "firmware-build-evidence.json", {
        "schema": "vp3.audio-starter.firmware-build.v1",
        "source_commit": commit, "source_tree": tree,
        "build_run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        "board_id": lock["board_id"], "target": lock["idf_target"],
        "project_name": lock["project_name"], "firmware_version": lock["firmware_version"],
        "esp_adf_commit": lock["esp_adf"]["commit"],
        "esp_idf_commit": lock["esp_idf"]["commit"],
        "used_idf_submodules": used_submodules,
        "tools": tools, "physical_acceptance": "unverified",
        "files": inventory(output),
    })
    print(f"Collected actual firmware build evidence: {output}")


def load_validator():
    # Avoid writing __pycache__ into a package during verification.
    sys.dont_write_bytecode = True
    tools_path = str(ROOT / "tools/audio-starter")
    if tools_path not in sys.path:
        sys.path.insert(0, tools_path)
    spec = importlib.util.spec_from_file_location(
        "audio_starter_package_validation", ROOT / "tools/audio-starter/package_validation.py")
    if spec is None or spec.loader is None:
        raise ValueError("Package validator is unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def assemble(firmware: Path, windows: Path, output: Path) -> Path:
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    commit, tree = source_identity()
    evidence = {}
    for name, directory in (("firmware", firmware), ("windows", windows)):
        filename = f"{name}-build-evidence.json"
        record = json.loads((directory / filename).read_text(encoding="utf-8"))
        if (record.get("source_commit") != commit or record.get("source_tree") != tree
                or record.get("physical_acceptance") != "unverified"
                or record.get("build_run_id") != os.environ.get("GITHUB_RUN_ID", "local")):
            raise ValueError(f"{name} artifacts do not belong to this exact source/build")
        check_inventory(directory, record, filename)
        evidence[name] = record
    if (evidence["firmware"].get("esp_adf_commit") != lock["esp_adf"]["commit"]
            or evidence["firmware"].get("esp_idf_commit") != lock["esp_idf"]["commit"]
            or evidence["windows"].get("smoke_tests") != {
                "bench": "passed", "flash": "passed", "bench_gui": "passed",
                "flash_gui": "passed", "esptool_version": "4.8.1"}):
        raise ValueError("Vendor pins or Windows smoke evidence do not match")
    output.mkdir(parents=True, exist_ok=True)
    name = f"VP3-Audio-Starter-Bench-0.1.0-Windows-{commit[:12]}"
    package = output / name
    package.mkdir(exist_ok=False)
    for directory in (firmware, windows):
        shutil.copytree(directory, package, dirs_exist_ok=True)
    # Include the exact bench sources/build recipe without the rest of HomeServer.
    tracked = run(["git", "ls-files", "--", *SOURCE_PATHS]).splitlines()
    for relative in tracked:
        origin = ROOT / relative
        destination = package / "source" / relative
        if origin.is_file():
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(origin, destination)
    for filename in ("StartAudioBench.cmd", "FlashAudioBench.cmd", "START-HERE.html"):
        shutil.copyfile(ROOT / "tools/audio-starter" / filename, package / filename)
    shutil.copyfile(ROOT / "docs/AUDIO-STARTER-BENCH.md", package / "START-HERE.txt")
    # Source launch is optional; the executables are the primary Windows path.
    shutil.copytree(ROOT / "tools/audio-starter", package / "tools",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    write_json(package / "BUILD-PROVENANCE.json", {
        "schema": "vp3.audio-starter.build-provenance.v1",
        "repository": "https://github.com/davemt74-lang/Otro",
        "source_commit": commit, "source_tree": tree,
        "build_run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        "workflow_url": (
            "https://github.com/davemt74-lang/Otro/actions/runs/" + os.environ["GITHUB_RUN_ID"]
            if os.environ.get("GITHUB_RUN_ID") else None),
        "firmware": evidence["firmware"], "windows": evidence["windows"],
        "physical_acceptance": "unverified",
        "integrity_note": "SHA256 checks detect changed bytes. This package is not code-signed.",
    })
    write_json(package / "audio-starter-package.json", {
        "schema": "vp3.audio-starter.package.v1", "board_id": lock["board_id"],
        "chip": "esp32", "firmware_version": lock["firmware_version"],
        "protocol": "vp3.audio-bench.v1", "source_commit": commit,
        "source_tree": tree, "build_run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        "files": inventory(package),
        "flash_args": "firmware/flasher_args.json",
        "physical_acceptance": "unverified", "esptool_version": "4.8.1",
    })
    checksums = inventory(package)
    (package / "SHA256SUMS.txt").write_text(
        "".join(f"{info['sha256']}  {path}\n" for path, info in checksums.items()),
        encoding="utf-8")
    validator = load_validator()
    validator.validate_package(package)
    archive_path = output / (name + ".zip")
    with zipfile.ZipFile(archive_path, "x", compression=zipfile.ZIP_DEFLATED,
                         compresslevel=6) as archive:
        for item in sorted(package.rglob("*")):
            if item.is_file():
                archive.write(item, (Path(name) / item.relative_to(package)).as_posix())
    with tempfile.TemporaryDirectory(prefix="vp3-audio-roundtrip-") as temporary:
        extracted = Path(temporary)
        with zipfile.ZipFile(archive_path) as archive:
            if archive.testzip() is not None:
                raise ValueError("Release ZIP failed CRC verification")
            for info in archive.infolist():
                safe_child(extracted, info.filename)
            archive.extractall(extracted)
        roundtrip = extracted / name
        validator.validate_package(roundtrip)
        if inventory(package) != inventory(roundtrip):
            raise ValueError("Release ZIP changed payload bytes")
        if sys.platform == "win32":
            subprocess.run([str(roundtrip / "VP3AudioFlash.exe"), "--verify-only"],
                           cwd=roundtrip, check=True, timeout=90)
            subprocess.run([str(roundtrip / "VP3AudioFlash.exe"), "--verify-runtime"],
                           cwd=roundtrip, check=True, timeout=90)
            subprocess.run([str(roundtrip / "VP3AudioBench.exe"), "--self-test"],
                           cwd=roundtrip, check=True, timeout=90)
    print(json.dumps({"archive": str(archive_path), **digest(archive_path),
                      "physical_acceptance": "unverified"}, indent=2))
    return archive_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    firmware = commands.add_parser("firmware-evidence")
    firmware.add_argument("--build-dir", type=Path, required=True)
    firmware.add_argument("--output", type=Path, required=True)
    package = commands.add_parser("assemble")
    package.add_argument("--firmware-dir", type=Path, required=True)
    package.add_argument("--windows-dir", type=Path, required=True)
    package.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "firmware-evidence":
        firmware_evidence(args.build_dir.resolve(), args.output.resolve())
    else:
        assemble(args.firmware_dir.resolve(), args.windows_dir.resolve(), args.output.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
