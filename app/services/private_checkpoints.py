"""Owner-started private-record history. No remote control or authority promotion.

An independent owner kit is staged *before* retiring its predecessor. Preserve
the original if either volume is missing. This job exclusively owns its two
dedicated directories. It never crawls a drive or backs up arbitrary files.
"""
from __future__ import annotations

from pathlib import Path
import secrets
import shutil
import time

from .private_history import (
    HistoryError, PrivateHistory, _blob, _directory, _epoch, _install, _INDEX_LIMIT, _stat,
)
from .restore_io import move


class CheckpointJob:
    def __init__(self, history: Path, kits: Path, owner: str, unlock: bytes, *, rehearsal=False):
        self.history, self.kits = Path(history), Path(kits)
        self.owner = owner
        if type(unlock) is not bytes or len(unlock) != 32 or len(set(unlock)) < 12:
            raise HistoryError("Use an independent random recovery key.")
        self.unlock = unlock
        self.rehearsal = rehearsal
        self.identity = self._locations()
        self.current = self.kits / "owner.vp3kit"
        self.incoming = self.kits / "incoming.vp3kit"

    def _locations(self, source=None):
        roots = [self.history, self.kits]
        if source:
            roots.append(Path(source))
        if any(a.is_relative_to(b) for i,a in enumerate(roots) for j,b in enumerate(roots) if i!=j):
            raise HistoryError("Use separate private storage locations.")
        identities = tuple(_directory(p) for p in roots)
        if (len(set(identities)) != len(roots) or
                (not self.rehearsal and len({i[0] for i in identities}) != len(roots))):
            raise HistoryError("Use independent volumes for the live store, history and owner kit.")
        return identities[:2]

    def _guard(self, source=None):
        if self._locations(source) != self.identity:
            raise HistoryError("Storage identity changed. Preserve every copy.")

    def _open(self, path):
        self._guard()
        return PrivateHistory.from_kit(self.history, self.owner, _blob(path, _INDEX_LIMIT),
                                       self.unlock, rehearsal=self.rehearsal)

    def _load(self, *, initialize=False):
        self._guard()
        if initialize:
            if any(self.kits.iterdir()) or any(self.history.iterdir()):
                raise HistoryError("Initialization requires two unused locations.")
            return PrivateHistory(self.history, self.owner, {1: secrets.token_bytes(32)},
                                  rehearsal=self.rehearsal), None
        try:
            _stat(self.incoming)
        except FileNotFoundError:
            return self._open(self.current)
        # A prepared kit can advance only to an already committed catalog.
        # If publication never happened, only the previous pin can validate.
        try:
            return self._open(self.incoming)
        except HistoryError:
            return self._open(self.current)

    def _promote(self, latest):
        self._guard()
        if self._open(self.incoming)[1] != latest:
            raise HistoryError("Incomplete kit. Preserve both versions.")
        move(self.incoming, self.current, replace=True)
        history, receipt = self._open(self.current)
        if receipt != latest:
            raise HistoryError("The owner kit could not be verified.")
        return history

    def checkpoint(self, store, *, source: Path, clock=time.time, initialize=False):
        self._guard(source)
        if (store.owner != self.owner or not store.control.is_relative_to(source)
                or (store.status()["rehearsal"] and not self.rehearsal)):
            raise HistoryError("Wrong live store or owner.")
        history, previous = self._load(initialize=initialize)
        if previous and self.incoming.exists() and previous == self._open_candidate():
            history = self._promote(previous)
        covered = int(clock())
        files, head, expiry = store.snapshot(now=covered)
        if initialize:
            # Full, self-contained points. Budget for all tiers and staging
            # before the job starts. Recheck actual free space at each write.
            estimate = (sum(map(len,files.values())) + len(files)*300 + 4096) * 520
            if shutil.disk_usage(self.history).free < estimate + 64 * 1024 * 1024:
                raise HistoryError("Insufficient space for the planned retention tiers.")
        def stage(kit):
            self._guard(source)
            _install(self.incoming, kit, replace=True)
            if _blob(self.incoming, _INDEX_LIMIT) != kit:
                raise HistoryError("Recovery kit write unverified.")
        latest = history.capture(files, head, covered_at=covered, now=int(clock()), source=source,
                                 previous=previous, key_version=previous["key_version"] if previous else 1,
                                 expires_at=expiry, prepare_kit=stage, unlock=self.unlock)
        restored = self._promote(latest)
        end = int(clock())
        if not _epoch(end) or end < latest["recorded_at"]:
            raise HistoryError("Check the clock before relying on coverage.")
        restored.verify_restore(latest, latest=latest, now=end, expected=files)
        if previous and end // 3600 != previous["recorded_at"] // 3600:
            restored.consolidate(latest=latest, now=end)
        return {"age_seconds": end - covered, "overdue": end - covered > 300,
                "verified_at": end, "sequence": latest["sequence"], "protection_certified": False}

    def _open_candidate(self):
        try:
            return self._open(self.incoming)[1]
        except HistoryError:
            return None

    def review(self, *, now):
        """Read isolated data after the original machine is lost. No installation."""
        history, latest = self._load()
        return history.recover(latest, latest=latest, now=now)

    def status(self, *, now):
        history, latest = self._load()
        return history.status(latest=latest, now=now)

    def watch(self, store, *, source: Path, stop, report, clock=time.time):
        """Use a margin for copying and readback. A slow write never refreshes coverage."""
        while not stop.is_set():
            start = time.monotonic()
            result = self.checkpoint(store, source=source, clock=clock)
            report(result)
            stop.wait(max(1, 240 - (time.monotonic() - start)))
