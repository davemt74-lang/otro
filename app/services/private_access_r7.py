"""Local, short-lived consent for the R7 trusted client.

There is no remote grant issuer. The host supplies independently verified
identity, installation, review and time evidence. A session cannot outlive
the process, its identified client, authority revision, or storage writer.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import re
import secrets
import threading
import time
from types import MappingProxyType
from typing import Callable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

PROTOCOL = "vp3.private.r7"
CONTROL_LIMIT = 16 * 1024
MAX_SESSION = 300
FILES = frozenset({"client.js", "index.html", "client.css"})
PURPOSE = {
    "status.read":"protection", "alerts.read":"incident", "alerts.ack":"incident",
    "chat.read":"conversation", "chat.save":"conversation", "playback.control":"remote_control",
    "camera.preview":"mirror", "pose.track":"pose", "face.animate":"animation",
    "hands.track":"hands", "pinch.control":"pinch", "voice.input":"dictation",
    "voice.output":"speech", "reaction.use":"reaction", "fit.accept":"fitting",
    "fit.export":"export", "camera.enroll":"recognition", "camera.recognize":"recognition",
    "camera.record":"recording", "camera.share":"sharing", "scene.report":"scene",
    "music.read":"playback", "recovery.verify":"recovery", "storage.restore":"restore",
    "storage.replace":"replace", "storage.unlock":"unlock",
    "room.read":"room_view", "room.save":"room_retention", "room.delete":"room_deletion",
}
REMOTE = frozenset({"status.read","alerts.read","alerts.ack","chat.read","chat.save","playback.control"})
LOCAL_ONLY = frozenset({"recovery.verify","storage.restore","storage.replace","storage.unlock","camera.enroll",
                        "room.read","room.save","room.delete"})
ROLE = {
    "owner": frozenset(PURPOSE),
    "phone": REMOTE | {"camera.preview","pose.track","hands.track","pinch.control",
                        "voice.input","voice.output","face.animate","reaction.use","camera.share"},
    "guest": frozenset({"camera.preview"}),
    "listener": frozenset({"music.read","playback.control"}),
    "recipient": frozenset({"music.read","playback.control"}),
    "subject": frozenset({"camera.preview","face.animate","fit.accept","fit.export","reaction.use"}),
}
_HEX = re.compile(r"[0-9a-f]{64}")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}")


class Locked(Exception):
    """Never pass private inputs through an exception or diagnostic."""

    def __init__(self):
        super().__init__("Private access is locked.")


def require(result):
    if not result:
        raise Locked()


def valid_id(value):
    return type(value) is str and _ID.fullmatch(value) is not None


def digest(data):
    return sha256(data).hexdigest()


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def fields(obj, *names):
    require(type(obj) is dict and set(obj) == set(names))


def decode(raw):
    def exact(items):
        values = dict(items)
        require(len(values) == len(items))
        return values
    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=exact)
        require(type(obj) is dict and encode(obj) == raw)
        return obj
    except (ValueError, AttributeError, RecursionError, TypeError):
        raise Locked() from None


@dataclass(frozen=True)
class ReviewedBuild:
    """Policy supplied outside the client bundle. Never read pins from a peer."""
    signer: bytes
    build: int
    manifest: str
    expires: int
    revision: int

    def verify(self, assets, manifest, signature, *, now):
        require(type(now) is int and type(self.expires) is int and 0 < now < self.expires
                and type(self.build) is int and self.build > 0 and type(self.revision) is int
                and self.revision > 0 and type(manifest) is bytes and len(manifest) <= 4096
                and type(signature) is bytes and len(signature) == 64
                and type(self.signer) is bytes and digest(manifest) == self.manifest)
        try:
            Ed25519PublicKey.from_public_bytes(self.signer).verify(signature, manifest)
        except (InvalidSignature, ValueError, TypeError):
            raise Locked() from None
        frozen = dict(assets)
        require(set(frozen) == FILES and all(type(v) is bytes and 0 < len(v) <= 1_048_576
                                           for v in frozen.values()))
        expected = {"client": PROTOCOL, "build": self.build, "revision": self.revision,
                    "assets": {k:digest(v) for k,v in frozen.items()}}
        require(encode(expected) == manifest)
        return MappingProxyType(frozen)


@dataclass(frozen=True)
class Scope:
    account: str
    profile: str
    person: str
    device: str
    subject: str
    record: str
    role: str

    def allows(self, action, purpose, *, local=False):
        if (not all(valid_id(v) for v in vars(self).values()) or self.role not in ROLE
                or type(action) is not str or action not in ROLE[self.role]
                or PURPOSE.get(action) != purpose or (action in LOCAL_ONLY and local is not True)):
            return False
        # Scope is issued for one consenting person. Sharing or a gift cannot
        # imply consent for another listener, camera subject or profile.
        return self.subject == self.person


@dataclass(frozen=True)
class Output:
    session: str
    listener: str
    device: str
    output: str
    revision: int


@dataclass(frozen=True)
class Grant:
    scope: Scope
    peer: str
    release: str
    actions: frozenset[str]
    revision: int
    session: str
    issued: int
    expires: int
    start: float
    writer: tuple
    level: str
    output: Output | None

    def display(self):
        s = self.scope
        # The installed writer cannot confirm replicated commits yet. Do not
        # let the client collect text it has no route to save.
        available = self.actions if self.level == "local" else self.actions - {"chat.save"}
        require(available)
        return dict(account=s.account, profile=s.profile, person=s.person, device=s.device,
                    session=self.session, revision=self.revision, actions=sorted(available),
                    expires=self.expires, client=PROTOCOL)


class Authority:
    """Local host object. Never construct from HTTP, paired state or a restored policy."""

    def __init__(self, account, review: ReviewedBuild, *, current: Callable,
                 clock=time.time, monotonic=time.monotonic, player=None):
        require(valid_id(account) and type(review) is ReviewedBuild and callable(current))
        self.account, self.review = account, review
        self._current = current
        self._clock, self._mono = clock, monotonic
        self._lock = threading.RLock()
        self._active = {}
        self._revision = 0
        self._player = player
        self._output = None
        self._closing_listener = None
        self._played = set()

    def now(self):
        stamp = self._clock()
        require(type(stamp) in (int, float) and 0 < stamp < 253402300800)
        return int(stamp)

    def select_output(self, output: Output | None):
        # Called by local player upon explicit listener/output selection only.
        with self._lock:
            if output is not None:
                require(self._closing_listener is None)
                require(type(output) is Output and all(valid_id(v) for v in
                        (output.session,output.listener,output.device,output.output))
                        and type(output.revision) is int and output.revision > 0)
            if output != self._output:
                for key, grant in list(self._active.items()):
                    if grant.output is not None:
                        self._disable(key,"playback.control")
                self._output = output
                self._played.clear()

    def _within_lease(self, grant, now):
        elapsed = self._mono() - grant.start
        return (grant.issued <= now < min(grant.expires, self.review.expires)
                and 0 <= elapsed < grant.expires - grant.issued
                and abs(now - grant.issued - elapsed) <= 3)

    def issue(self, scope: Scope, *, peer, actions, writer, seconds, level, output=None):
        """Owner-approved in-memory authorization. Each call replaces that device's old lease."""
        with self._lock:
            now = self.now()
            # A disconnected client may never check in after expiry. Retire
            # expired entries before enforcing peer uniqueness and capacity.
            for device, existing in list(self._active.items()):
                if not self._within_lease(existing, now):
                    del self._active[device]
            require(type(scope) is Scope and scope.account == self.account
                    and type(peer) is str and _HEX.fullmatch(peer)
                    and type(actions) is frozenset and actions and actions <= REMOTE
                    and all(scope.allows(a, PURPOSE[a]) for a in actions)
                    and type(seconds) is int and 1 <= seconds <= MAX_SESSION
                    and now+seconds <= self.review.expires and level in ("local","protected","maximum")
                    and type(writer) is tuple and len(writer) == 3 and valid_id(writer[0])
                    and all(type(x) is int and x > 0 for x in writer[1:])
                    and not any(g.peer == peer and d != scope.device for d,g in self._active.items())
                    and (len(self._active) < 64 or scope.device in self._active))
            require("alerts.ack" not in actions or "alerts.read" in actions)
            if "playback.control" in actions:
                require(self._player and type(output) is Output and output == self._output
                        and output.listener == scope.person and output.device == scope.device)
            else:
                require(output is None)
            self._revision += 1
            grant = Grant(scope,peer,self.review.manifest,actions,self._revision,secrets.token_hex(24),
                          now,now+seconds,self._mono(),writer,level,output)
            require(self._current(grant) is True)
            self._active[scope.device] = grant
            return grant

    def _disable(self, device, action):
        grant = self._active.pop(device, None)
        if not grant:
            return
        self._revision += 1
        if action is not None:
            remaining = grant.actions - {action}
            if action == "alerts.read":
                remaining -= {"alerts.ack"}
            if remaining:
                self._active[device] = replace(grant, actions=remaining, revision=self._revision,
                    session=secrets.token_hex(24), output=grant.output if "playback.control" in remaining else None)

    def revoke(self, device, action=None):
        with self._lock:
            require(action is None or action in REMOTE)
            self._disable(device,action)

    def controller_lost(self, grant):
        """Disconnect a specific remote lease. An old disconnect cannot kill
        a replacement lease or interrupt the local owner's playback."""
        with self._lock:
            if self._active.get(grant.scope.device) is grant:
                self._disable(grant.scope.device,None)

    def change_listener(self, output, *, stop_and_lock):
        """Local host only. Remove controls before releasing the old library.

        A failed player acknowledgement leaves controls disabled. Cloud logout
        and management expiry must never enter this local-only transition.
        """
        with self._lock:
            old=self._output
            if old is not None and (output is None or old.listener!=output.listener):
                self.select_output(None)
                self._closing_listener=old
            pending=self._closing_listener
            if pending is not None:
                require(callable(stop_and_lock) and stop_and_lock(pending) is True)
                self._closing_listener=None
            self.select_output(output)

    def reset(self):
        """Call on lock, identity change, key loss, software change or account recovery."""
        with self._lock:
            self._active.clear()
            self._revision += 1

    def resolve(self, peer, release):
        with self._lock:
            grant = next((g for g in self._active.values() if g.peer == peer),None)
            require(grant and grant.release == release)
            self.check(grant)
            return grant

    def check(self, grant, action=None):
        with self._lock:
            require(self._active.get(grant.scope.device) is grant)
            now = self.now()
            try:
                valid = self._within_lease(grant, now) and self._current(grant) is True
            except Exception:
                valid = False
            if not valid:
                self._active.pop(grant.scope.device,None)
                raise Locked()
            require(grant.release == self.review.manifest and grant.scope.account == self.account)
            if action is not None:
                require(action in grant.actions and grant.scope.allows(action, PURPOSE[action]))

    @contextmanager
    def commit(self, grant, action):
        with self._lock:
            self.check(grant, action)
            yield

    def command(self, grant, body):
        fields(body, "operation", "command", "output")
        with self.commit(grant, "playback.control"):
            target = self._output
            require(target and grant.output == target and encode(vars(target)) == encode(body["output"])
                    and valid_id(body["operation"]) and body["command"] in ("play","pause","previous","next"))
            nonce = body["operation"]
            require(nonce not in self._played and len(self._played) < 4096)
            # Reserve before invoking the player. Never infer a second action from a lost reply.
            self._played.add(nonce)
            require(self._player(target, body["command"]) is True)
            self.check(grant, "playback.control")
            return {"accepted":True}
