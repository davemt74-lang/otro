"""In-process import of an approved digital layout. There is no network route.

The spool accepts only the exact pinned Studio asset for creation and an
explicit canonical layout for each revision. A frame set can be verified in
the isolated stage for capacity testing but cannot be imported by this API.
"""
import json
import re
import time

from . import private_store as storage
from .room_layout_r7 import STUDIO01_SHA256, _BASE_BYTES
from .room_stage_r7 import RoomStage, StageScope
from .room_store_r7 import RoomStore, _check, _hash, _operation, _parent


class RoomIngress:
    def __init__(self, rooms: RoomStore, directory, *, excluded=(), clock=time.time):
        self.rooms = rooms
        self._stage = RoomStage(rooms.store, directory, authorize=self._permitted,
                                excluded=excluded, clock=clock, discard=rooms._discard_stage)

    def _permitted(self, scope):
        rooms = self.rooms
        with rooms._guard:
            access = rooms._active.get(scope.device)
            return (rooms._allowed(access, "room.save") and rooms.record(access) == scope.room
                    and scope.owner == access.scope.account and scope.profile == access.scope.profile
                    and scope.site == access.site
                    and (scope.vault, scope.generation, scope.permission) == access.writer)

    def _bind(self, access, operation, parent, count, digest, size, expires_at):
        _check(type(size) is int and 0 < size <= 32768, "invalid_layout_size")
        _check(type(digest) is str and re.fullmatch("[0-9a-f]{64}", digest), "invalid_layout_digest")
        target = self.rooms.record(access)
        vault, generation, permission = access.writer
        intent = _hash([_parent(parent), digest, size, STUDIO01_SHA256, storage._number(expires_at)])
        return StageScope(access.scope.account, access.scope.profile, access.site, access.scope.device,
                          target, _operation(operation), generation, permission, count,
                          intent, vault)

    def begin(self, access, *, operation, parent, size, sha256, expires_at):
        _, latest = self.rooms._view(access, "room.save")
        _check((latest or {}).get("head") == _parent(parent) and not (latest or {}).get("deleted"),
               "room_parent_conflict")
        scope = self._bind(access, operation, parent, (latest or {}).get("revision", 0),
                           sha256, size, expires_at)
        parts = {"layout": (size, sha256)}
        if latest is None:
            parts["studio"] = (_BASE_BYTES, STUDIO01_SHA256)
        self._stage.begin(scope, parts, expires_at=expires_at)
        return scope

    def _check(self, access, scope):
        _check(type(scope) is StageScope and self.rooms._allowed(access, "room.save")
               and access.scope.device == scope.device and self._permitted(scope))

    def put(self, access, scope, name, content):
        self._check(access, scope)
        self._stage.put(scope, name, content)

    def cancel(self, access, scope):
        self._check(access, scope)
        self._stage.cancel(scope)

    def sweep(self):
        # Run after restart, on revocation and at expiry. Never grants access.
        self._stage.sweep()

    def finish(self, access, scope, *, operation, parent):
        self._check(access, scope)
        files, expires = self._stage.collect_for_commit(scope)
        expected = {"layout"} if scope.parent else {"layout", "studio"}
        _check(set(files) == expected, "invalid_room_inventory")
        raw = files["layout"]
        _check(scope == self._bind(access, operation, parent, scope.parent, storage._digest(raw),
                                   len(raw), expires),
               "different_room_request")
        try:
            try:
                layout = json.loads(raw)
                _check(type(layout) is dict and storage._json(layout) == raw, "noncanonical_layout")
            except (ValueError, RecursionError, UnicodeError):
                raise storage.Refused("invalid_room_layout") from None
            with self._stage.commit_window(scope, expires_at=expires) as live:
                result = self.rooms._write(access, operation, parent, layout, files.get("studio"),
                                           None, False, still_valid=live, stage=scope)
        except ValueError as exc:
            # Reject malformed or superseded inputs. A transient storage failure
            # keeps the source pending for an authorized retry before expiry.
            self._stage.cancel(scope, missing_ok=True)
            if isinstance(exc, storage.Refused):
                raise
            raise storage.Refused("invalid_room_layout") from None
        if result["status"] != "pending":
            # A concurrent sweep may have already observed the new receipt.
            self._stage.cancel(scope, missing_ok=True)
        return result
