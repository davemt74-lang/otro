"""HomeServer R7 local owner interface for the controlled Studio 01 room.

No HTTP route, sync projection, remote grant, camera or Tracky side effect.
A trusted owner controller supplies the *current* local permission predicate.
Its predicate must be side-effect free. Invalidate sessions with close() or
reset() before changing local identity. Durable revocation uses store.fence().
"""
from __future__ import annotations

import base64
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import json
import re
import threading
import time

from . import private_store as storage
from .private_access_r7 import PURPOSE, Scope
from .private_store import Refused, Unavailable
from .room_layout_r7 import STUDIO01_SHA256, studio_layout, validate_layout
from . import room_edits_r7 as edits

_ACTIONS = frozenset({"room.read", "room.save", "room.delete"})
_SCHEMA = "vp3.studio01.room.v1"
_MAX_HISTORY = 64  # Never prune silently. Keep the whole approved chain recoverable.
_MAX_MANIFEST = 1024 * 1024


def _check(condition, code="room_unavailable"):
    if not condition:
        raise Refused(code)


def _hash(value):
    return storage._digest(storage._json(value))


def _id(value):
    _check(type(value) is str)
    return storage._identifier(value)


def _parent(head):
    _check(head is None or (type(head) is str and re.fullmatch("[0-9a-f]{64}", head)),
           "invalid_room_parent")
    return head


def _writer(state):
    return state["vault"], state["generation"], state["permission"]


def _identity(scope, site):
    return dict(owner=scope.account, profile=scope.profile, person=scope.person,
                site=site, room=scope.record)


def _operation(operation):
    return "roomop_" + _hash([_SCHEMA, _id(operation)])


def _notes(value, layout):
    _check(type(value) is dict and len(value) <= len(layout["objects"]), "invalid_room_notes")
    for name, text in value.items():
        _check(type(name) is str and name in layout["objects"] and type(text) is str
               and len(text) <= 1000 and text.isprintable(), "invalid_room_notes")
    return dict(value)


def _review_snapshot(state, access, history, *, as_saved=None):
    refs = []
    device = access.scope.device if as_saved is None else as_saved["room_binding"]["device"]
    authority = state if as_saved is None else as_saved
    devices = {device}
    for row in history:
        receipt = state["receipts"][row["operation"]]
        refs.append(dict(revision=receipt["revision"], digest=receipt["head"]))
        devices.add(row["device"])
    scope = access.scope
    return dict(scope=dict(owner=scope.account, profile=scope.profile, vault=state["vault"],
                           site=access.site, room=scope.record, device=device,
                           generation=authority["generation"], permission=authority["permission"]),
                deleted=False, head=refs[-1], predecessors=refs[:-1],
                devices=sorted(devices), layoutSha256=_hash(history[-1]["layout"]))


def _validate_resolution(review, snapshot, approved, result):
    """Check the decision against the actual graph. Times cannot pick the winner."""
    _check(_json_equal(review["scope"], snapshot["scope"])
           and _json_equal(review["parent"], snapshot["head"]))
    origins = review["origins"]
    _check(type(origins) is dict and set(origins) == {"mine", "scan"})
    allowed_refs = [snapshot["head"], *snapshot["predecessors"]]
    for origin in origins.values():
        _check(any(_json_equal(origin, ref) for ref in allowed_refs))
    fields, decisions = review["fields"], review["decisions"]
    _check(type(fields) is list and 1 <= len(fields) <= 2 and type(decisions) is dict)
    edit = approved["edit"].copy()
    seen = set()
    for field in fields:
        _check(type(field) is dict and set(field) == {"id", "approved", "mine", "scan", "disputed"})
        name = field["id"]
        _check(name in ("desk.shiftUm", "desk.yawDeg") and name not in seen)
        seen.add(name)
        key = name[5:]
        for column, source in (("approved", "approved"), ("mine", "mine"), ("scan", "synthetic-scan")):
            cell = field[column]
            _check(type(cell) is dict and set(cell) == {"source", "editor", "device", "value", "timeMs"}
                   and cell["editor"] == snapshot["scope"]["owner"] and cell["source"] == source
                   and cell["device"] in snapshot["devices"]
                   and type(cell["timeMs"]) is int and 0 <= cell["timeMs"] < 2**53
                   and type(cell["value"]) is int)
            value = cell["value"]
            _check(abs(value) <= 250000 if key == "shiftUm" else value in (0, 180))
        mine, scan = field["mine"]["value"], field["scan"]["value"]
        _check(field["approved"]["value"] == edit[key] and field["disputed"] is (mine != scan)
               and not mine == scan == edit[key])
        choice = decisions.get(name)
        _check(choice in ("keep-mine", "accept-proposed"))
        edit[key] = mine if choice == "keep-mine" else scan
    _check(set(decisions) == seen and edit == result["edit"] and edit != approved["edit"])


