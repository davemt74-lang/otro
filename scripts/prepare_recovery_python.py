"""Build a private Windows x64 test/build interpreter. Never change system Python."""
from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

# Published by https://www.sqlite.org/download.html. Check the distribution
# and the individual x64 DLL. No download or package installation at startup.
VERSION = "3.55.0"
URL = "https://www.sqlite.org/2026/sqlite-dll-win-x64-3550000.zip"
ARCHIVE_SHA3 = "5f7a30b2c16df8173222e9f2d32713ee894c0b8bc71e378d5880043ed3820a14"
DLL_SHA256 = "1f6993a4eb45403b6bf7145a1f08193634aea21b69b84ee8ce5ce2861e7ac94d"


def verify_archive(blob: bytes) -> bytes:
    if hashlib.sha3_256(blob).hexdigest() != ARCHIVE_SHA3:
        raise ValueError("SQLite distribution checksum mismatch")
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        dll = package.read("sqlite3.dll")
    if hashlib.sha256(dll).hexdigest() != DLL_SHA256:
        raise ValueError("SQLite runtime checksum mismatch")
    return dll


def main() -> None:
    if (os.name != "nt" or platform.machine().lower() != "amd64" or sys.maxsize <= 2**32
            or sys.version_info[:2] != (3, 12)):
        raise SystemExit("Use CPython 3.12 on Windows x64.")
    with urllib.request.urlopen(URL, timeout=60) as stream:
        dll = verify_archive(stream.read(4 * 1024 * 1024))
    # Copy from the build machine to a fresh private directory. Only the
    # copy is modified. Python locates its own extension DLLs in this tree.
    folder = Path(tempfile.mkdtemp(prefix="hs7-python-")) / "runtime"
    source = Path(sys.base_prefix)
    if folder.resolve().is_relative_to(source.resolve()):
        raise SystemExit("Choose a temporary directory outside the Python installation.")
    shutil.copytree(source, folder, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    target = folder / "DLLs" / "sqlite3.dll"
    if not target.is_file() or target.samefile(source / "DLLs" / "sqlite3.dll"):
        raise SystemExit("Private Python installation could not be verified.")
    target.write_bytes(dll)
    interpreter = folder / "python.exe"
    check = "import sqlite3,sys;print(sqlite3.sqlite_version);sys.exit(sqlite3.sqlite_version!=%r)" % VERSION
    subprocess.run([interpreter, "-I", "-c", check], check=True)
    print("Private recovery interpreter", interpreter)
    if os.environ.get("GITHUB_PATH"):
        with open(os.environ["GITHUB_PATH"], "a", encoding="utf-8") as output:
            print(folder, file=output)


if __name__ == "__main__":
    main()
