"""Local, passive R7 health observations. Never acknowledge a save or an incident.

One producer runs after supervised startup. Browsers only read its latest bounded
projection. No API request can start a scan, a database recovery or a worker.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..config import settings
from . import private_store as store, protection_r7 as protection, system_resources_r7 as resources

PERIOD = 5
LIFETIME = 15
_ERRORS = protection.UNAVAILABLE + (KeyError, TypeError, OverflowError, RecursionError)
_PHASES = {"degraded", "restricted", "remote_wait", "rebuilding", "staged", "committed", "verified"}


def _stamp(path):
    """Local invalidation only. No names, file IDs, keys or times go to the browser."""
    try:
        s = path.lstat()
    except FileNotFoundError:
        return None
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_mode


def _signature(directory):
    path = store._database(directory)
    if any(_stamp(path.with_name(path.name + s)) is not None for s in ("-journal", "-shm", "-wal")):
        raise store.Unavailable("transaction_in_progress")
    return _stamp(directory), _stamp(path)


def _authority():
    root = settings.data_dir
    store._safe(root, directory=True)
    return (str(root), _stamp(root / "security" / "private-storage-r7.key"),
            _signature(root / "private-r7" / "authority"))


def _count(value):
    if type(value) is not int or not 0 <= value < 2**53:
        raise ValueError("counter_unavailable")
    return value


def _empty(level="unknown"):
    result = dict.fromkeys(("copies", "required", "pending_count", "last_backup", "covered_at",
                            "verified_at", "restore_check_at", "verify_ms", "uncovered",
                            "missed_windows", "repair"))
    return dict(result, state="unprotected" if level == "unconfigured" else "unknown",
                level=level, save="unknown", backup="unknown", worker="unknown",
                zero_loss_certified=False)


def _checkpoint(view, state, box, now):
    """Only the live, authority-bound worker can report recoverable source time."""
    if not protection._active(box, now):
        view["worker"] = "unavailable"
        return None
    view["worker"] = "busy" if box.get("busy") or box.get("request") else "ready"
    evidence = box.get("evidence")
    coverage = state.get("coverage")
    if box.get("clock_ok") is not True or not evidence or not coverage:
        return box["seen"]
    covered, backup, verified, compared, duration = (
        _count(evidence[k]) for k in ("covered_at", "last_backup", "verified_at", "restore_check_at", "verify_ms"))
    source = _count(coverage["source"])
    if (covered == coverage["covered_at"] and covered <= backup <= compared <= verified <= box["seen"] <= now
            and source <= state["sequence"] and coverage["verified_at"] <= verified):
        view.update(covered_at=covered, last_backup=backup, verified_at=verified,
                    restore_check_at=compared, verify_ms=duration, uncovered=state["sequence"] - source,
                    missed_windows=_count(coverage["gaps"]))
    return box["seen"]


def _head(state):
    # Never convert a pre-confirmation marker or a held save into a confirmation.
    pending = set(state.get("held", {}))
    for marker in (state.get("intent"), state.get("confirmation_due")):
        if marker:
            pending.add(marker["operation"])
    if pending:
        return "pending", len(pending), None
    if not state["sequence"]:
        return "none", 0, None
    receipts = [r for r in state["latest"].values() if r["sequence"] == state["sequence"]]
    if len(receipts) != 1:
        raise store.Unavailable("incomplete_head")
    latest = receipts[0]
    expected = "saved_protected" if state["level"] == "protected" else "saved_locally"
    if (latest["status"] != expected or latest["head"] != state["head"] or
            latest["vault"] != state["vault"] or state["receipts"].get(latest["operation"]) != latest or
            store._digest(store._json({k:v for k,v in latest.items() if k != "head"})) != latest["head"]):
        raise store.Unavailable("invalid_receipt")
    return expected, 0, latest


def _matched(owner, state, member, receipt):
    # Bounded metadata only. No payload read, verification pass, or drive scan.
    with owner._member(member, observe=True) as db:
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
        if json.loads(owner._get(db, "cursor"))[:2] != [state["sequence"], state["head"]]:
            return False
        if receipt:
            slot = receipt.get("slot", receipt["operation"])
            if owner._get(db, "receipt/" + slot) != store._json(receipt):
                return False
    return True


def _storage(now):
    owner = protection._live_store()
    if owner is None:
        return _empty("unconfigured"), None, ()
    with store._open(owner.control, observe=True) as db:
        # Skip unusually large metadata instead of competing with a live save.
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 8 * 1024 * 1024)
        state = owner._state(db)
        if state["rehearsal"] or state["level"] not in ("local", "protected"):
            raise store.Unavailable("unqualified")
        box = protection._mail(owner, db, state)
    # Release the authority read transaction before approaching either disk.
    view = _empty(state["level"])
    view["required"] = store.LEVELS[state["level"]]
    view["save"], view["pending_count"], receipt = _head(state)
    seen = _checkpoint(view, state, box, now)
    active = state.get("recovery")
    repair = active or (state.get("recovery_history") or [None])[-1]
    if repair and repair["phase"] in _PHASES:
        view["repair"] = dict(phase=repair["phase"], records=len(state["latest"]))
        for k in ("copied", "essential_ms", "writes_ms", "rebuild_ms"):
            view["repair"][k] = None if repair.get(k) is None else _count(repair[k])
    view["state"] = "verification_required"
    if active:
        # The monitor owns the repair and the devices. Read its witness only.
        if active["phase"] in ("rebuilding", "staged", "committed"):
            view["state"] = "rebuilding"
        elif active["phase"] == "degraded":
            view["state"] = "degraded"
        return view, seen, ()
    if state["paused"] or view["pending_count"]:
        return view, seen, ()
    signatures = []
    matched = 0
    for member in state["members"]:
        if protection.recovery_pending():
            raise store.Unavailable("recovery")
        directory = Path(member["path"])
        signatures.append((directory, _signature(directory)))
        try:
            matched += int(_matched(owner, state, member, receipt))
        except FileNotFoundError:
            continue
    view["copies"] = matched
    if state["level"] == "local" and matched == 1:
        view["state"] = "unprotected"
    elif state["level"] == "protected" and matched < 2:
        view["state"] = "degraded" if matched == 1 else "verification_required"
    # Two readable members are never physical durability certification.
    return view, seen, tuple(signatures)


@dataclass(frozen=True)
class Observation:
    at: int
    tick: float
    binding: tuple
    members: tuple
    seen: int | None
    storage: dict
    hardware: dict


def _closed(reason="unknown"):
    return {"status":reason, "zero_loss_certified":False}


class Monitor:
    def __init__(self):
        self._latest = None
        self._sample_lock = threading.Lock()
        self._inspection = None

    def record_inspection(self, report):
        """Remember only the redacted result of an explicit owner disk inspection."""
        self._inspection = None
        code = report.get("health")
        if report.get("available") is True and code in ("attention", "no_reported_faults"):
            self._inspection = (time.monotonic(), report["checked_at"], code)

    def _resources(self, sample, now):
        result = sample.hardware.copy()
        # Historical, not continuous drive telemetry. A reboot drops this result.
        prior = self._inspection
        if prior:
            tick, checked, outcome = prior
            age = now - checked
            if 0 <= age < 300 and checked <= sample.at and abs(age - (time.monotonic()-tick)) < 2:
                result.update(drive_checked_at=checked, drive_health=outcome)
        return result

    def collect(self):
        if not self._sample_lock.acquire(blocking=False):
            return
        try:
            if protection.recovery_pending():
                self._inspection = None
                self._latest = None
                return
            tick, at = time.monotonic(), int(time.time())
            binding = _authority()
            hardware = resources.sample()
            if protection.recovery_pending():
                self._inspection = None
                self._latest = None
                return
            storage, seen, members = _storage(at)
            sample = Observation(at, tick, binding, members, seen, storage, hardware)
            self._latest = sample if self._valid(sample) else None
        except _ERRORS:
            self._latest = None
        finally:
            self._sample_lock.release()

    @staticmethod
    def _valid(sample):
        elapsed = time.monotonic() - sample.tick
        age = int(time.time()) - sample.at
        return (0 <= elapsed < LIFETIME and 0 <= age < LIFETIME and abs(age-elapsed) < 2
                and not protection.recovery_pending() and _authority() == sample.binding
                and all(_signature(path) == initial for path, initial in sample.members))

    def read(self):
        sample = self._latest
        try:
            if protection.recovery_pending():
                self._inspection = None
                self._latest = None
                return _closed("recovery")
            if sample is None:
                return _closed()
            if not self._valid(sample):
                if self._latest is sample:
                    self._latest = None
                return _closed()
            now = int(time.time())
            storage = dict(sample.storage)
            lifetime = LIFETIME
            if sample.seen is not None:
                lifetime = min(lifetime, sample.seen + protection.LIFETIME - sample.at)
            if not 0 <= now - sample.at < lifetime:
                self._latest = None
                return _closed()
            if storage["covered_at"] is not None:
                age = now - storage["covered_at"]
                storage["backup"] = "overdue" if age > 300 else "due_soon" if age >= 240 else "current"
            return dict(status="ready", checked_at=sample.at, proof_seconds=lifetime,
                        version=settings.version, resources=self._resources(sample, now), storage=storage)
        except _ERRORS:
            self._latest = None
            return _closed()

    def run(self, stop):
        while not stop.is_set():
            try:
                self.collect()
            except Exception:
                # Diagnostics must never stop the server or expose a raw exception.
                self._latest = None
            stop.wait(PERIOD)


@contextmanager
def observing(application):
    monitor, stop = Monitor(), threading.Event()
    worker = threading.Thread(target=monitor.run, args=(stop,), name="R7 health", daemon=True)
    application.state.system_health_r7 = monitor
    try:
        worker.start()
    except RuntimeError:
        application.state.system_health_r7 = None
    try:
        yield
    finally:
        application.state.system_health_r7 = None
        stop.set()
        if worker.is_alive():
            worker.join(timeout=0.25)


def read(application):
    monitor = getattr(application.state, "system_health_r7", None)
    return monitor.read() if monitor else _closed("starting")
