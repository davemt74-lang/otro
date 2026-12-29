"""An in-process, read-only projection for a separately authorized physical room.

The host supplies immutable, already reviewed evidence from its private link and
its local snapshot under one read fence. No status refresh, discovery, camera,
scene sharing, history lookup, pin, graph operation or network request occurs
here. Do not construct these authorities from chat, a browser or model output.
Unverifiable registry identities and missing attestations leave the link off.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from .private_access_r7 import digest, encode, require, valid_id
from .studio07_roles import Scope, check
from .tracky_agent_eyes_scene import validate as validate_scene


@dataclass(frozen=True, slots=True, repr=False)
class Origin:
    # These identifiers belong to different namespaces. A room label is
    # neither the approved record nor a non-reusable registry identity.
    owner: str
    profile: str
    site: str
    room: str
    revision: str
    device: str
    room_key: str
    registry_id: str
    authority_site: str
    authority_version: int
    writer: str
    camera: str
    run_id: str
    binding: str
    source: str


@dataclass(frozen=True, slots=True, repr=False)
class Link:
    scope: Scope
    origin: Origin
    epoch: int
    until_ms: int
    field: str
    physical: bool
    approved: bool
    active: bool


@dataclass(frozen=True, slots=True, repr=False)
class Snapshot:
    origin: Origin
    epoch: int
    observation_id: str
    at_ms: int
    # Unrounded independent source ledger time and managed observation time.
    completed_ms: int
    payload: dict
    verified: bool
    current: bool
    online: bool
    consented: bool
    status_ok: bool


@dataclass(frozen=True, slots=True, repr=False)
class Evidence:
    observation_id: str
    site: str
    room: str
    epoch: int
    at_ms: int
    source: str
    screen: bool | None
    confirmed: bool | None
    # Internal comparison only. A digest grants no authority. Nothing from
    # this object is a reusable credential or an alternative to a fresh read.
    _binding: str
    _checked_ms: int = field(compare=False)
    _source_key: str
    _until_ms: int


def _origin(origin, scope):
    require(type(origin) is Origin and origin.source in ("tracky", "tracky2"))
    require(type(origin.authority_version) is int and origin.authority_version > 0)
    require(all(valid_id(getattr(origin, name)) for name in Origin.__slots__
                if name != "authority_version"))
    require(all(getattr(origin, name) == getattr(scope, name)
                for name in ("owner", "profile", "site", "room", "revision", "device")))
    require(origin.run_id != "room-session" and origin.device != "browser")


def _link(link, scope, permission, now):
    require(type(link) is Link and link.physical is True and link.approved is True
            and link.active is True and type(link.epoch) is int and link.epoch > 0
            and type(link.until_ms) is int and now < link.until_ms
            and type(link.field) is str and link.field == permission)
    check(scope, lambda: link.scope, permission, now)
    _origin(link.origin, scope)


def _project(row, link, now, historical):
    require(type(row) is Snapshot and row.verified is True and row.current is True
            and row.online is True and row.consented is True and row.status_ok is True
            and valid_id(row.observation_id) and type(row.epoch) is int and row.epoch == link.epoch
            and type(row.at_ms) is int and type(row.completed_ms) is int
            and 0 <= row.completed_ms <= row.at_ms <= now and type(row.payload) is dict)
    origin = row.origin
    _origin(origin, link.scope)
    require(origin == link.origin)
    raw = row.payload
    if historical:
        # A candidate from expectedLocationFor is insufficient. A trusted
        # adapter must select the latest unretired confirmed proposal. An
        # update can preserve "confirmed" on an older spatial-memory record.
        # Only accept the unchanged room-level resolution.
        require(origin.source == "tracky" and raw.get("type") == "expected-location"
                and raw.get("status") == "confirmed" and raw.get("subjectId") == "screen"
                and raw.get("roomId") == origin.room_key and raw.get("id") == row.observation_id
                and raw.get("targetId") == "ROOM:" + origin.room_key and raw.get("anchorId") is None
                and type(raw.get("updatedAt")) is int and raw["updatedAt"] == row.at_ms
                and type(raw.get("resolvedAt")) is int and raw["resolvedAt"] == row.at_ms)
        return None, True, "confirmed"

    # Never take the rounded status age, receipt time or heartbeat as proof.
    require(now - row.completed_ms < 60_000 and now - row.at_ms < 60_000)
    if origin.source == "tracky2":
        # A canonical ROOM observation cannot establish a screen count or
        # even a screen category. Ignore its message, participant and labels.
        stamp = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=row.at_ms)
        require(type(raw.get("version")) is int and raw["version"] == 1
                and raw.get("kind") == "observation" and raw.get("sensor") == "camera"
                and raw.get("category") in ("activity", "presence")
                and raw.get("status") in (None, "online")
                and raw.get("atUtc") == stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")
                and raw.get("roomId") == origin.room_key and raw.get("deviceId") == origin.device
                and raw.get("sessionId") == origin.run_id and raw.get("id") == row.observation_id
                and type(raw.get("at")) is int and raw["at"] == row.at_ms)
        return None, None, raw["category"]

    # Use the existing typed Tracky camera scene contract before decoration.
    # Owner corrections and device state never become camera observations.
    require(set(raw) == {"binding", "room_id", "objects", "setting", "lighting"}
            and raw["room_id"] == origin.room_key and raw["binding"] == origin.binding)
    scene = validate_scene({key: raw[key] for key in ("objects", "setting", "lighting")})
    return (True if "screen" in scene["objects"] else None), None, scene


class ObservationReader:
    def __init__(self, current_link: Callable[[], Link | None],
                 current_snapshot: Callable[[], Snapshot | None]):
        self._link = current_link
        self._snapshot = current_snapshot

    def read(self, scope: Scope, now_ms: int, prior: Evidence | None = None,
             historical: bool = False) -> Evidence | None:
        """Re-read the same source for display. Never retry another source."""
        try:
            require(type(historical) is bool)
            permission = "history" if historical else "observation"
            check(scope, lambda: scope, permission, now_ms)
            if prior is not None:
                require(type(prior) is Evidence and prior._checked_ms <= now_ms)
            link = self._link()
            _link(link, scope, permission, now_ms)
            row = self._snapshot()
            screen, confirmed, semantic = _project(row, link, now_ms, historical)
            latest = self._link()
            _link(latest, scope, permission, now_ms)
            require(latest == link)
            # Bind exact source and turn without retaining arbitrary scene data.
            binding = digest(encode([
                [getattr(row.origin, name) for name in Origin.__slots__],
                scope.actor, scope.task, scope.grant, scope.role, scope.generation,
                scope.session, scope.issued_ms, scope.until_ms, scope.chat_open,
                sorted(scope.fields), link.until_ms, permission, row.completed_ms, semantic,
            ]))
            # Distinct grants may discuss one event. Matching event IDs in
            # different rooms, camera runs or payloads cannot be coalesced.
            source_key = digest(encode([[getattr(row.origin, k) for k in Origin.__slots__],
                                        link.epoch, row.observation_id, row.at_ms,
                                        row.completed_ms, semantic]))
            deadline = min(link.until_ms, scope.until_ms)
            if not historical:
                deadline = min(deadline, row.completed_ms + 60_000, row.at_ms + 60_000)
            value = Evidence(row.observation_id, scope.site, scope.room, link.epoch,
                             row.at_ms, row.origin.source, screen, confirmed, binding, now_ms,
                             source_key, deadline)
            require(prior is None or value == prior)
            return value
        except Exception:
            # No private exception text, cached answer or provider fallback.
            return None
