"""Revision 7 private saves. This store is independent of app and main-DB replacement.

A local witness serializes the operation and records the current authority and
confirmed head. Each member persists the *whole* immutable value and then its
receipt. An unfinished attempt cannot advance the head. No member is promoted
to writer on loss of the witness. Protected enrollment requires fresh independent disk
evidence. Rehearsals and site-loss simulation cannot produce a protected receipt.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from contextlib import closing, contextmanager, ExitStack
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAX_ITEM = 48 * 1024 * 1024
MAX_RECORDS = 10000
MAX_RECEIPTS = 20000
LEVELS = {"local": 1, "protected": 2, "maximum": 3}
KINDS = {"turn", "knowledge", "memory", "checkpoint", "preference", "pose", "fit",
         "recording", "purchase", "export", "animation", "project"}
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}")
_DENIED = re.compile(r"secret|credential|token|password|authorization|reaction|biometric|"
                     r"facial|blendshape|framebuffer|pendingcommand|sessionkey|privatekey|"
                     r"rawframe|rawsample|cameraframe|unlock|bearer|grant", re.I)


class Refused(ValueError):
    """No data is returned on a conflict, revoked read or insufficient proof."""


class Unavailable(RuntimeError):
    """Preserve the original. No alternate writer or weaker level is selected."""


class PendingSave(Unavailable):
    """The witness has an unfinished save. No snapshot has been taken."""


def _json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode()


def _identifier(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise Refused("invalid_identifier")
    return value


def _number(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise Refused("invalid_revision")
    return value


def _validate(value, depth=0):
    if depth > 12:
        raise Refused("record_too_deep")
    if type(value) is dict:
        for k, v in value.items():
            if not isinstance(k, str) or _DENIED.search(re.sub('[^a-zA-Z]', '', k)):
                raise Refused("private_field_denied")
            _validate(v, depth+1)
    elif type(value) is list:
        for v in value:
            _validate(v, depth+1)
    elif value is not None and type(value) not in (str, int, float, bool):
        raise Refused("invalid_field")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _subject(req):
    """Keep an edit in the same thread, pose and rig or approved fit."""
    fields = {"turn": ("thread", "turn"), "pose": ("rig", "pose"), "fit": ("fit",)}
    return _digest(_json([req["kind"], req["profile"], req["record"],
                          [req["data"].get(f) for f in fields.get(req["kind"], ())]]))


def _safe(path: Path, *, directory: bool):
    if not path.is_absolute() or '..' in path.parts:
        raise Refused("dedicated_absolute_path_required")
    for entry in (*reversed(path.parents), path):
        st = entry.lstat()
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise Unavailable("redirected_storage")
    if directory:
        if not stat.S_ISDIR(st.st_mode) or path.parent == path:
            raise Unavailable("invalid_directory")
    elif not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise Unavailable("invalid_file")
    return [st.st_dev, st.st_ino]


def _database(root: Path) -> Path:
    return root / "private-r7.sqlite3"


@contextmanager
def _open(root: Path, *, create=False, write=False, recover=False):
    _safe(root, directory=True)
    path = _database(root)
    if create:
        if any(root.iterdir()):
            raise Refused("requires_empty_location")
        with path.open("xb"):
            pass
        path.chmod(0o600)
    identity = _safe(path, directory=False)
    journal = False
    for suffix in ("-journal", "-wal", "-shm"):
        side = path.with_name(path.name + suffix)
        try:
            _safe(side, directory=False)
        except FileNotFoundError:
            continue
        if suffix != "-journal":
            raise Unavailable("unexpected_journal")
        journal = True
    # SQLite itself determines if an interrupted transaction needs rollback.
    # Never remove a journal. Offline readers and supplied kits stay read-only.
    live_recovery = recover and journal
    uri = path.as_uri() + ("?mode=rw" if create or write or live_recovery else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=2, isolation_level=None)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise Unavailable("unexpected_journal_mode")
        if write or create or live_recovery:
            db.execute("PRAGMA synchronous=EXTRA")
            if db.execute("PRAGMA synchronous").fetchone() != (3,):
                raise Unavailable("durability_unknown")
        if live_recovery and not write:
            db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN IMMEDIATE" if write or create else "BEGIN")
        if create:
            db.execute("CREATE TABLE sealed(slot TEXT PRIMARY KEY, ciphertext BLOB NOT NULL) WITHOUT ROWID")
        elif db.execute("SELECT 1 FROM sqlite_schema WHERE type IN ('view','trigger') LIMIT 1").fetchone():
            raise Unavailable("unexpected_schema")
        yield db
        if identity != _safe(path, directory=False):
            raise Unavailable("storage_changed")
        db.commit()


def _boundary(name, member):
    """Fault injection seam used exclusively with disposable test stores."""


def _budget(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise PendingSave("verification_budget_exhausted")


def unfinished(state):
    return bool(state["intent"] or state.get("confirmation_due"))


class PrivateStore:
    def __init__(self, control: Path, owner: str, key: bytes):
        if not isinstance(key, bytes) or len(key) != 32:
            raise Refused("independent_key_required")
        self.control = Path(control)
        self.owner = _identifier(owner)
        self._box = AESGCM(key)

    def _seal(self, slot: str, raw: bytes) -> bytes:
        nonce = os.urandom(12)
        return nonce + self._box.encrypt(nonce, raw, _json(["private-r7", self.owner, slot]))

    def _unseal(self, slot: str, value: bytes) -> bytes:
        try:
            return self._box.decrypt(value[:12], value[12:], _json(["private-r7", self.owner, slot]))
        except (InvalidTag, ValueError, TypeError) as exc:
            raise Unavailable("unlock_or_integrity_failed") from exc

    def _get(self, db, slot):
        row = db.execute("SELECT ciphertext FROM sealed WHERE slot=?", (slot,)).fetchone()
        if row is None:
            raise Unavailable("incomplete_generation")
        return self._unseal(slot, row[0])

    def _put(self, db, slot, raw, *, mutable=False):
        if not mutable and db.execute("SELECT 1 FROM sealed WHERE slot=?", (slot,)).fetchone():
            if self._get(db, slot) != raw:
                raise Refused("operation_conflict")
            return
        db.execute("INSERT OR REPLACE INTO sealed VALUES(?,?)", (slot, self._seal(slot, raw)))

    def initialize(self, members: list[Path], *, level="local", rehearsal=False):
        """One-time explicit enrollment of empty destinations. Never repairs a missing copy."""
        if level not in LEVELS or len(members) != LEVELS[level] or type(rehearsal) is not bool:
            raise Refused("wrong_destination_count")
        if level == "maximum" and not rehearsal:
            raise Refused("physical_qualification_required")
        roots = [self.control, *map(Path, members)]
        locations = [_safe(path, directory=True) for path in roots]
        if any(a != b and (roots[a].is_relative_to(roots[b]) or locations[a] == locations[b])
               for a in range(len(roots)) for b in range(len(roots))):
            raise Refused("overlapping_destinations")
        if any(any(path.iterdir()) for path in roots):
            raise Refused("requires_empty_location")
        state = dict(vault=uuid.uuid4().hex, level=level, rehearsal=rehearsal, owner=self.owner,
                     control=locations[0], members=[], generation=1, permission=1, sequence=0,
                     latest={}, receipts={}, abandoned=[], intent=None, head="0"*64, revoked=[], paused=False)
        if level == "protected" and not rehearsal:
            from . import protected_disks_r7 as disks
            bindings = disks.bind(self.control, roots[1:])
            state["disk"] = bindings[0]
        for index, root in enumerate(roots[1:]):
            marker = {"vault": state["vault"], "id": uuid.uuid4().hex, "index": index}
            with _open(root, create=True) as db:
                self._put(db, "member", _json(marker))
                self._put(db, "cursor", _json([0, state["head"], None]))
            state["members"].append(dict(path=str(root), identity=locations[index+1], marker=marker,
                                         file_id=_safe(_database(root), directory=False)))
            if "disk" in state:
                state["members"][-1]["disk"] = bindings[index+1]
                disks.flush(state["members"][-1])
        with _open(self.control, create=True) as db:
            state["witness_file"] = _safe(_database(self.control), directory=False)
            self._put(db, "witness", _json(state))
        return self.status()

    def _state(self, db):
        state = json.loads(self._get(db, "witness"))
        if (state["owner"] != self.owner or state["control"] != _safe(self.control, directory=True)
                or state["witness_file"] != _safe(_database(self.control), directory=False)) :
            raise Unavailable("authority_location_changed")
        if len(state["members"]) != LEVELS[state["level"]]:
            raise Unavailable("incomplete_configuration")
        if state["level"] != "local" and state["rehearsal"] is not True:
            from . import protected_disks_r7 as disks
            pins = [state.get("disk"), *(m.get("disk") for m in state["members"])]
            if (state["level"] != "protected" or state["rehearsal"] is not False or
                    not all(type(pin) is dict and pin.get("device") and pin.get("volume") for pin in pins)
                    or len({pin["device"] for pin in pins}) != 3
                    or len({pin["volume"] for pin in pins}) != 3):
                raise Unavailable("qualification_required")
            disks.check_mount(self.control, state["disk"])
        return state

    @contextmanager
    def _member(self, member, *, write=False):
        root = Path(member["path"])
        # A missing drive permits a verified survivor read. A present
        # drive with a contradictory identity must instead stop recovery.
        if (_safe(root, directory=True) != member["identity"]
                or _safe(_database(root), directory=False) != member["file_id"]):
            raise Unavailable("destination_changed")
        if "disk" in member:
            from . import protected_disks_r7 as disks
            disks.check_mount(root, member["disk"])
        with _open(root, write=write, recover=True) as db:
            if self._get(db, "member") != _json(member["marker"]):
                raise Unavailable("wrong_member")
            yield db
        if "disk" in member:
            disks.check_mount(root, member["disk"])

    def _verified(self, db, receipt):
        op = receipt.get("slot", receipt["operation"])
        if self._get(db, "receipt/" + op) != _json(receipt):
            raise Unavailable("receipt_mismatch")
        raw = self._get(db, "value/" + op)
        if _digest(raw) != receipt["digest"]:
            raise Unavailable("content_mismatch")
        return raw

    def _check_cursor(self, db, state):
        sequence, head, operation = json.loads(self._get(db, "cursor"))
        if (sequence, head) == (state["sequence"], state["head"]):
            return
        # A partial attempt may have reached a member before the witness.
        # Only the previous confirmed view is eligible during reconciliation.
        if (sequence == state["sequence"]+1 and isinstance(operation,str) and
                (operation == (state["intent"] or {}).get("operation") or operation in state["abandoned"]
                 or operation in state.get("held", {}))):
            return
        raise Unavailable("stale_witness_or_member")

    def _healthy(self, state, deadline=None):
        for member in state["members"]:
            with self._member(member) as db:
                self._check_cursor(db, state)
                for receipt in state["latest"].values():
                    _budget(deadline)
                    self._verified(db, receipt)

    def status(self):
        with _open(self.control, recover=True) as db:
            state = self._state(db)
            healthy = True
            try:
                self._healthy(state)
            except (Unavailable, sqlite3.Error, OSError):
                healthy = False
            return {k:state[k] for k in ("generation","permission","head","sequence","level","rehearsal")} | {
                "write_available": healthy and not unfinished(state) and not state["paused"],
                "pending": bool(unfinished(state) or state.get("held")),
                "read_only": not healthy or state["paused"] or bool(state.get("confirmation_due")),
                "zero_loss_certified": False, "backup_age_seconds": None,
            }

    def _authorize(self, state, request):
        if state.get("recovery"):
            raise Unavailable("recovery_in_progress")
        if state["paused"]:
            raise Refused("writes_paused")
        if request["generation"] != state["generation"] or request["permission"] != state["permission"]:
            raise Refused("stale_authority")
        if request["profile"] in state["revoked"]:
            raise Refused("revoked_profile")

    def save(self, *, operation: str, record: str, kind: str, profile: str, actor: str,
             generation: int, permission: int, prior: int, data: dict, files: dict[str, bytes] | None = None,
             delete: bool = False, expires_at: int | None = None, commit_guard=None,
             required_level: str | None = None, deadline=None):
        """Callers retain sources on every outcome except a separately verified import.

        Operation keys are never regenerated on timeout. A second attempt must
        have the same bytes, author, permission, profile and expected revision.
        """
        return self._submit(operation=operation, record=record, kind=kind, profile=profile, actor=actor,
                            generation=generation, permission=permission, prior=prior, data=data,
                            files=files, delete=delete, expires_at=expires_at, commit_guard=commit_guard,
                            required_level=required_level, deadline=deadline)

    def _submit(self, *, operation, record, kind, profile, actor, generation, permission, prior, data,
                files, delete, expires_at, commit_guard, room_binding=None, room_stage=None,
                required_level=None, deadline=None):
        # Only the local room adapter can provide a checked room request.
        # Generic saves cannot write, replace or withdraw these records.
        files = {} if files is None else files
        room = room_binding is not None
        if room and (kind != "room" or not callable(commit_guard) or expires_at is not None):
            raise Refused("invalid_room_request")
        if (type(kind) is not str or (not room and kind not in KINDS) or type(delete) is not bool or type(data) is not dict
                or type(files) is not dict or len(files) > 64 or (delete and (files or data))):
            raise Refused("invalid_content")
        if actor != self.owner:
            raise Refused("owner_only")
        if expires_at is not None and _number(expires_at) <= int(time.time()) and not delete:
            raise Refused("expired")
        if kind == "recording" and expires_at is None and not delete:
            raise Refused("recording_requires_expiry")
        _validate(data)
        if any(not isinstance(v, bytes) for v in files.values()) or sum(map(len, files.values())) > MAX_ITEM:
            raise Refused("preserve_large_original")
        req = dict(owner=self.owner, operation=_identifier(operation), record=_identifier(record),
                   kind=kind, profile=_identifier(profile), actor=actor, generation=_number(generation),
                   permission=_number(permission), prior=_number(prior), data=data, delete=delete,
                   expires_at=expires_at, files={_identifier(k):base64.b64encode(v).decode("ascii") for k,v in files.items()})
        raw = _json(req)
        if len(raw) > MAX_ITEM * 2:
            raise Refused("preserve_large_original")
        digest = _digest(raw)
        try:
            with _open(self.control, recover=True) as db:
                authority = self._state(db)
            if required_level is not None and (required_level != authority["level"] or authority["rehearsal"]):
                raise Unavailable("different_storage_level")
            if authority["level"] == "protected" and not authority["rehearsal"]:
                from . import protected_disks_r7 as disks
                self._authorize(authority, req)
                disks.verify(self.control, authority)
            _budget(deadline)
            result = self._save(req, raw, digest, commit_guard, required_level, deadline,
                                room_binding=room_binding, room_stage=room_stage)
            if result["status"] == "saved_protected":
                self._confirm_protected(req, result, deadline)
            return result
        except (OSError, sqlite3.Error, Unavailable):
            return {"status":"pending", "operation":operation, "retain_source":True,
                    "reason":"storage_or_receipt_unverified"}

    def _confirm_protected(self, req, receipt, deadline=None):
        """Reconcile even when a prior attempt committed but lost its reply.

        Never turn a cached witness receipt into a new acknowledgement by
        itself. A missing drive, in-flight change, or divergent current head
        leaves this operation pending. The next identical request can retry.
        """
        from . import protected_disks_r7 as disks
        with _open(self.control, write=True) as db:
            state = self._state(db)
            if req is not None:
                self._authorize(state, req)
            elif state["paused"] or state.get("recovery") or not state.get("confirmation_due"):
                raise Unavailable("reconcile_before_confirmation")
            if (state["level"] != "protected" or state["rehearsal"] or state["intent"]
                    or state["receipts"].get(receipt["operation"]) != receipt):
                raise Unavailable("reconcile_before_confirmation")
            due = state.get("confirmation_due")
            if due and due != {"operation":receipt["operation"], "digest":receipt["digest"]}:
                raise PendingSave("unconfirmed_commit")
            # Both drives already contain the complete immutable record,
            # links, receipt and head. Persist the post-commit owner view too.
            # It permits offline comparison after loss of the boot drive,
            # never automatic promotion or restoration of permissions.
            view = _json({k:state[k] for k in ("vault","owner","latest","revoked","head","sequence",
                                               "permission","generation","members","rehearsal")})
            if due:
                for i, member in enumerate(state["members"]):
                    with self._member(member, write=True) as target:
                        self._verified(target, receipt)
                        self._put(target, "committed-view", view, mutable=True)
                    disks.flush(member)
                    _boundary("after_flush", i)
            _boundary("before_confirmation", -1)
            for member in state["members"]:
                with self._member(member) as target:
                    if (self._get(target, "committed-view") != view or
                            json.loads(self._get(target, "cursor"))[:2] != [state["sequence"], state["head"]]):
                        raise Unavailable("commit_view_disagrees")
                    self._verified(target, receipt)
                    for item in state["latest"].values():
                        _budget(deadline)
                        self._verified(target, item)
            if due:
                state.pop("confirmation_due")
                self._put(db, "witness", _json(state), mutable=True)

    def reconcile(self):
        """Owner reconciliation can finish a committed view, never submit a staged intent."""
        from . import protected_disks_r7 as disks
        with _open(self.control, recover=True) as db:
            state = self._state(db)
            due = state.get("confirmation_due")
            if not due or state["intent"] or state["rehearsal"] or state["level"] != "protected":
                raise Refused("nothing_to_reconcile")
            receipt = state["receipts"][due["operation"]]
        disks.verify(self.control, state)
        # No grant is reissued or old session revived, including after revocation.
        self._confirm_protected(None, receipt)
        return self.status()

    def _save(self, req, raw, digest, commit_guard=None, required_level=None, deadline=None,
              *, room_binding=None, room_stage=None):
        op, name = req["operation"], req["record"]
        with _open(self.control, write=True) as db:
            state = self._state(db)
            self._authorize(state, req)
            if required_level is not None and (required_level != state["level"] or state["rehearsal"]):
                raise Unavailable("different_storage_level")
            if state.get("confirmation_due") and state["confirmation_due"]["operation"] != op:
                raise PendingSave("unconfirmed_commit")
            if op in state["abandoned"]:
                raise Refused("cancelled_operation")
            held = state.get("held", {}).get(op)
            if held:
                # The owner must provide the identical source again under the
                # current authority. Never reuse unconfirmed staged bytes.
                original = req | {"generation":held["generation"]}
                if (_digest(_json(original)) != held["digest"] or req["kind"] == "purchase"
                        or held.get("room_binding") != room_binding):
                    raise Refused("reconcile_original_operation")
            old = state["receipts"].get(op)
            if old:
                if old["digest"] != digest or old.get("room_binding") != room_binding:
                    raise Refused("operation_conflict")
                return old
            if len(state["receipts"]) + len(state["abandoned"]) >= MAX_RECEIPTS:
                raise Refused("receipt_capacity_pause")
            current = state["latest"].get(name)
            if current and current.get("expires_at") is not None and not req["delete"]:
                if (int(time.time()) >= current["expires_at"] or req["expires_at"] is None
                        or req["expires_at"] > current["expires_at"]):
                    raise Refused("expiry_extension_denied")
            if current and (current["profile"] != req["profile"] or current["kind"] != req["kind"]):
                raise Refused("scope_mismatch")
            if current and not req["delete"] and current["subject"] != _subject(req):
                raise Refused("subject_conflict")
            if (current or {}).get("deleted") or req["prior"] != (current or {}).get("revision", 0):
                raise Refused("revision_conflict")
            if not current and (req["delete"] or len(state["latest"]) >= MAX_RECORDS):
                raise Refused("no_record_or_capacity")
            pending = {"operation":op, "digest":digest}
            if room_binding is not None:
                pending["room_binding"] = room_binding
                # Bind an interrupted attempt to its exact spool enrollment.
                # A confirmed receipt instead identifies durable content so
                # a fresh authorized session can look it up after recovery.
                if room_stage is not None:
                    pending["room_stage"] = room_stage
            if state["intent"] and state["intent"] != pending:
                raise Refused("unfinished_operation")
            state["intent"] = pending
            self._put(db, "witness", _json(state), mutable=True)
        _boundary("intent", -1)
        # One outstanding operation per witness. OS transaction lock covers
        # the final authority check, staging, verification and publication.
        # A private session holds its permission lock through SQLite commit.
        with ExitStack() as lease, _open(self.control, write=True) as db:
            state = self._state(db)
            self._authorize(state, req)
            if op in state["receipts"]:
                if (digest != state["receipts"][op]["digest"]
                        or state["receipts"][op].get("room_binding") != room_binding):
                    raise Refused("operation_conflict")
                return state["receipts"][op]
            if state["intent"] != pending:
                raise Refused("stale_intent")
            self._healthy(state, deadline)
            _budget(deadline)
            receipt = dict(operation=op, owner=self.owner, profile=req["profile"], actor=req["actor"],
                           record=name, kind=req["kind"], revision=req["prior"]+1, digest=digest,
                           expires_at=req["expires_at"], deleted=req["delete"], previous=state["head"],
                           sequence=state["sequence"]+1, generation=state["generation"], permission=state["permission"],
                           level=state["level"], vault=state["vault"], members=[m["marker"]["id"] for m in state["members"]],
                           status=("rehearsal_verified" if state["rehearsal"] else
                                   "saved_protected" if state["level"] == "protected" else "saved_locally"))
            receipt["subject"] = current["subject"] if current else _subject(req)
            if room_binding is not None:
                receipt["room_binding"] = room_binding
            slot = op
            if held:
                # An immutable, unconfirmed attempt can exist on a survivor.
                # Retain it and address the newly authorized revision separately.
                slot = receipt["slot"] = op + "/" + str(state["generation"])
            receipt["head"] = _digest(_json(receipt))
            for step, payload in (("value",raw), ("receipt",_json(receipt))):
                for i, member in enumerate(state["members"]):
                    _boundary("before_"+step, i)
                    with self._member(member, write=True) as target:
                        self._check_cursor(target, state)
                        self._put(target, step+"/"+slot, payload)
                        if step == "receipt":
                            self._put(target, "cursor", _json([receipt["sequence"], receipt["head"], op]), mutable=True)
                    _boundary("after_"+step, i)
                for member in state["members"]:
                    with self._member(member) as target:
                        if self._get(target, step+"/"+slot) != payload:
                            raise Unavailable("unverified_write")
            _boundary("before_witness", -1)
            for member in state["members"]:
                with self._member(member) as target:
                    self._verified(target,receipt)
                    if json.loads(self._get(target,"cursor")) != [receipt["sequence"],receipt["head"],op]:
                        raise Unavailable("cursor_mismatch")
            if receipt["status"] == "saved_protected":
                from . import protected_disks_r7 as disks
                for member in state["members"]:
                    disks.flush(member)
            if req["expires_at"] is not None and req["expires_at"] <= int(time.time()):
                raise Refused("expired")
            _budget(deadline)
            if commit_guard is not None:
                allowed = lease.enter_context(commit_guard(
                    (state["vault"], state["generation"], state["permission"])))
                if allowed is not True:
                    # Keep the last committed view. This operation cannot be
                    # reactivated by a new session or leave other work blocked.
                    state["abandoned"].append(op)
                    state.get("held", {}).pop(op,None)
                    state["intent"] = None
                    self._put(db, "witness", _json(state), mutable=True)
                    return {"status":"pending","operation":op,"retain_source":True,
                            "reason":"authorization_changed"}
            state["sequence"], state["head"] = receipt["sequence"], receipt["head"]
            state["latest"][name] = state["receipts"][op] = receipt
            if receipt["status"] == "saved_protected":
                # Reconciliation uses exactly the R7 operation and digest.
                # Room device and staging bindings stay on the intent and
                # confirmed receipt, never in the cross-member lookup key.
                state["confirmation_due"] = {"operation": op, "digest": digest}
            state.get("held", {}).pop(op,None)
            state["intent"] = None
            self._put(db, "witness", _json(state), mutable=True)
        _boundary("after_witness", -1)
        with _open(self.control, recover=True) as db:
            witness = self._state(db)
            self._authorize(witness,req)
            if witness["receipts"].get(op) != receipt:
                raise Unavailable("witness_mismatch")
        return receipt

    def fence(self, *, generation:int, pause:bool=False, revoke:str|None=None, expected_head:str|None=None):
        """Rotate a recovery writer. Old receipts never renew an old grant."""
        with _open(self.control,write=True) as db:
            state = self._state(db)
            if state.get("recovery"):
                if (revoke is None or expected_head is not None or _number(generation)!=state["generation"]):
                    raise Refused("recovery_in_progress")
                # Withdrawal takes effect even during a rebuild. Do not resume
                # writes or let an earlier preview renew its authorization.
                state["revoked"].append(_identifier(revoke))
                state["generation"] += 1
                state["permission"] += 1
                self._put(db, "witness", _json(state), mutable=True)
                return state["generation"]
            if _number(generation) != state["generation"] or type(pause) is not bool:
                raise Refused("stale_authority")
            if expected_head is not None:
                if state["head"] != expected_head or unfinished(state):
                    raise Refused("head_changed")
                self._healthy(state)
            if revoke is not None:
                state["revoked"].append(_identifier(revoke))
                state["permission"] += 1
            if state["intent"]:
                if revoke is None and not pause:
                    raise Refused("unfinished_operation")
                state["abandoned"].append(state["intent"]["operation"])
                state["intent"] = None
            state["generation"] += 1
            state["paused"] = pause
            self._put(db, "witness", _json(state), mutable=True)
            return state["generation"]

    @staticmethod
    def _visible(state, receipt, now):
        return not (receipt["deleted"] or receipt["profile"] in state["revoked"]
                    or (receipt["expires_at"] is not None and (now is None or now >= receipt["expires_at"])))

    def _guard_view(self, state):
        if state.get("recovery", {}).get("phase") == "restricted":
            raise Unavailable("review_required")
        # Loss of one member can permit read-only use of another. A readable
        # but contradictory cursor could indicate rollback of the witness.
        # Never search for another, older view in that case.
        for member in self._readable(state):
            try:
                with self._member(member) as db:
                    self._check_cursor(db, state)
            except (OSError, sqlite3.Error):
                continue
            except Unavailable as exc:
                if str(exc) == "stale_witness_or_member":
                    raise

    @staticmethod
    def _readable(state):
        quarantine = state.get("recovery", {}).get("quarantined")
        return [m for m in state["members"] if m["marker"]["id"] != quarantine]

    def _read(self, state, receipt):
        for member in self._readable(state):
            try:
                with self._member(member) as db:
                    self._check_cursor(db,state)
                    raw = self._verified(db,receipt)
                return json.loads(raw)
            except (OSError, sqlite3.Error, Unavailable):
                continue
        raise Unavailable("no_verified_member")

    def read(self, record:str, profile:str, *, now:int|None):
        with _open(self.control, recover=True) as db:
            state = self._state(db)
            self._guard_view(state)
            item = state["latest"].get(_identifier(record))
            if (not item or item["kind"] == "room" or item["profile"] != _identifier(profile)
                    or not self._visible(state, item,now)):
                raise Refused("record_unavailable")
            if item["operation"] == state.get("confirmation_due", {}).get("operation"):
                raise PendingSave("unconfirmed_commit")
            return self._read(state, item),item

    def snapshot(self, *, now:int|None):
        """Only selected private fields leave this adapter. Never include raw authority or playback kits."""
        with _open(self.control, recover=True) as db:
            state = self._state(db)
            if unfinished(state):
                raise PendingSave("unfinished_operation")
            self._guard_view(state)
            files,expiry = {},{}
            for name, item in state["latest"].items():
                if not self._visible(state,item,now) or item["kind"] == "purchase":
                    continue
                value = self._read(state,item)
                blobs = value.pop("files")
                payload = {"receipt":item, "record":value, "links":sorted(blobs)}
                group = {"records/"+name+".json":_json(payload)}
                for slot, encoded in blobs.items():
                    group[f"files/{name}/{slot}.bin"] = base64.b64decode(encoded,validate=True)
                files.update(group)
                if item["expires_at"] is not None:
                    expiry.update(dict.fromkeys(group,item["expires_at"]))
            checkpoint = {"vault":state["vault"], "generation":state["generation"], "sequence":state["sequence"],
                          "permission":state["permission"], "head":state["head"],
                          "withdrawn":[r["record"] for r in state["latest"].values()
                                       if r["deleted"] or r["profile"] in state["revoked"]]}
            files["inventory.json"] = _json(checkpoint)
            return files, _digest(_json({n:_digest(v) for n,v in files.items()})), expiry

    def recovery_anchor(self) -> bytes:
        """Keep an independently trusted copy of this sealed head outside both members."""
        with _open(self.control, recover=True) as db:
            state = self._state(db)
            if unfinished(state):
                raise Unavailable("unfinished_operation")
            self._guard_view(state)
            projection = {k: state[k] for k in ("vault","owner","latest","revoked","head","sequence",
                                                 "permission","generation","members","rehearsal")}
            return self._seal("recovery", _json(projection))

    def recover_member(self, member: Path, anchor: bytes, *, trusted_sha256: str, now: int | None):
        """Isolated read only. Require the current separately retained owner checkpoint.

        This cannot infer recency from the member itself, repair an array or
        revive a writer after losing the authority store.
        """
        if _digest(anchor) != trusted_sha256:
            raise Refused("stale_checkpoint")
        proof = json.loads(self._unseal("recovery", anchor))
        result = {}
        with _open(Path(member)) as db:
            marker = json.loads(self._get(db,"member"))
            if marker not in [m["marker"] for m in proof["members"]]:
                raise Unavailable("unknown_member")
            sequence, head, _ = json.loads(self._get(db,"cursor"))
            if (sequence, head) != (proof["sequence"], proof["head"]):
                raise Unavailable("member_head_mismatch")
            for name, entry in proof["latest"].items():
                if entry["kind"] in ("purchase", "room") or not self._visible(proof,entry,now):
                    continue
                result[name] = json.loads(self._verified(db,entry))
        return result
