"""Explicit same-owner process supervision. No installation, enrollment or key creation."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import time
import uuid

from desktop.bootstrap import prepare_data_directory
from desktop.inventory import InventoryError, _inspect_entry, _json, _owned
from desktop.single_instance import SingleInstance

BUSY, BLOCKED, RESTART, LOCKED, EXHAUSTED = 23, 25, 26, 27, 28
REQUEST_LIMIT, REQUEST_WINDOW_SECONDS = 5, 300
TICKET = "HOMESERVER_SUPERVISED_ATTEMPT"
UNLOCK = "Sign in as the original Windows owner and unlock the existing local key store."
REVIEW = "Check the original installation, storage and recovery records in the local launcher."


class OwnerLocked(Exception):
    pass


def _file(path: Path):
    info = _inspect_entry(path)
    if not info or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not _owned(path):
        raise InventoryError(REVIEW)
    return info


def _identity(state: dict, *, worker: bool = False) -> str:
    from app.config import settings
    from app.services import owner_secret
    from app.services.runtime_build import runtime_build_id

    root = Path(state["data_dir"])
    pin = Path(state["pin"])
    _file(pin)
    expected = {"path": str(root), "volume": state["volume"], "directory_id": state["directory_id"]}
    if root != settings.data_dir or _json(pin) != expected:
        raise InventoryError(REVIEW)
    _file(settings.bootstrap_state_path)
    if any(_json(settings.bootstrap_state_path).get(k) != state[k] for k in ("data_dir", "volume", "directory_id")):
        raise InventoryError(REVIEW)
    try:
        info = _file(settings.owner_secret_path)
        if not 40 <= info.st_size <= 65536:
            raise OwnerLocked
        envelope = settings.owner_secret_path.read_bytes()
        if worker:
            # Only the child opens the protected store. No keys go to the
            # supervisor, environment, command line, receipts or log.
            owner_secret.require_existing_owner_secret(envelope)
    except (InventoryError, OSError, ValueError) as exc:
        raise OwnerLocked from exc
    db = _file(settings.db_path)
    if not db.st_size or not db.st_ino or db.st_dev != state["volume"]:
        raise InventoryError(REVIEW)
    from app.services.restore_runtime import ACTIVE, COMMIT, REPORT, RESTRICTED

    for name in (ACTIVE, REPORT, RESTRICTED, "pending", ".pending-before-stage"):
        if _inspect_entry(settings.restore_dir / name) is not None:
            raise InventoryError(REVIEW)
    commit = settings.restore_dir / COMMIT
    if _inspect_entry(commit) is not None:
        _file(commit)
        record = _json(commit)
        if record.get("status") != "applied" or not re.fullmatch("[0-9a-f]{32}", str(record.get("operation_id"))):
            raise InventoryError(REVIEW)
    else:
        record = None
    report = _json(settings.restore_dir / "restore-result.json")
    if report.get("status") == "applied" and report != record:
        raise InventoryError(REVIEW)
    target = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve(strict=True)
    value = [expected, str(target), runtime_build_id(), db.st_ino, record, hashlib.sha256(envelope).hexdigest()]
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _status(root: Path, state: str, attempt: str, failures: int, reason: str = "") -> None:
    from app.services.restore_io import write_json

    write_json(root / "runtime" / "supervision.json", {
        "state": state, "attempt": attempt, "supervisor_pid": os.getpid(), "failures": failures,
        "updated_at": time.time(), "reason": reason, "boot_certified": False,
    })


def check_attempt(state: dict, ticket: str, *, records: bool = False) -> None:
    from app.config import settings
    from app.services import schema_readiness
    from app.services.restore_io import owns_runtime, write_json

    attempt, _, expected = ticket.partition(".")
    receipt = _json(settings.runtime_dir / "supervision.json")
    if (not re.fullmatch("[0-9a-f]{32}", attempt) or receipt.get("attempt") != attempt
            or receipt.get("state") != "starting" or _identity(state, worker=True) != expected):
        raise InventoryError(REVIEW)
    if not records:
        return
    # Called inside the serving lease, before any job/bridge starts. Read
    # through SQLite so uncheckpointed committed WAL transactions are visible.
    if not owns_runtime():
        raise InventoryError(REVIEW)
    with closing(sqlite3.connect(settings.db_path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        if not schema_readiness.verify_schema(db)["ready"] or db.execute("PRAGMA foreign_key_check").fetchone():
            raise InventoryError(REVIEW)
        db.execute("SELECT id, content FROM agent_memory ORDER BY id DESC LIMIT 1").fetchone()
    write_json(settings.runtime_dir / "supervised-writer.json", {
        "attempt": attempt, "writer_pid": os.getpid(), "owner_key": "available",
        "records_checked_at": time.time(), "restore_and_schema_checked": True,
    })


def record_requested_exit(ticket: str, command: str) -> None:
    """A deliberate request must match the writer that completed shutdown."""
    from app.config import settings
    from app.services.restore_io import write_json

    path = settings.runtime_dir / "supervised-writer.json"
    writer = _json(path)
    if (writer.get("attempt") != ticket.partition(".")[0] or writer.get("writer_pid") != os.getpid()
            or command not in ("restart", "shutdown")):
        raise InventoryError(REVIEW)
    write_json(path, {**writer, "requested_exit": command, "stopped_at": time.time()})


def _requested_exit(root: Path, attempt: str, code: int) -> bool:
    # Windows can terminate a process with exit code zero. Never infer an
    # owner's intention from that code or a previous attempt's receipt.
    if code not in (0, RESTART):
        return False
    writer = _json(root / "runtime" / "supervised-writer.json")
    return (writer.get("attempt") == attempt
            and writer.get("requested_exit") == ("shutdown" if code == 0 else "restart"))


def _launch(ticket: str) -> int:
    command = [sys.executable]
    if not getattr(sys, "frozen", False):
        command += ["-B", str(Path(__file__).with_name("launcher.py").resolve())]
    env = dict(os.environ, **{TICKET: ticket})
    # Same PyInstaller onefile archive. Parent stays alive for the lifetime
    # of the child and owns the unpacked runtime.
    env.pop("PYINSTALLER_RESET_ENVIRONMENT", None)
    with subprocess.Popen([*command, "--supervised-worker", "--headless"], env=env, close_fds=True) as child:
        return child.wait()


def supervise() -> int:
    state = prepare_data_directory(allow_new=False)
    root = Path(state["data_dir"])
    if _inspect_entry(Path(state["pin"])) is None or not _json(root / "runtime" / "bootstrap-state.json"):
        return BLOCKED
    monitor = SingleInstance(root, supervisor=True)
    if not monitor.acquire():
        return BUSY
    expected = None
    failures = 0
    requests: list[float] = []
    attempt = ""
    try:
        while True:
            current = _identity(prepare_data_directory(allow_new=False))
            if expected is not None and current != expected:
                raise InventoryError(REVIEW)
            expected = current
            attempt = uuid.uuid4().hex
            _status(root, "starting", attempt, failures)
            started = time.monotonic()
            code = _launch(attempt + "." + expected)
            requested = _requested_exit(root, attempt, code)
            if (code == 0 and requested) or code in (BUSY, BLOCKED, LOCKED):
                reason = UNLOCK if code == LOCKED else REVIEW if code == BLOCKED else ""
                _status(root, {0: "stopped", BUSY: "already_running", BLOCKED: "review",
                               LOCKED: "locked"}[code], attempt, failures, reason)
                return code
            now = time.monotonic()
            if now - started >= 300:
                failures = 0
            if requested:
                requests = [when for when in requests if now - when < REQUEST_WINDOW_SECONDS]
                if len(requests) >= REQUEST_LIMIT:
                    _status(root, "stopped_after_restart_loop", attempt, failures, REVIEW)
                    return EXHAUSTED
                requests.append(now)
                _status(root, "restarting", attempt, failures)
                continue
            failures += 1
            if failures >= 3:
                _status(root, "stopped_after_failures", attempt, failures, REVIEW)
                return EXHAUSTED
            _status(root, "crashed", attempt, failures)
            time.sleep(failures)
    except OwnerLocked:
        _status(root, "locked", attempt, failures, UNLOCK)
        return LOCKED
    except (InventoryError, OSError, ValueError):
        _status(root, "review", attempt, failures, REVIEW)
        return BLOCKED
    finally:
        monitor.release()
