"""Small, synchronous owner port for an isolated local editor. Never mount on HTTP."""
from __future__ import annotations

import json
import sqlite3
import threading
import time

from . import private_store as storage
from .room_store_r7 import RoomStore, _check, _id, _parent
from .room_layout_r7 import studio_layout


_FIELDS = {
    "read": {"verb"}, "create": {"verb", "operation"}, "receipt": {"verb", "operation"},
    "save": {"verb", "operation", "parent", "journal"}, "export": {"verb", "head"},
}


class RoomEditor:
    """One controller-held room and device per display. Nothing can select another target."""

    def __init__(self, rooms: RoomStore, access, *, base: bytes, allow_export=lambda: False):
        self.rooms, self.access = rooms, access
        self._r0, self._base = studio_layout(base), base
        self._allow_export = allow_export
        self._lock = threading.Lock()

    def close(self):
        self.rooms.close(self.access)

    def _head(self):
        _, item = self.rooms._view(self.access, "room.read")
        _check(not item or not item["deleted"])
        return item["head"] if item else None

    def current(self):
        try:
            self._head()
            return True
        except Exception:
            return False

    def _read(self):
        identity = dict(room=self.access.scope.record, device=self.access.scope.device)
        if not self._head():
            return dict(status="empty", **identity)
        saved = self.rooms.read(self.access)
        coverage = self.rooms.coverage(self.access, now=int(time.time()))
        _check(self._head() == saved["head"])
        return dict(status="ok", **identity, coverage=coverage, head=saved["head"],
                    index=saved["index"], document=saved["document"], inverse=saved["inverse"])

    def _handle(self, req):
        _check(type(req) is dict and type(req.get("verb")) is str)
        verb = req["verb"]
        _check(set(req) == _FIELDS.get(verb))
        storage._validate(req)
        encoded = storage._json(req)
        _check(len(encoded) <= 65536)
        req = json.loads(encoded)
        if verb == "read":
            return self._read()
        if verb == "export":
            _check(_parent(req["head"]) == self._head())
            try:
                allowed = self._allow_export() is True
            except Exception:
                allowed = False
            _check(allowed and req["head"] == self._head())
            return {"status": "ok"}
        op = _id(req["operation"])
        if verb == "receipt":
            try:
                self.rooms.receipt(self.access, operation=op)
            except storage.Refused as exc:
                if str(exc) == "no_confirmed_room_receipt":
                    return {"status": "missing"}
                raise
            return self._read()
        try:
            if verb == "create":
                result = self.rooms.save(self.access, operation=op, parent=None, layout=self._r0,
                                         base=self._base)
            else:
                result = self.rooms.edit(self.access, operation=op, parent=req["parent"],
                                         journal=req["journal"])
        except storage.Refused as exc:
            if str(exc) in {"room_parent_conflict", "revision_conflict"}:
                return dict(status="conflict", latest=self._read())
            raise
        if result["status"] == "pending":
            return {"status": "pending"}
        return self._read()

    def request(self, payload):
        with self._lock:
            if not self.current():
                return {"status": "locked"}
            try:
                result = self._handle(payload)
            except (storage.Unavailable, OSError, sqlite3.Error):
                result = {"status": "pending"}
            except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
                result = {"status": "refused"}
            return result if self.current() else {"status": "locked"}