def _json_equal(left, right):
    return storage._json(left) == storage._json(right)


@dataclass(frozen=True, eq=False)
class _Access:
    scope: Scope
    site: str
    actions: frozenset
    writer: tuple
    start: float
    deadline: float


class RoomStore:
    """Storage service for a reviewed preparation, before the general editor.

    A receipt's revision is one-based in R7. Its corresponding layout index
    starts at zero. Every latest manifest contains its complete bounded history
    and its *own* pinned asset, even after a software upgrade.
    """
    def __init__(self, store: storage.PrivateStore, *, current, clock=time.monotonic):
        _check(callable(current) and callable(clock))
        self.store = store
        self._current, self._clock = current, clock
        self._guard = threading.RLock()
        self._active = {}

    def open(self, scope, *, site, actions, owner_confirmed, seconds=300):
        _check(type(scope) is Scope and scope.role == "owner" and scope.account == self.store.owner
               and owner_confirmed is True and type(actions) is frozenset and actions
               and actions <= _ACTIONS and type(seconds) is int and 0 < seconds <= 300)
        _id(site)
        with storage._open(self.store.control, recover=True) as db:
            state = self.store._state(db)
            _check(scope.profile not in state["revoked"])
        # A writer holds _guard through SQLite commit. Never wait for it with
        # a shared read transaction open. Every use rechecks this writer.
        with self._guard:
            now = self._clock()
            access = _Access(scope, site, actions, _writer(state), now, now + seconds)
            for action in actions:
                _check(scope.allows(action, PURPOSE[action], local=True)
                       and self._current(scope, site, action) is True)
            self._active[scope.device] = access
            return access

    def close(self, access):
        with self._guard:
            if self._active.get(access.scope.device) is access:
                del self._active[access.scope.device]

    def reset(self):
        with self._guard:
            self._active.clear()

    def _allowed(self, access, action):
        with self._guard:
            if (type(access) is not _Access or action not in access.actions
                    or self._active.get(access.scope.device) is not access):
                return False
            try:
                if (access.start <= self._clock() < access.deadline
                        and self._current(access.scope, access.site, action) is True):
                    return True
            except Exception:
                pass
            self.close(access)
            return False

    @contextmanager
    def _lease(self, access, action, writer, still_valid):
        # Always take the local controller lock *after* the witness transaction.
        # A revoked final check must let R7 abandon the unpublished intent.
        with self._guard:
            try:
                valid = writer == access.writer and self._allowed(access, action) and still_valid() is True
            except Exception:
                valid = False
            yield valid

    def record(self, access):
        return "room_" + _hash(_identity(access.scope, access.site))

    def _view(self, access, action):
        _check(self._allowed(access, action))
        with storage._open(self.store.control, recover=True) as db:
            state = self.store._state(db)
            _check(_writer(state) == access.writer and access.scope.profile not in state["revoked"])
            self.store._guard_view(state)
            current = state["latest"].get(self.record(access))
            if current:
                if current["operation"] == state.get("confirmation_due", {}).get("operation"):
                    raise Unavailable("room_confirmation_pending")
                _check(current["kind"] == "room" and current["profile"] == access.scope.profile)
        # Release the shared SQLite lock before the second permission check.
        _check(self._allowed(access, action))
        return state, current

    def _decode(self, state, current, access):
        _check(current and not current["deleted"])
        value = self.store._read(state, current)
        data = value["data"]
        _check(set(value["files"]) == {"studio"} and data.get("schema") == _SCHEMA
               and data.get("scope") == _identity(access.scope, access.site)
               and data.get("base") == STUDIO01_SHA256, "incomplete_room")
        base = base64.b64decode(value["files"]["studio"], validate=True)
        history = data["history"]
        _check(len(history) == current["revision"] <= _MAX_HISTORY, "incomplete_room_history")
        head = None
        doc, inverse, parents = None, [], []
        r0 = studio_layout(base)
        for index, row in enumerate(history):
            receipt = state["receipts"].get(row["operation"])
            _check(receipt and receipt["record"] == current["record"]
                   and receipt["revision"] == index+1 and not receipt["deleted"]
                   and row["index"] == index and row["parent"] == head
                   and row["device"] == receipt["room_binding"]["device"], "room_history_mismatch")
            if "editor" in row:
                _check(index > 0 and "resolution" not in row)
                doc, computed, inverse = edits.replay(r0, doc, row["editor"], row["device"], head, parents)
                _check(_json_equal(computed, row["layout"]) and _json_equal(doc["notes"], row["notes"]),
                       "room_history_mismatch")
            else:
                _check(not index or "editor" not in history[index-1])
                validate_layout(row["layout"], base)
                doc = edits.original(row["layout"], row["notes"])
            _notes(row["notes"], row["layout"])
            if "resolution" in row:
                _check(index > 0 and row["resolution"]["state"] == "prepared")
                # Replay evidence against its original author and authority.
                # A later viewer or replacement writer cannot change either.
                original = _review_snapshot(state, access, history[:index], as_saved=receipt)
                _validate_resolution(row["resolution"], original,
                                     history[index-1]["layout"], row["layout"])
            head = receipt["head"]
            parents.append(head)
        _check(head == current["head"] and history[0]["layout"] == r0)
        return dict(base=base, layout=history[-1]["layout"], notes=history[-1]["notes"],
                    history=history, head=head, index=len(history)-1, revision=len(history),
                    document=doc, inverse=inverse, parents=parents)

    def read(self, access):
        state, current = self._view(access, "room.read")
        room = self._decode(state, current, access)
        # File verification may overlap a deletion or a change of authority.
        _, latest = self._view(access, "room.read")
        _check(current == latest, "room_view_changed")
        return room

    def review_state(self, access):
        state, current = self._view(access, "room.read")
        room = self._decode(state, current, access)
        snapshot = _review_snapshot(state, access, room["history"])
        _check(current == self._view(access, "room.read")[1], "room_view_changed")
        return snapshot

    def resolve(self, access, *, operation, review):
        """Explicit local owner decision. Never run on reconnect or on a timer."""
        _check(self._allowed(access, "room.read") and self._allowed(access, "room.save"))
        storage._validate(review)
        raw = storage._json(review)
        _check(len(raw) <= 65536)
        choice = json.loads(raw)
        _check(type(choice) is dict and set(choice) == {
            "state", "parent", "origins", "fields", "decisions", "scope", "layout"}
            and choice["state"] == "prepared" and type(choice["parent"]) is dict
            and choice["parent"].get("digest") is not None)
        return self._write(access, operation, choice["parent"]["digest"], choice.pop("layout"),
                           None, None, False, resolution=choice,
                           still_valid=lambda: self._allowed(access, "room.read"))

    def coverage(self, access, *, now):
        """Report confirmed coverage separately from present drive health."""
        state, latest = self._view(access, "room.read")
        _check(latest and not latest["deleted"])
        proof = state.get("coverage") or {}
        verified = proof.get("verified_at")
        known = (type(now) is int and verified is not None and
                 now >= verified >= proof["covered_at"] > 0)
        age = now - proof["covered_at"] if known else None
        result = dict(status=latest["status"], level=latest["level"],
                      last_verified_at=verified, age_seconds=age,
                      covered=bool(known and proof["source"] >= latest["sequence"]),
                      overdue=None if age is None else age > 300,
                      zero_loss_certified=False)
        _check(self._view(access, "room.read")[1] == latest, "room_view_changed")
        return result

    def _receipt(self, access, operation, action, binding=None):
        state, current = self._view(access, action)
        entry = state["receipts"].get(_operation(operation))
        if entry is None:
            return None
        _check(current and entry["record"] == self.record(access) and entry["kind"] == "room"
               and entry["profile"] == access.scope.profile
               and entry["room_binding"]["device"] == access.scope.device
               and (not current["deleted"] or current == entry))
        _check(binding is None or binding == entry["room_binding"], "operation_conflict")
        self.store._read(state, current)  # A witness alone cannot prove recoverable bytes.
        _, latest = self._view(access, action)
        _check(current == latest, "room_view_changed")
        return dict(operation=operation, head=entry["head"], index=entry["revision"]-1,
                    revision=entry["revision"], status=entry["status"], deleted=entry["deleted"],
                    level=entry["level"])

    def receipt(self, access, *, operation):
        result = self._receipt(access, operation, "room.read")
        _check(result is not None, "no_confirmed_room_receipt")
        return result

    def save(self, access, *, operation, parent, layout, base=None, notes=None):
        return self._write(access, operation, parent, layout, base, notes, False)

    def edit(self, access, *, operation, parent, journal):
        _check(parent is not None and type(journal) is dict and self._allowed(access, "room.read"))
        storage._validate(journal)
        raw = storage._json(journal)
        _check(len(raw) <= 65536, "oversized_room_edit")
        return self._write(access, operation, parent, None, None, None, False,
                           editor=json.loads(raw), still_valid=lambda: self._allowed(access, "room.read"))

    def delete(self, access, *, operation, parent):
        _check(parent is not None)
        return self._write(access, operation, parent, None, None, None, True)

    def _edit_binding(self, access, op, parent, request):
        return _hash([_SCHEMA, "editor-create" if parent is None else "editor-save",
                      self.record(access), access.scope.device, access.writer, op, parent, request])

    def _pending_token(self, state, access):
        """Only direct editor writes have the marker. Never infer a purpose from an op ID."""
        intent = state["intent"] or {}
        if (state.get("recovery") or state["paused"] or state.get("held")
                or set(intent) != {"operation", "digest", "room_binding"}):
            return None
        op, binding = intent["operation"], intent["room_binding"]
        current = state["latest"].get(self.record(access), {})
        if (set(binding) != {"device", "request", "editor"}
                or binding["device"] != access.scope.device or current.get("deleted")
                or op in state["receipts"] or op in state["abandoned"]
                or binding["editor"] != self._edit_binding(access, op, current.get("head"), binding["request"])):
            return None
        return _hash(["abandon-studio-edit", access.writer, state["head"], intent])

    def pending_edit(self, access):
        """Return an opaque confirmation token without exposing an unpublished journal."""
        state, _ = self._view(access, "room.read")
        _check(self._allowed(access, "room.save"))
        return self._pending_token(state, access)

    def abandon_edit(self, access, token):
        """Retire one unconfirmed operation after an explicit owner decision."""
        _check(type(token) is str and self._allowed(access, "room.read")
               and self._allowed(access, "room.save"))
        with ExitStack() as leases, storage._open(self.store.control, write=True) as db:
            state = self.store._state(db)
            _check(_writer(state) == access.writer and access.scope.profile not in state["revoked"]
                   and self._pending_token(state, access) == token)
            self.store._healthy(state)
            _check(leases.enter_context(self._lease(access, "room.save", _writer(state),
                                                    lambda: self._allowed(access, "room.read"))))
            state["abandoned"].append(state["intent"]["operation"])
            state["intent"] = None
            self.store._put(db, "witness", storage._json(state), mutable=True)
        return True

    def _discard_stage(self, scope):
        """Abandon only a matching unconfirmed attempt before discarding its source."""
        with storage._open(self.store.control, write=True) as db:
            state = self.store._state(db)
            if scope.operation in state.get("held", {}):
                raise Unavailable("reconcile_original_operation")
            intent = state["intent"] or {}
            if intent.get("room_stage") != _hash(vars(scope)):
                return
            if (state.get("recovery") or state["paused"] or intent["operation"] != scope.operation
                    or _writer(state) != (scope.vault, scope.generation, scope.permission)
                    or intent["room_binding"]["device"] != scope.device):
                raise Unavailable("room_reconciliation_required")
            self.store._healthy(state)
            state["abandoned"].append(scope.operation)
            state["intent"] = None
            self.store._put(db, "witness", storage._json(state), mutable=True)

    def _write(self, access, operation, parent, layout, base, notes, delete, *,
               still_valid=lambda: True, resolution=None, stage=None, editor=None):
        action = "room.delete" if delete else "room.save"
        state, current = self._view(access, action)
        op = _operation(operation)
        _parent(parent)
        if not delete:
            _check((parent is None) == (base is not None), "base_only_on_creation")
            if base is not None:
                _check(type(base) is bytes and storage._digest(base) == STUDIO01_SHA256, "wrong_room_base")
            # Freeze external values before checking their identity or acquiring a save slot.
            storage._validate(layout)
            storage._validate(notes)
            raw = storage._json([layout, notes])
            _check(len(raw) <= 65536, "oversized_room_edit")
            layout, notes = json.loads(raw)
        # Preserve the exact Phase 2 retry digest on all earlier operation types.
        request = [self.record(access), op, action, parent, layout, notes, STUDIO01_SHA256, resolution]
        if editor is not None:
            request.append(editor)
        binding = dict(device=access.scope.device, request=_hash(request))
        # Keep the original binding on exact retries, including legacy receipts
        # and held writes being reconciled under a replacement writer.
        previous = state["receipts"].get(op) or state.get("held", {}).get(op)
        if not previous and (state["intent"] or {}).get("operation") == op:
            previous = state["intent"]
        if previous:
            if "editor" in previous.get("room_binding", {}):
                binding["editor"] = previous["room_binding"]["editor"]
        elif (stage is None and not delete and resolution is None
              and (editor is not None or (parent is None and notes is None))):
            binding["editor"] = self._edit_binding(access, op, parent, binding["request"])
        existing = self._receipt(access, operation, action, binding)
        if existing is not None:
            return existing
        _check(not current or not current["deleted"], "room_withdrawn")
        _check((current or {}).get("head") == parent, "room_parent_conflict")
        history = []
        if current:
            prior = self._decode(state, current, access)
            history, base = prior["history"], prior["base"]
        if delete:
            data, files = {}, {}
        else:
            if editor is not None:
                _check(current)
                document, layout, _ = edits.replay(studio_layout(base), prior["document"], editor,
                                                   access.scope.device, parent, prior["parents"])
                notes = document["notes"]
            else:
                _check(not history or "editor" not in history[-1], "review_room_changes")
                validate_layout(layout, base)
            _check(history or layout == studio_layout(base), "original_layout_required")
            _check(len(history) < _MAX_HISTORY, "room_history_full")
            if notes is None:
                notes = history[-1]["notes"] if history else {}
            if resolution is not None:
                _check(history)
                _validate_resolution(resolution, _review_snapshot(state, access, history),
                                     history[-1]["layout"], layout)
            history.append(dict(index=len(history), operation=op, device=access.scope.device,
                                parent=parent, layout=layout, notes=_notes(notes, layout)))
            if resolution is not None:
                history[-1]["resolution"] = resolution
            if editor is not None:
                history[-1]["editor"] = editor
            data = dict(schema=_SCHEMA, scope=_identity(access.scope, access.site),
                        base=STUDIO01_SHA256, history=history)
            _check(len(storage._json(data)) <= _MAX_MANIFEST, "room_manifest_full")
            files = {"studio":base}
        _check(self._allowed(access, action) and still_valid() is True)
        result = self.store._submit(
            operation=op, record=self.record(access), kind="room", profile=access.scope.profile,
            actor=self.store.owner, generation=access.writer[1], permission=access.writer[2],
            prior=(current or {}).get("revision", 0), data=data, files=files, delete=delete,
            expires_at=None, room_binding=binding,
            room_stage=None if stage is None else _hash(vars(stage)),
            commit_guard=lambda writer: self._lease(access, action, writer, still_valid))
        if result["status"] == "pending":
            return dict(status="pending", operation=operation, retain_source=True)
        return self._receipt(access, operation, action, binding)
