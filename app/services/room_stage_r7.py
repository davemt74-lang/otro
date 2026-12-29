"""Encrypted, temporary room inputs. No writer intent, checkpoint or sync entry.

The trusted local caller provides a dedicated directory outside its history,
media and sync roots, a current grant check and a trusted UTC clock. It owns
the source on every outcome. A verified set is still disposable. Recheck the
grant, parent, operation and source expiry at the independent R7 save boundary.
Cancel each accepted or rejected set and sweep on startup and expiry.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
from typing import Callable
from uuid import uuid4

from ..config import settings
from . import private_store as storage
from .private_history import _blob, _install, HistoryError
from .private_store import Refused, Unavailable
from .restore_io import sync_dir

# Private media recognition still works if someone renames a staged object.
_MAGIC = b"VP3P"
_LEDGER = "room-stage-r7"
_PART = re.compile(r"[0-9a-f]{32}-[0-9]{3}\.vp3t")
_SHA = re.compile(r"[0-9a-f]{64}")
_MAX_PARTS = 256
_MAX_BYTES = 256 * 1024 * 1024
_HEADROOM = 32 * 1024 * 1024


@dataclass(frozen=True)
class StageScope:
    owner: str
    profile: str
    site: str
    device: str
    room: str
    operation: str
    generation: int
    permission: int
    parent: int
    intent: str
    vault: str

    def __post_init__(self):
        for field in (self.owner, self.profile, self.site, self.device, self.room, self.operation, self.vault):
            storage._identifier(field)
        for field in (self.generation, self.permission, self.parent):
            storage._number(field)
        if type(self.intent) is not str or not _SHA.fullmatch(self.intent):
            raise Refused("invalid_intent")


def _manifest(parts):
    if type(parts) is not dict or not 0 < len(parts) <= _MAX_PARTS:
        raise Refused("invalid_part_count")
    result = []
    for name, item in parts.items():
        storage._identifier(name)
        if (type(item) is not tuple or len(item) != 2 or type(item[0]) is not int or
                not 0 < item[0] <= storage.MAX_ITEM or type(item[1]) is not str or not _SHA.fullmatch(item[1])):
            raise Refused("invalid_part")
        result.append([name, *item])
    if (len({p[0].casefold() for p in result}) != len(result) or
            sum(p[1] for p in result) > _MAX_BYTES):
        raise Refused("invalid_part_set")
    return result


def _separate(root, other):
    other = Path(other).resolve()
    if root.is_relative_to(other) or other.is_relative_to(root):
        raise Refused("overlapping_private_staging")


class RoomStage:
    """One spool per authority. Operations share a local capacity reservation."""

    def __init__(self, store: storage.PrivateStore, root: Path, *,
                 authorize: Callable[[StageScope], bool], excluded=(), clock=time.time,
                 discard: Callable[[StageScope], None] | None = None):
        if not callable(authorize) or not callable(clock) or (discard is not None and not callable(discard)):
            raise Refused("stage_authority_required")
        self.store, self.authorize, self.clock, self._discard = store, authorize, clock, discard
        root = Path(root)
        storage._safe(root, directory=True)
        with storage._open(store.control) as db:
            state = store._state(db)
        for avoid in (store.control, settings.data_dir, Path(__file__).resolve().parents[2],
                      *(m["path"] for m in state["members"]), *excluded):
            _separate(root, avoid)
        self.root = root / "vp3-staging"
        if any(p != self.root for p in root.iterdir()):
            raise Refused("dedicated_staging_required")
        new = not self.root.exists()
        self.root.mkdir(mode=0o700, exist_ok=True)
        self._identity = storage._safe(self.root, directory=True)
        self._slot = _LEDGER + "/" + storage._digest(storage._json(self._identity))
        # This separate SQLite file contains only a sealed ledger, never room
        # content. Its writer lock cannot hold an R7 save or backup open.
        if new:
            with storage._open(self.root, create=True) as db:
                store._put(db, self._slot, storage._json({}))
            sync_dir(root)
        self._db = storage._safe(storage._database(self.root), directory=False)

    @contextmanager
    def _locked(self):
        if (self._identity != storage._safe(self.root, directory=True) or
                self._db != storage._safe(storage._database(self.root), directory=False)):
            raise Unavailable("stage_replaced")
        with storage._open(self.root, write=True) as db:
            raw = self.store._get(db, self._slot)
            active = json.loads(raw)
            yield active
            changed = storage._json(active)
            if changed != raw:
                self.store._put(db, self._slot, changed, mutable=True)

    def _now(self):
        value = self.clock()
        if type(value) not in (float, int) or not 0 < value < 2**63:
            raise Unavailable("trusted_clock_required")
        return int(value)

    def _current(self, scope, row):
        if type(scope) is not StageScope or row.get("scope") != vars(scope):
            raise Refused("stage_unavailable")
        if self.authorize(scope) is not True:
            raise Refused("stage_permission_denied")
        # Short read transaction only. No locks span a part read or write.
        with storage._open(self.store.control) as db:
            state = self.store._state(db)
            if scope.owner != self.store.owner or scope.vault != state["vault"]:
                raise Refused("wrong_authority")
            self.store._authorize(state, vars(scope))
            head = state["latest"].get(scope.room, {})
            now = self._now()
            if (head.get("revision", 0) != scope.parent or
                    (head and (head["profile"] != scope.profile or not self.store._visible(state, head, now))) or
                    scope.operation in state["receipts"] or scope.operation in state["abandoned"]):
                raise Refused("obsolete_stage")
            if not row["created"] <= now < row["expires"]:
                raise Refused("expired_stage")
            for member in state["members"]:
                with self.store._member(member) as source:
                    self.store._check_cursor(source, state)
        return state["members"]

    def _reserve(self, active, members):
        # Budget by physical device, including simultaneous operations. The
        # reservation is logical, so recheck actual free space on every write.
        total = sum(size for row in active.values() for _, size, _ in row.get("parts", ()))
        budgets = {}
        for path, factor in [(self.store.control, 0), (self.root, 4), *((Path(m["path"]), 2) for m in members)]:
            # Input, work, output and rollback. Each durable copy also needs
            # encoding and journal space. Never promote the stage to a copy.
            # A separate witness volume also needs room for its short commit.
            device = path.stat().st_dev
            budgets[device] = budgets.get(device, _HEADROOM) + factor * total
            if shutil.disk_usage(path).free < budgets[device]:
                raise Unavailable("stage_space_unavailable")

    def begin(self, scope: StageScope, parts: dict[str, tuple[int, str]], *, expires_at: int) -> str:
        """Register an ordered file inventory. Identical retries keep the original expiry."""
        if type(scope) is not StageScope:
            raise Refused("stage_scope_required")
        entries = _manifest(parts)
        digest = storage._digest(storage._json(entries))
        with self._locked() as active:
            row = dict(scope=vars(scope), created=self._now(), expires=storage._number(expires_at),
                       token=uuid4().hex, parts=entries, digest=digest)
            prior = active.get(scope.operation)
            if prior:
                if any(row[key] != prior.get(key) for key in ("scope", "parts", "expires")):
                    raise Refused("stage_conflict")
                row = prior
            members = self._current(scope, row)
            if len(active) >= 256 and prior is None:
                raise Refused("stage_capacity")
            active[scope.operation] = row
            self._reserve(active, members)
        return digest

    def _location(self, row, index):
        name = f"{row['token']}-{index:03d}.vp3t"
        return self.root / name, self._slot + "/" + row["digest"] + "/" + name

    def _part(self, row, index):
        path, slot = self._location(row, index)
        _, size, digest = row["parts"][index]
        try:
            sealed = _blob(path, size + 32)
        except (HistoryError, FileNotFoundError) as exc:
            raise Unavailable("stage_incomplete") from exc
        if not sealed.startswith(_MAGIC):
            raise Unavailable("stage_integrity")
        content = self.store._unseal(slot, sealed[4:])
        if len(content) != size or storage._digest(content) != digest:
            raise Unavailable("stage_integrity")
        return content

    def put(self, scope: StageScope, name: str, content: bytes) -> None:
        if type(scope) is not StageScope:
            raise Refused("stage_scope_required")
        storage._identifier(name)
        with self._locked() as active:
            row = active.get(scope.operation, {})
            members = self._current(scope, row)
            self._reserve(active, members)
            for index, (part, size, digest) in enumerate(row["parts"]):
                if part == name:
                    break
            else:
                raise Refused("unexpected_part")
            if type(content) is not bytes or len(content) != size or storage._digest(content) != digest:
                raise Refused("stage_content_conflict")
            path, slot = self._location(row, index)
            if not os.path.lexists(path):
                _install(path, _MAGIC + self.store._seal(slot, content))
            # Check retries against the installed bytes. Never replace a
            # corrupt part silently, even with a valid upload.
            self._part(row, index)
            self._current(scope, row)

    def _complete(self, scope, collect):
        if type(scope) is not StageScope:
            raise Refused("stage_scope_required")
        with self._locked() as active:
            row = active.get(scope.operation, {})
            members = self._current(scope, row)
            parts = row["parts"]
            if collect:
                if len(parts) > 64 or sum(p[1] for p in parts) > storage.MAX_ITEM:
                    raise Refused("room_exceeds_local_save")
                self._reserve(active, members)
            files = {}
            for index, (name, _, _) in enumerate(parts):
                content = self._part(row, index)
                self._current(scope, row)
                if collect:
                    files[name] = content
            if storage._digest(storage._json(parts)) != row["digest"]:
                raise Unavailable("stage_integrity")
            return (files, row["expires"]) if collect else row["digest"]

    def verify(self, scope: StageScope) -> str:
        """Stream the entire set without acknowledging a durable save."""
        return self._complete(scope, False)

    def collect(self, scope: StageScope) -> dict[str, bytes]:
        """For a trusted in-process commit only. No general download or transfer route."""
        return self.collect_for_commit(scope)[0]

    def collect_for_commit(self, scope: StageScope) -> tuple[dict[str, bytes], int]:
        """Return the files and the original expiry bound to this upload."""
        return self._complete(scope, True)

    @contextmanager
    def commit_window(self, scope: StageScope, *, expires_at: int):
        """Serialize local cancellation with publication, after all input I/O.

        Hold only the spool lock until the independent R7 save has returned.
        Its witness guard must use the supplied expiry check without reopening
        either database. The caller still has to check the exact parent.
        """
        if type(scope) is not StageScope:
            raise Refused("stage_scope_required")
        with self._locked() as active:
            row = active.get(scope.operation, {})
            members = self._current(scope, row)
            if row["expires"] != storage._number(expires_at):
                raise Refused("stage_conflict")
            self._reserve(active, members)
            yield lambda: row["created"] <= self._now() < row["expires"]

    def _retire(self, active, key, row, *, expired):
        # Retire a matching unfinished save before forgetting how to find it.
        # Failure leaves the ledger intact for reconciliation on a later sweep.
        if self._discard is not None and "scope" in row:
            self._discard(StageScope(**row["scope"]))
        if expired:
            del active[key]
        else:
            active[key] = {"expires": row["expires"]}

    def cancel(self, scope: StageScope, *, missing_ok=False) -> None:
        """Discard only an exact binding. Acceptance may already have advanced its parent."""
        if type(scope) is not StageScope:
            raise Refused("stage_scope_required")
        with self._locked() as active:
            row = active.get(scope.operation)
            if row and row.get("scope") == vars(scope):
                self._retire(active, scope.operation, row, expired=False)
            elif not missing_ok:
                raise Refused("stage_unavailable")
        self._reclaim()

    def sweep(self) -> None:
        """Discard expired, revoked and obsolete inputs. Never start or resume work."""
        retry = None
        with self._locked() as active:
            for key, row in list(active.items()):
                try:
                    if self._now() >= row["expires"]:
                        self._retire(active, key, row, expired=True)
                    elif "scope" in row:
                        try:
                            self._current(StageScope(**row["scope"]), row)
                        except Refused:
                            self._retire(active, key, row, expired=False)
                except (Unavailable, OSError, sqlite3.Error) as exc:
                    # A held save must not extend unrelated inputs' lifetimes.
                    retry = exc
        self._reclaim()
        if retry is not None:
            raise retry

    def _reclaim(self):
        # Sever access first. A crash here leaves only unreferenced ciphertext
        # that a later sweep can remove, even if storage is short on space.
        with self._locked() as active:
            keep = {r["token"] for r in active.values() if "scope" in r}
            for path in self.root.iterdir():
                if ((_PART.fullmatch(path.name) and path.name[:32] not in keep) or
                        re.fullmatch(r"\.[0-9a-f]{32}\.staging", path.name)):
                    storage._safe(path, directory=False)
                    path.unlink()
            sync_dir(self.root)
