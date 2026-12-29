"""Studio 01 role ceilings and owner authorization for a protected local turn.

The reviewed controller provides a fresh Scope from its own authority, never
from a browser payload or a role stamp. It must advance generation on every
reassignment, including reassignment back to the same role. No role here gets
a provider, device, location, message, write or background execution capability.
"""
from dataclasses import KW_ONLY, dataclass
from types import MappingProxyType

from .private_access_r7 import Locked, MAX_SESSION, require, valid_id
from .room_store_r7 import RoomStore


# R7 named role order. Check exact labels against the DDD catalog in CI.
LABELS = MappingProxyType({
    "ob1": "OB1",
    "brainstorm": "Brainstorm",
    "research": "Research",
    "tasks": "Tasks & Lists",
    "planning": "Planning & Scheduling",
    "education": "Education",
    "curiosity": "Curiosity",
    "annotation": "Annotation",
    "mission": "Missions",
    "profile": "Profile",
    "gmail": "Gmail",
    "operator": "Operator",
    "transcripts": "Transcriptions",
    "connected-sites": "Connected Sites",
    "github": "GitHub",
    "coding": "Coding",
    "app-suggestions": "App Suggestions",
    "canvas": "Canvas Apps",
    "development": "Agent Development",
    "hardware": "Hardware Specialist",
    "media": "Media & Entertainment",
    "production": "Production Specialist",
    "video": "Video Specialist",
    "image-generator": "Agent Images",
    "eyes": "Agent Eyes",
    "location": "Location",
    "commerce": "Commerce",
    "advertising": "Advertising Specialist",
    "marketing": "Marketing",
})
ROLES = tuple(LABELS)

# 'count' permits a single approved object count in the controlled sample.
# Extras describe individual read purposes. They do not enable bulk access.
# A correction still needs its own explicit, item-specific owner decision.
_EXTRAS = {
    "ob1": ("placement", "observation", "history", "note", "report", "correction"),
    "annotation": ("note", "observation"),
    "canvas": ("placement",),
    "hardware": ("placement", "observation"),
    "eyes": ("observation",),
}
FIELDS = MappingProxyType({
    role: frozenset(("count", *_EXTRAS.get(role, ()))) for role in ROLES
})


@dataclass(frozen=True, slots=True, repr=False)
class Scope:
    owner: str
    profile: str
    site: str
    room: str        # RoomStore.record(access), not its display name or raw key
    revision: str    # approved head, not a reusable text label
    actor: str
    task: str
    grant: str
    role: str
    fields: frozenset[str]
    session: str
    issued_ms: int
    until_ms: int
    chat_open: bool
    _: KW_ONLY
    generation: int = 1
    purpose: str = "room_answer"
    origin: str = "studio"
    speaker: str = ""
    audience: str = ""
    device: str = "pc"
    authenticated: bool = False
    confirmed: bool = False
    provisional: bool = True
    online: bool = False


def _validate(s):
    require(type(s) is Scope)
    require(all(valid_id(key) for key in (
        s.owner, s.profile, s.site, s.room, s.revision, s.actor, s.task, s.grant,
        s.role, s.session, s.purpose, s.origin, s.speaker, s.audience, s.device)))
    require(s.actor == s.speaker == s.audience == s.owner)
    require(s.authenticated is True and s.confirmed is True and s.provisional is False
            and s.online is True and s.origin == "studio" and s.purpose == "room_answer")
    require(type(s.chat_open) is bool and type(s.generation) is int and s.generation > 0)
    require(s.role in FIELDS and type(s.fields) is frozenset and s.fields
            and all(type(field) is str for field in s.fields) and s.fields <= FIELDS[s.role])
    require(type(s.issued_ms) is int and type(s.until_ms) is int and s.issued_ms >= 0
            and 0 < s.until_ms - s.issued_ms <= MAX_SESSION * 1000)


def check(scope, current, field, now_ms):
    """Check before retrieval and again at delivery against the current authority.

    Chat visibility is bound to the turn. This check allows computation while
    closed. Display requires an open, protected client and a fresh check.
    """
    _validate(scope)
    require(type(field) is str and field in scope.fields)
    require(type(now_ms) is int and scope.issued_ms <= now_ms < scope.until_ms)
    try:
        live = current()
    except Exception:
        raise Locked() from None
    # Strictly validate BOTH sides before equality (e.g. False == 0 in Python).
    _validate(live)
    require(scope == live)
    return True


def bind(scope, rooms, access):
    """Check the active R7 owner, writer and current revision before decoding.

    Use with check(). This gate alone does not authenticate a caller. The host
    must still use RoomStore.read and compare the returned head before use.
    """
    _validate(scope)
    require(type(rooms) is RoomStore)
    try:
        user = access.scope
        require(user.role == "owner" and user.account == scope.owner
                and user.person == user.subject == scope.actor
                and user.device == scope.device and user.profile == scope.profile
                and access.site == scope.site and rooms.record(access) == scope.room)
        # _view rechecks authority and storage writer on both sides of the read.
        _, latest = rooms._view(access, "room.read")
        require(latest and not latest["deleted"] and latest["head"] == scope.revision)
    except Exception:
        raise Locked() from None
    return True
