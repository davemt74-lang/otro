"""Freeze the two VP3 bench tools and a separate, unmodified vendor flasher.

Run only on Windows/Python 3.12. No device is opened during packaging or smoke
tests. The vendor tool stays a separate process, with corresponding source.
"""
from __future__ import annotations

import argparse
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile

from build_audio_starter_package import source_identity

ROOT = Path(__file__).resolve().parents[1]
ESPTOOL_COMMIT = "1e9df296ce5e97e17fd0a178ff6b96ae222dae95"


def run(args: list[str], *, cwd: Path = ROOT, capture: bool = False) -> str:
    result = subprocess.run(
        args, cwd=cwd, check=True, timeout=900,
        text=True, encoding="utf-8", errors="replace",
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
    )
    return result.stdout or ""


def digest(path: Path) -> dict:
    with path.open("rb") as stream:
        return {"sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
                "bytes": path.stat().st_size}


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def collect_notices(destination: Path, source_dir: Path) -> dict[str, str]:
    """Preserve installed distribution notices and the Python/Tcl/Tk licenses."""
    destination.mkdir(parents=True, exist_ok=True)
    versions: dict[str, str] = {}
    for dist in sorted(metadata.distributions(), key=lambda d: d.metadata["Name"].lower()):
        name = dist.metadata["Name"]
        versions[name] = dist.version
        for item in dist.files or []:
            if not any(part.lower().startswith(("license", "copying", "notice"))
                       for part in Path(str(item)).parts):
                continue
            origin = Path(dist.locate_file(item))
            if origin.is_file():
                # Preserve the full relative suffix; some distributions have
                # several different third-party files with the same basename.
                safe_parts = [part for part in Path(str(item)).parts
                              if part not in (".", "..") and ":" not in part]
                target = destination / "python-packages" / name / Path(*safe_parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(origin, target)
    python_license = Path(sys.base_prefix) / "LICENSE.txt"
    if not python_license.is_file():
        raise RuntimeError("The Python runtime license must be included")
    shutil.copyfile(python_license, destination / "PYTHON-LICENSE.txt")
    aggregate_notice = python_license.read_text(encoding="utf-8")
    missing_separate = []
    for package in ("tcl", "tk"):
        matches = list((Path(sys.base_prefix) / "tcl").glob(f"{package}*/license.terms"))
        if matches:
            shutil.copyfile(matches[0], destination / f"{package.upper()}-LICENSE.txt")
        else:
            missing_separate.append(package)
    if missing_separate:
        # Official Windows CPython aggregates these notices into LICENSE.txt
        # (PCbuild/regen.targets); Tcl's Windows install does not require a
        # separate license.terms inside its script-library directory.
        if ("Scriptics Corporation" not in aggregate_notice
                or "The authors hereby grant permission to use, copy, modify, distribute" not in aggregate_notice):
            raise RuntimeError("The installed Python aggregate lacks Tcl/Tk redistribution terms")
        (destination / "TCL-TK-NOTICE-LOCATION.txt").write_text(
            "Complete Tcl/Tk terms are preserved in PYTHON-LICENSE.txt, as aggregated "
            "by the official Windows CPython build. Separate script-directory "
            "license files were not present for: " + ", ".join(missing_separate) + ".\n",
            encoding="utf-8")
    # pyserial's wheel omits its full BSD license; retain the official source
    # distribution and copy its notice without extracting arbitrary members.
    run([sys.executable, "-m", "pip", "download", "--no-deps",
         "--no-binary=:all:", "--dest", str(source_dir), "pyserial==3.5"])
    serial_archive = source_dir / "pyserial-3.5.tar.gz"
    with tarfile.open(serial_archive, "r:gz") as archive:
        license_member = archive.getmember("pyserial-3.5/LICENSE.txt")
        stream = archive.extractfile(license_member)
        if stream is None or license_member.size > 100_000:
            raise RuntimeError("Invalid pyserial source license")
        (destination / "PYSERIAL-LICENSE.txt").write_bytes(stream.read())
    return versions


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--esptool-source", required=True, type=Path)
    args = parser.parse_args()
    if sys.platform != "win32" or sys.version_info[:2] != (3, 12):
        parser.error("Build the Windows package on Windows with Python 3.12")
    if metadata.version("pyinstaller") != "6.11.1":
        parser.error("The package requires PyInstaller 6.11.1")
    vendor = args.esptool_source.resolve()
    if run(["git", "rev-parse", "HEAD"], cwd=vendor, capture=True).strip() != ESPTOOL_COMMIT:
        parser.error("Unexpected esptool source revision")
    if run(["git", "status", "--porcelain", "--untracked-files=all"],
           cwd=vendor, capture=True).strip():
        parser.error("Vendor esptool source has modifications")
    source_commit, source_tree = source_identity()
    # Install the exact inspected vendor source. Dependencies were installed by
    # requirements-build.txt; this step cannot resolve alternate dependencies.
    run([sys.executable, "-m", "pip", "install", "--no-deps",
         "--force-reinstall", str(vendor)])
    if metadata.version("esptool") != "4.8.1":
        parser.error("Unexpected installed esptool version")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    (output / "runtime").mkdir()
    (output / "source").mkdir()
    with tempfile.TemporaryDirectory(prefix="vp3-audio-freeze-") as temporary:
        temporary_path = Path(temporary)
        for name, entry, extra in (
            ("VP3AudioBench", ROOT / "tools/audio-starter/bench.py",
             ["--collect-submodules", "serial.tools", "--hidden-import", "serial.serialwin32"]),
            ("VP3AudioFlash", ROOT / "tools/audio-starter/flash.py",
             ["--collect-submodules", "serial.tools", "--hidden-import", "serial.serialwin32"]),
            ("esptool", vendor / "esptool.py",
             ["--collect-all", "esptool", "--copy-metadata", "esptool"]),
        ):
            build = temporary_path / name
            build.mkdir()
            run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
                 "--onefile", "--console", "--name", name,
                 "--distpath", str(output), "--workpath", str(build / "work"),
                 "--specpath", str(build), "--paths", str(ROOT / "tools/audio-starter"),
                 "--exclude-module", "pytest", "--exclude-module", "_pytest",
                 *extra, str(entry)])
        shutil.move(str(output / "esptool.exe"), str(output / "runtime/esptool.exe"))
    for name in ("VP3AudioBench.exe", "VP3AudioFlash.exe"):
        executable = output / name
        run([str(executable), "--help"], capture=True)
        result = run([str(executable), "--self-test"], capture=True)
        print(name + " self-test: " + result.strip())
        run([str(executable), "--ui-self-test"], capture=True)
    version_output = run([str(output / "runtime/esptool.exe"), "version"], capture=True)
    if version_output.strip().splitlines()[-1] != "4.8.1":
        raise RuntimeError("Frozen esptool failed its hardware-free version check")
    # This is the corresponding source, not just a URL that could disappear.
    run(["git", "archive", "--format=zip", "--prefix=esptool-4.8.1/",
         "--output", str(output / "source/esptool-4.8.1.zip"), ESPTOOL_COMMIT], cwd=vendor)
    versions = collect_notices(output / "licenses", output / "source")
    shutil.copyfile(vendor / "LICENSE", output / "licenses/ESPTOOL-LICENSE.txt")
    shutil.copyfile(Path(__file__), output / "source/build_audio_starter_windows.py")
    if source_identity() != (source_commit, source_tree):
        raise RuntimeError("Bench source changed during the Windows build")
    write_json(output / "windows-build-evidence.json", {
        "schema": "vp3.audio-starter.windows-build.v1",
        "source_commit": source_commit, "source_tree": source_tree,
        "build_run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        "python": platform.python_version(), "platform": platform.platform(),
        "pyinstaller": "6.11.1", "esptool_commit": ESPTOOL_COMMIT,
        "packages": versions,
        "smoke_tests": {"bench": "passed", "flash": "passed",
                        "bench_gui": "passed", "flash_gui": "passed",
                        "esptool_version": "4.8.1"},
        "physical_acceptance": "unverified",
        "files": {p.relative_to(output).as_posix(): digest(p)
                  for p in sorted(output.rglob("*")) if p.is_file()},
    })
    print(f"Windows tools built and smoke-tested: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
