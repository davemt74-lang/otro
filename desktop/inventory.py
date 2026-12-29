"""Read-only installation inventory. This module must never import the application.

Run with python -B -m desktop.inventory [--output NEW_FILE], or use the
packaged --inventory switch. The launcher uses the same root decision without
the slower offline evidence collection.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import sys
from contextlib import closing
from pathlib import Path
from typing import Mapping

from desktop.storage_qualification import WINDOWS_QUERY, assess_storage, volume_root


# Cold Windows providers can take more than 50 seconds even without
# concurrent work. Normal startup uses details=False and never waits for this.
OFFLINE_DISK_TIMEOUT_SECONDS = 120


class InventoryError(RuntimeError):
    """An ambiguous or unavailable installation may not start or be initialized."""


def preferred_windows_data_dir(local_app_data: str | Path | None = None) -> Path:
    if local_app_data is None:
        local_app_data = os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
    return Path(local_app_data) / "HomeServer" / "Data"


def legacy_data_dir(home: str | Path | None = None) -> Path:
    return (Path(home) if home is not None else Path.home()) / ".homeserver"


def _owned(path: Path) -> bool:
    if os.name != "nt":
        return path.stat().st_uid == os.geteuid()
    # pathlib.owner() is unavailable on Windows. Compare the directory owner
    # directly with the interactive process identity, without names or secrets.
    import ctypes as c
    from ctypes import wintypes as w

    adv = c.WinDLL("advapi32", use_last_error=True)
    kernel = c.WinDLL("kernel32", use_last_error=True)
    sid, descriptor, token = c.c_void_p(), c.c_void_p(), w.HANDLE()
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.LocalFree.argtypes = [c.c_void_p]
    adv.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, c.POINTER(w.HANDLE)]
    adv.EqualSid.argtypes = [c.c_void_p, c.c_void_p]
    # SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION
    error = adv.GetNamedSecurityInfoW(c.c_wchar_p(str(path)), 1, 1, c.byref(sid),
                                     None, None, None, c.byref(descriptor))
    if error:
        raise c.WinError(error)
    try:
        if not sid or not adv.OpenProcessToken(kernel.GetCurrentProcess(), 8, c.byref(token)):
            raise c.WinError(c.get_last_error())
        try:
            # An elevated token may create a file under its TokenOwner SID,
            # which can differ from TokenUser. Never accept arbitrary groups.
            adv.GetTokenInformation.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.POINTER(w.DWORD)]
            for kind in (1, 4):  # TokenUser, TokenOwner
                size = w.DWORD()
                adv.GetTokenInformation(token, kind, None, 0, c.byref(size))
                if not size.value:
                    raise c.WinError(c.get_last_error())
                info = c.create_string_buffer(size.value)
                if not adv.GetTokenInformation(token, kind, info, size, c.byref(size)):
                    raise c.WinError(c.get_last_error())
                if adv.EqualSid(sid, c.c_void_p.from_buffer(info)):
                    return True
            return False
        finally:
            kernel.CloseHandle(token)
    finally:
        kernel.LocalFree(descriptor)


def _inspect_entry(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise InventoryError("A data path is redirected. Verify its target before launch.")
    return info


def _json(path: Path) -> dict:
    info = _inspect_entry(path)
    if info is None:
        return {}
    if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
        raise InventoryError("Invalid installation metadata.")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise InventoryError("Invalid installation metadata.")
    return value


def _identifier(value: object, pattern: str) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _offline_evidence(path: Path) -> dict:
    database = path / "homeserver.db"
    files = {}
    for suffix in ("", "-wal", "-shm", "-journal"):
        item = Path(str(database) + suffix)
        info = _inspect_entry(item)
        if info is not None:
            if not stat.S_ISREG(info.st_mode):
                raise InventoryError("A database file is not a regular file.")
            with item.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            files[item.name] = {"bytes": info.st_size, "sha256": digest}
    result = {"database_files": files, "schema_version": None}
    # SQLite read-only connections can create or mutate shared memory. Do not
    # open a live WAL database or treat an immutable main file as the full set.
    if list(files) == ["homeserver.db"]:
        try:
            uri = database.as_uri() + "?mode=ro&immutable=1"
            with closing(sqlite3.connect(uri, uri=True)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.set_progress_handler(lambda: 1, 100_000)
                version = db.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
                result["schema_version"] = version if type(version) is int else None
        except sqlite3.Error:
            result["schema_state"] = "unavailable"
    elif files:
        result["schema_state"] = "requires isolated checkpoint review"
    try:
        report = _json(path / "restore" / "restore-result.json")
        status = report.get("status")
        result["last_restore_report"] = {
            "status": status if status in ("applied", "failed") else None,
            "applied_at": _identifier(report.get("applied_at"), r"[0-9T:Z+.\-]{10,40}"),
            "operation_id": _identifier(report.get("operation_id"), r"[0-9a-f]{32}"),
        }
    except (ValueError, OSError):
        result["last_restore_report"] = None
    # The status file can lag the durable commit. Neither record certifies a
    # recovery against an independent copy unless verification was recorded.
    result["last_committed_recovery"] = None
    result["last_verified_recovery"] = None
    try:
        commit = _json(path / "restore" / "last-commit.json")
        operation_id = _identifier(commit.get("operation_id"), r"[0-9a-f]{32}")
        if commit.get("status") == "applied" and operation_id:
            result["last_committed_recovery"] = {
                "operation_id": operation_id,
                "applied_at": _identifier(commit.get("applied_at"), r"[0-9T:Z+.\-]{10,40}"),
                "schema_version": commit.get("schema_version") if type(commit.get("schema_version")) is int else None,
                "independent_verified": commit.get("independent_verified") is True,
            }
            if commit.get("independent_verified") is True:
                result["last_verified_recovery"] = result["last_committed_recovery"]
    except (ValueError, OSError):
        result["commit_state"] = "unreadable"
    return result


def _root(path: Path, details: bool) -> dict:
    if not path.is_absolute() or ".." in path.parts or path == path.parent:
        raise InventoryError("Use an absolute, dedicated data directory.")
    # lstat each existing ancestor. Resolving first can follow a junction to
    # the wrong volume. Distinguish absence from an access error.
    ancestor = path
    for part in [*reversed(path.parents), path]:
        info = _inspect_entry(part)
        if info is None:
            ancestor = part.parent
            break
        if not stat.S_ISDIR(info.st_mode):
            raise InventoryError("A data path is not a directory.")
    metadata = ancestor.stat()
    row = {"path": str(path), "volume": metadata.st_dev, "state": "missing",
           "free_bytes": shutil.disk_usage(ancestor).free}
    if ancestor != path:
        row["existing_parent"] = str(ancestor)
        return row
    if not _owned(path):
        raise InventoryError("The current account does not own the data folder.")
    row.update(owner="current_user", directory_id=metadata.st_ino,
               state="populated" if any(path.iterdir()) else "empty")
    for name in ("runtime", "security", "restore", "knowledge", "app-data", "homeserver.db",
                 "homeserver.db-wal", "homeserver.db-shm", "homeserver.db-journal"):
        entry = _inspect_entry(path / name)
        if entry and name.startswith("homeserver.db"):
            if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1 or not _owned(path / name):
                raise InventoryError("A database file is shared or has an unverified owner.")
    state = _json(path / "runtime" / "bootstrap-state.json")
    if state and (not isinstance(state.get("data_dir"), str) or Path(state["data_dir"]) != path or
                  any(key in state and state[key] != row[key] for key in ("volume", "directory_id"))):
        raise InventoryError("The previous HomeServer launch used a different data location.")
    row["previous_startup"] = bool(state)
    if details:
        row.update(_offline_evidence(path))
    return row


def _windows_disks(*, timeout=OFFLINE_DISK_TIMEOUT_SECONDS) -> dict | None:
    """Collect local provider evidence. No administrator rights or changes."""
    if os.name != "nt":
        return None
    import ctypes

    system = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(system, len(system))
    if not 0 < length < len(system):
        return None
    shell = Path(system.value) / "WindowsPowerShell/v1.0/powershell.exe"
    try:
        # Even with -NoProfile, Windows PowerShell can populate its module
        # cache below LOCALAPPDATA. Keep all helper state out of the inspected
        # profile and limit module discovery to Windows' built-in commands.
        with tempfile.TemporaryDirectory(prefix="hs7-disk-") as work:
            env = dict(os.environ, LOCALAPPDATA=work, APPDATA=work, HOME=work,
                       USERPROFILE=work, TEMP=work, TMP=work,
                       PSModuleAnalysisCachePath=str(Path(work) / "ModuleAnalysisCache"),
                       PSModulePath=str(shell.parent / "Modules"))
            # The optional protected writer has a shorter deadline than the offline report.
            response = subprocess.run(
                [str(shell), "-NoProfile", "-NonInteractive", "-Command", WINDOWS_QUERY],
                env=env, cwd=work, capture_output=True, timeout=min(timeout, OFFLINE_DISK_TIMEOUT_SECONDS), check=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            result = json.loads(response.stdout)
            if isinstance(result, dict) and all(isinstance(result.get(k), list) for k in ("Disks", "Physical")):
                return result
            return None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def inspect_installation(*, platform_name: str | None = None, home: str | Path | None = None,
                         local_app_data: str | Path | None = None, environ: Mapping[str, str] | None = None,
                         details: bool = True, backup_volume: str | None = None,
                         recovery_volumes: tuple[str, ...] = ()) -> dict:
    """Inspect all candidate roots, including an explicit override, without writing."""
    env = os.environ if environ is None else environ
    windows = (platform_name or os.name) == "nt"
    profile = Path(home) if home is not None else Path.home()
    local = Path(local_app_data or env.get("LOCALAPPDATA") or profile / "AppData" / "Local")
    legacy = legacy_data_dir(profile)
    preferred = preferred_windows_data_dir(local) if windows else legacy
    override = str(env.get("HOMESERVER_DATA_DIR") or "").strip()
    explicit = Path(override).expanduser() if override else None
    candidates = {"legacy": legacy}
    if windows:
        candidates["windows_localappdata"] = preferred
    if explicit:
        candidates["explicit"] = explicit
    rows: dict[Path, dict] = {}
    blockers = []
    for label, path in candidates.items():
        if path not in rows:
            try:
                rows[path] = _root(path, details)
            except (OSError, InventoryError, ValueError) as exc:
                rows[path] = {"path": str(path), "state": "unavailable"}
                message = str(exc) if isinstance(exc, InventoryError) else type(exc).__name__
                blockers.append(f"Cannot verify {label} folder. {message}")
        rows[path].setdefault("locations", []).append(label)
    populated = [path for path, row in rows.items() if row["state"] == "populated"]
    chosen = explicit or (populated[0] if populated else preferred)
    if len(populated) > 1 or (populated and chosen not in populated):
        blockers.append("Conflicting data folders. Confirm which installation owns the data before starting.")
    # A deliberately provisioned, non-mounted explicit directory is valid
    # for a fresh install. Never treat an empty mount or known root as new.
    empty = [path for path, row in rows.items() if row["state"] == "empty"]
    if not populated and empty:
        if (empty != [explicit] or explicit in (legacy, preferred) or explicit.is_mount() or
                rows[explicit]["volume"] != explicit.parent.stat().st_dev):
            blockers.append("The data folder is empty. Verify the expected drive and installation before starting.")
    if not populated and rows[chosen]["state"] == "missing":
        base = chosen.parent if explicit or not windows else local
        if not base.is_dir():
            blockers.append("The expected data location or drive is missing.")
    # The external pin survives removal or replacement of the entire data root.
    # Explicit locations are distinct from the profile's default installation.
    key = "default"
    if explicit and explicit not in (legacy, preferred):
        key = hashlib.sha256(os.fsencode(os.path.normcase(str(explicit)))).hexdigest()[:24]
    pin = (local / "HomeServer" if windows else profile) / f".homeserver-root-{key}.json"
    try:
        if pin.is_relative_to(chosen):
            blockers.append("The data folder must be separate from the installation identity.")
        if _inspect_entry(pin.parent) is not None:
            if key == "default" and not explicit and not populated:
                if any(pin.parent.glob(".homeserver-root-*.json")):
                    blockers.append("An existing installation is missing. Verify the saved data location.")
            if key != "default" and _inspect_entry(pin.with_name(".homeserver-root-default.json")) is not None:
                blockers.append("A default installation is already recorded. Verify its data location.")
        previous = _json(pin)
        if _inspect_entry(pin) is not None:
            if (not _owned(pin) or previous.get("path") is None or Path(previous["path"]) != chosen or
                    any(previous.get(k) != rows[chosen].get(k) for k in ("volume", "directory_id")) or
                    rows[chosen]["state"] != "populated"):
                blockers.append("The recorded installation or volume has changed. Verify the original data location.")
    except (InventoryError, OSError, TypeError, ValueError):
        blockers.append("The previous installation identity cannot be verified.")
    result = {
        "roots": list(rows.values()), "blockers": blockers,
        "data_dir": None if blockers else str(chosen),
        "mode": "explicit" if explicit else ("windows_localappdata" if windows and chosen == preferred else "legacy"),
        "decision": "review" if blockers else ("select" if populated else "initialize"),
        "pin": str(pin),
    }
    if details:
        with closing(sqlite3.connect(":memory:")) as db:
            result["sqlite"] = {"version": sqlite3.sqlite_version,
                                "source_id": db.execute("SELECT sqlite_source_id()").fetchone()[0],
                                "compile_options": [r[0] for r in db.execute("PRAGMA compile_options")]}
        topology = _windows_disks() if windows else None
        result["windows_disks"] = topology["Disks"] if topology else None
        result["windows_physical_disks"] = topology["Physical"] if topology else None
        result["storage"] = assess_storage(
            topology, result["data_dir"] if result["decision"] == "select" else None,
            backup_volume=backup_volume, recovery_volumes=recovery_volumes,
        )
        result["storage_qualification"] = "unverified"
        result["packaged"] = bool(getattr(sys, "frozen", False))
        if result["packaged"]:
            with Path(sys.executable).open("rb") as executable:
                result["package_sha256"] = hashlib.file_digest(executable, "sha256").hexdigest()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="New external report file. Defaults to standard output.")
    parser.add_argument("--backup-volume", type=volume_root, metavar="E:",
                        help="Assess a proposed backup drive without changing the current destination.")
    parser.add_argument("--recovery-volume", type=volume_root, action="append", default=[], metavar="F:",
                        help="Drive holding an owner recovery kit. Repeat per copy. No secrets are read.")
    args = parser.parse_args(argv)
    report = inspect_installation(backup_volume=args.backup_volume, recovery_volumes=tuple(args.recovery_volume))
    payload = json.dumps(report, indent=2, sort_keys=True)
    if args.output:
        destination = args.output.resolve()
        if destination == Path(report["pin"]).resolve() or any(
                destination.is_relative_to(Path(item["path"]).resolve()) for item in report["roots"]):
            parser.error("Choose a new report file outside the HomeServer data directories.")
        handle = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(payload + "\n")
    else:
        print(payload)
    return 25 if report["blockers"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
