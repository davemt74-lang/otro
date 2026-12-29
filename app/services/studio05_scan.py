"""R5 owner-controlled Studio 01 rehearsal. No production camera or upload route.

The process which owns the test rig supplies the current, authenticated scope
and invokes cancel on logout, revocation or loss of the in-memory source.
The only permitted payload is the reviewed set of synthetic, redacted views.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import secrets
import threading
import time

from .private_access_r7 import Locked, require
from .studio04_jobs import JobQueue, context_for, toolchain
from .studio04_worker import digest, encode, geometry, parse, read
from .studio05_route import Receiver, manifest, transfer

PINS = Path(__file__).with_name("studio05_pins.json")
BUILD = "f9ee32a6027a7d8fdc8441d63147ff62f05a8e014bd0933e4bb6978025fd3594"
BOARD_M = [.63, .002, .55]  # Surveyed marker in the existing digital room
MASKS = [[0, 0, 48, 24], [912, 0, 48, 24]]
K = [[440, 0, 479.5], [0, 440, 359.5], [0, 0, 1]]
REFERENCE = dict(points=[[-.5, 0., -.5], [.5, 0., -.5], [.5, 0., .5], [-.5, 0., .5]],
                 rgb=[[255, 0, 0], [0, 255, 0], [0, 0, 255], [255, 0, 255]])
CALIBRATION = digest(encode([K, REFERENCE, BOARD_M, MASKS, 960, 720, 0, False, 1]))
N = 15


def pins():
    raw = read(PINS, 8192)
    require(digest(raw) == BUILD)
    return parse(raw)


def erase(frames):
    for frame in frames:
        if type(frame) is bytearray:
            frame[:] = bytes(len(frame))


@dataclass(frozen=True, repr=False)
class Scope:
    account: str
    profile: str
    device: str
    home: str
    site: str
    room: str
    revision: str
    writer: tuple
    phone_pin: str
    home_pin: str
    epoch: int
    owner_device: str
    build: str = BUILD
    calibration: str = CALIBRATION
    lens: str = "studio-rear"
    purpose: str = "room-scan"
    retention: str = "temporary"
    route: str = "fixture"


def _identity(scope):
    require(type(scope) is Scope and type(scope.epoch) is int and scope.epoch > 0
            and type(scope.writer) is tuple and len(scope.writer) == 3
            and type(scope.writer[0]) is str and scope.writer[0]
            and all(type(v) is int and v > 0 for v in scope.writer[1:]))


class Scan:
    """Single-use, in-memory grant. No retry renews its clocks.

    current() returns an independently maintained Scope or None. It is a
    side-effect-free check, also called inside the R7 final commit lease.
    """
    def __init__(self, scope, current, *, approved, released, seconds=300,
                 clocks=lambda: (time.monotonic(), time.time())):
        require(type(scope) is Scope and approved is True and released is True
                and type(seconds) is int and 0 < seconds <= 300)
        require(scope.purpose == "room-scan" and scope.route == "fixture"
                and scope.lens == "studio-rear" and scope.retention == "temporary"
                and scope.build == BUILD and scope.calibration == CALIBRATION)
        require(all(type(s) is str and s.strip() and len(s) <= 128 for s in (
            scope.account, scope.profile, scope.device, scope.home, scope.site, scope.room, scope.owner_device)))
        require(all(type(s) is str and len(s) == 64 and all(c in "0123456789abcdef" for c in s)
                    for s in (scope.phone_pin, scope.home_pin, scope.revision)))
        require(scope.phone_pin != scope.home_pin)
        _identity(scope)
        pins()
        self._scope, self._current = scope, current
        self._lock = threading.RLock()
        self._clock = clocks
        self._born = self._last = self._now()
        self._seconds = seconds
        self._token = secrets.token_hex(16)
        # Retain this independent reconciliation identifier even if the
        # private session closes before the R7 receipt reaches the viewer.
        self._operation = "fit"+secrets.token_hex(16)
        self._binding = None
        self._phase = "capture"
        self._receiver = self._candidate = self._review = self._job = None
        self._rooms = self._owner_access = None
        self._payload = self._source = ()
        self._detached = False
        self._model = toolchain()
        self._stop = threading.Event()
        require(self.valid("capture"))
        threading.Thread(target=self._watch, daemon=True, name="studio05-expiry").start()

    @property
    def operation(self):
        return self._operation

    def _watch(self):
        while not self._stop.wait(.25):
            with self._lock:
                if not self.valid(self._phase):
                    return
                rooms, access = self._rooms, self._owner_access
            if rooms is not None and not rooms._allowed(access, "room.read"):
                self.cancel()
                return

    def close_viewer(self):
        with self._lock:
            if self._phase in ("local", "fitting", "ready") and self._detached and self.valid(self._phase):
                return
            self.cancel()

    def _now(self):
        pair = self._clock()
        require(len(pair) == 2 and all(type(t) in (float, int) and math.isfinite(t) for t in pair))
        return tuple(pair)

    @staticmethod
    def _early(now, period):
        start, seconds = period
        return all(0 <= t-s < seconds for t, s in zip(now, start))

    def cancel(self):
        with self._lock:
            self._stop.set()
            self._phase = "closed"
            self._token = self._binding = None
            self._candidate = self._review = self._job = None
            self._rooms = self._owner_access = None
            erase(self._payload)
            erase(self._source)
            self._payload = self._source = ()
            if self._receiver is not None:
                self._receiver.cancel()
                self._receiver = None

    def valid(self, phase):
        with self._lock:
            if self._phase == "closed":
                return False
            try:
                current = self._current()
                _identity(current)
                require(current == self._scope and self._phase != "closed")
                local = self._phase in ("local", "fitting", "ready", "review", "keeping")
                if local:
                    require(toolchain() == self._model)
                # Account for time spent checking live authority and pins.
                now = self._now()
                require(all(n >= p for n, p in zip(now, self._last)))
                self._last = now
                if local:
                    require(self._early(now, self._job))
                if not self._detached or self._phase in ("capture", "transfer"):
                    require(self._early(now, (self._born, self._seconds)))
                if self._phase in ("review", "keeping"):
                    require(self._early(now, self._review))
            except Exception:
                self.cancel()
                return False
            return phase == self._phase

    def viewer(self):
        with self._lock:
            require(self.valid("capture"))
            s = self._scope
            return dict(account=s.account, profile=s.profile, device=s.device, home=s.home,
                        revision=s.revision, lens=s.lens, token=self._token, purpose=s.purpose,
                        route=s.route, retention=s.retention, issuedAt=int(1000*self._born[1]),
                        expiresAt=int(1000*self._born[1])+1000*self._seconds)

    def handoff(self, frames, *, approved):
        """Keep the live source until sealed or abandoned, including during retry."""
        try:
            with self._lock:
                require(approved is True and self.valid("capture") and type(frames) in (list, tuple)
                        and len(frames) == N
                        and all(type(b) is bytearray for b in frames))
                s = self._scope
                bind = manifest(account=s.account, profile=s.profile, device=s.device, recipient=s.home,
                                revision=s.revision, lens=s.lens, grant=self._token, build=s.build,
                                calibration=s.calibration, frames=frames)
                # A caller cannot turn the rehearsal into a general uploader.
                # Pin the exact ordered, masked bytes before opening the channel.
                require(bind.parts == tuple((r["size"], r["png"]) for r in pins()["frames"]))
                self._binding = bind
                self._phase = "transfer"
                self._source = tuple(frames)
                self._receiver = Receiver(bind, phone_pin=s.phone_pin, home_pin=s.home_pin,
                                          authorize=lambda: self.valid("transfer"))
                return bind
        except Exception:
            self.cancel()
            erase(frames)
            raise

    def send(self, binding, frames, *, home, phone, via):
        with self._lock:
            require(self.valid("transfer"))
            if (binding is not self._binding or type(frames) not in (list, tuple)
                    or len(frames) != N or any(a is not b for a, b in zip(frames, self._source))):
                self.cancel()
                raise Locked()
            endpoint = self._receiver
            original = self._source
        return transfer(endpoint, binding, original, home=home, phone=phone,
                        home_pin=self._scope.home_pin, via=via)

    def seal(self, receipt, *, process, continue_locally, seconds):
        """The transfer grant ends here. No access to local results via that grant."""
        with self._lock:
            try:
                require(self.valid("transfer") and process is True and type(continue_locally) is bool
                        and type(seconds) is int and 0 < seconds <= 300)
                self._payload = self._receiver.take(receipt)
                self._receiver = None
                self._token = self._binding = None
                erase(self._source)
                self._source = ()
                require(self.valid("transfer"))
                self._detached = continue_locally
                self._job = (self._last, seconds)
                self._phase = "local"
            except Exception:
                self.cancel()
                raise

    def reconstruct(self, *, priority=lambda: False):
        """Fit using only B2, with no label, known pose or geometry input."""
        files = {}
        queue = None
        with self._lock:
            require(self.valid("local"))
            data = self._payload
            self._phase = "fitting"
        try:
            files = _inputs(data)
            erase(data)
            ctx = context_for(files, revision=self._scope.revision, epoch=self._scope.epoch)
            queue = JobQueue(lambda: ctx if self.valid("fitting") else None, priority=priority)
            ticket = queue.submit(ctx, files, "refine")
            receipt, fit, glb = queue.receive(ticket)
            require(glb and digest(glb) == receipt["glb"] and receipt["raw"] == digest(encode(fit)))
            self._complete(fit)
        except Exception:
            self.cancel()
            raise
        finally:
            if queue:
                queue.close()
            files.clear()
            erase(data)
            with self._lock:
                self._payload = ()

    def _complete(self, fit):
        geometry(fit, N)
        require(len(fit["poses"]) == N and all(p is not None for p in fit["poses"])
                and not fit["unknown"] and set(i["id"] for i in fit["objects"]) ==
                {"desk", "chair", "monitorLeft", "monitorRight", "coffeeTable"}
                and all(type(x) in (int, float) and x > 0 for x in fit["shell"]))
        # Strip the optical path. Neither a pose list nor a frame is retained.
        raw = encode({k: fit[k] for k in ("shell", "shellCenter", "objects")})
        with self._lock:
            require(self.valid("fitting") and self._model == toolchain())
            self._candidate = raw
            self._completed_at = self._last[0]
            self._phase = "ready"

    def review(self, rooms, access, *, owner, seconds=120):
        """Only a post-fit owner session on the matching R7 room may receive a preview."""
        with self._lock:
            require(self.valid("ready") and owner is True and type(seconds) is int and 0 < seconds <= 300)
            s = self._scope
            require(access.start >= self._completed_at and access.scope.role == "owner"
                    and access.scope.device == s.owner_device and
                    (access.scope.account, access.scope.profile, access.site, rooms.record(access), access.writer)
                    == (s.account, s.profile, s.site, s.room, s.writer))
        # No R7 lock or SQLite read inside the scan controller lock.
        existing = rooms.read(access)
        with self._lock:
            require(self.valid("ready") and existing["head"] == s.revision and existing["index"] == 0)
            require(access.start <= self._last[0] < access.deadline)
            self._review = (self._last, min(seconds, access.deadline - self._last[0]))
            self._rooms, self._owner_access = rooms, access
            self._phase = "review"
            return parse(self._candidate), digest(self._candidate)

    def keep(self, rooms, access, *, expected, approved):
        """Keep only reviewed, movable Studio 01 placements through the R7 editor."""
        with self._lock:
            require(approved is True and self.valid("review") and expected == digest(self._candidate))
            s = self._scope
            require(rooms is self._rooms and access is self._owner_access and rooms.record(access) == s.room)
            self._phase = "keeping"
            fit = parse(self._candidate)
        try:
            existing = rooms.read(access)
            require(existing["head"] == s.revision and existing["index"] == 0)
            journal = placement(fit, existing["layout"], s.revision)
            result = rooms._write(access, self.operation, s.revision, None, None, None, False,
                                  editor=journal, still_valid=lambda: self.valid("keeping")
                                  and rooms._allowed(access, "room.read") and self._model == toolchain())
            require(self.valid("keeping"))
            if result["status"] == "pending":
                return dict(operation=self.operation, status="pending")
            require(result.get("head") and result["revision"] == 2)
            return result
        finally:
            self.cancel()


def _inputs(data):
    """Reject anything except the decoded pixels of the reviewed synthetic fixture."""
    import cv2
    import numpy as np
    require(len(data) == N)
    files = {}
    expected = pins()["frames"]
    for i, frame in enumerate(data):
        require(type(frame) is bytearray and len(frame) <= 2*1024**2 and
                frame[:8] == b"\x89PNG\r\n\x1a\n" and frame[8:29] ==
                b"\0\0\0\rIHDR\0\0\x03\xc0\0\0\x02\xd0\x08\x02\0\0\0")
        image = cv2.imdecode(np.frombuffer(frame, np.uint8), cv2.IMREAD_COLOR)
        require(image is not None and image.shape == (720, 960, 3))
        try:
            require(digest(image.tobytes()) == expected[i]["masked"])
            # Fresh encoding discards any incidental container fields.
            key = f"{i:03d}.png"
            ok, safe = cv2.imencode(".png", image)
            require(ok and safe.tobytes() == frame)
            files[key] = safe.tobytes()
        finally:
            image.fill(0)
    files["capture.json"] = encode(dict(width=960, height=720, K=K, reference=REFERENCE,
                                        frames=[dict(image=k) for k in files]))
    return files


def placement(fit, layout, revision):
    """Convert only floor placements, preserving the exact template and supports."""
    steps = []
    items = {obj["id"]: obj for obj in fit["objects"]}
    for name in ("desk", "chair", "coffeeTable"):
        obj = items[name]
        ref = layout["objects"][name]["world"]["xyzUm"]
        # Use the independently surveyed floor mark, never the inferred wall
        # center. Preserve layout coordinates within the 1 cm noise band.
        offsets = [round(1_000_000*(obj["center"][axis]+BOARD_M[axis]))-ref[axis]
                   for axis in (0, 2)]
        require(max(map(abs, offsets)) <= 250_000 and abs(obj["yaw"]) <= 5)
        offsets = [0 if abs(v) <= 10_000 else v for v in offsets]
        if not any(offsets):
            continue
        steps.append(dict(id=name, field="pose", source="suggestion", at=len(steps)+1,
                          value=dict(x=offsets[0], z=offsets[1], yaw=0)))
    require(steps)
    return dict(origin=revision, choices=[], steps=steps)
