"""Stage verified SQLite for Windows builds and Linux CI. Never change system Python."""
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
SOURCE_URL = "https://www.sqlite.org/2026/sqlite-amalgamation-3550000.zip"
SOURCE_SHA3 = "d1ae05ff834bde94ce8d795034d3727ea12fae09711b96703539ba580b824214"


def verify_archive(blob: bytes) -> bytes:
    if hashlib.sha3_256(blob).hexdigest() != ARCHIVE_SHA3:
        raise ValueError("SQLite distribution checksum mismatch")
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        dll = package.read("sqlite3.dll")
    if hashlib.sha256(dll).hexdigest() != DLL_SHA256:
        raise ValueError("SQLite runtime checksum mismatch")
    return dll


def prepare_linux() -> None:
    """Use the job's private SQLite for stdlib sqlite3, including child processes."""
    import sqlite3

    if sqlite3.sqlite_version == VERSION:
        print("Using SQLite", VERSION)
        return
    if not os.environ.get("GITHUB_ENV"):
        raise SystemExit("Linux recovery setup is for GitHub Actions only.")
    with urllib.request.urlopen(SOURCE_URL, timeout=60) as stream:
        blob = stream.read(4 * 1024 * 1024)
    if hashlib.sha3_256(blob).hexdigest() != SOURCE_SHA3:
        raise ValueError("SQLite source distribution checksum mismatch")
    folder = Path(tempfile.mkdtemp(prefix="hs7-sqlite-"))
    with zipfile.ZipFile(io.BytesIO(blob)) as package:
        (folder / "sqlite3.c").write_bytes(package.read("sqlite-amalgamation-3550000/sqlite3.c"))
    subprocess.run([
        "cc", "-shared", "-fPIC", "-DSQLITE_ENABLE_FTS5", "-DSQLITE_ENABLE_RTREE",
        "-Wl,-soname,libsqlite3.so.0", "sqlite3.c", "-o", "libsqlite3.so.0", "-lm", "-ldl", "-pthread",
    ], cwd=folder, check=True)
    search = os.pathsep.join(filter(None, (str(folder), os.environ.get("LD_LIBRARY_PATH"))))
    subprocess.run([sys.executable, "-I", "-c",
                    "import sqlite3,sys;print(sqlite3.sqlite_version);sys.exit(sqlite3.sqlite_version!=%r)" % VERSION],
                   env={**os.environ, "LD_LIBRARY_PATH": search}, check=True)
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as output:
        print("LD_LIBRARY_PATH=" + search, file=output)


def main() -> None:
    if sys.platform == "linux":
        prepare_linux()
        return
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
            # Console scripts installed with python -m pip must use the same private runtime.
            print(folder / "Scripts", file=output)
            print(folder, file=output)


if __name__ == "__main__":
    main()
