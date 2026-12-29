"""Local synthetic work queue. Not a HomeServer RPC, scheduler, live camera or grant."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
import itertools
import math
import struct
import threading
import time

from .studio04_worker import (DEFAULT_PINS, LIMITS, METHODS, PROTOCOL,
                              check, digest, encode, fingerprint, geometry, parse, read, restricted)


@dataclass(frozen=True)
class Context:
    owner: str
    site: str
    room: str
    revision: str
    device: str
    lens: str
    calibration: str
    model: str
    inputs: str
    privacy_epoch: int
    private_zone: bool = False


def toolchain():
    return digest(read(DEFAULT_PINS, 4096))


def context_for(files, *, revision, device="syntheticRig", epoch=1):
    description = parse(files["capture.json"])
    return Context("fixtureOwner", "isolated", "digital", revision, device,
                   digest(encode([description[k] for k in ("width", "height", "K")])),
                   digest(encode(description["reference"])), toolchain(), fingerprint(files), epoch)


def material_review(names, catalog):
    """Only identify visual matches. Never infer surfaces, mass, friction or traversability."""
    return [{"name": n, "visual": n if names.count(n) == 1 and catalog.count(n) == 1 else None,
             "physics": None, "collision": None} for n in names]


def eligibility(previous, candidate, plan, *, privacy_ok):
    """Return an advisory review decision only. Never modify a model or room."""
    if privacy_ok is not True or not plan:
        return "retain"
    required = {"base", "changed", "hidden"}
    summary = candidate["summary"]
    if (summary.get("status") != "passed" or summary.get("planSha256") != plan
            or set(candidate["cases"]) != required or set(previous["cases"]) != required):
        return "retain"
    improvement = False
    for case, item in candidate["cases"].items():
        current, old = item["grade"], previous["cases"][case]["grade"]
        value, baseline = current.get("minIoU"), old.get("minIoU")
        if (current.get("status") != "passed" or current.get("missing") != [] or current.get("extras") != []
                or not 0 < item["elapsedMs"] <= LIMITS["seconds"]*1000
                or not current.get("evidenceSha256") or current["evidenceSha256"] != old.get("evidenceSha256")
                or type(value) not in (int, float) or type(baseline) not in (int, float)
                or not 0 <= baseline <= value <= 1 or value < .80):
            return "retain"
        improvement |= bool(old.get("missing")) or value > baseline
    return "review" if improvement else "retain"


def identity(ctx, method):
    return digest(encode([PROTOCOL, asdict(ctx), method]))


def _corners(box):
    c, s = math.cos(math.radians(box["yaw"])), math.sin(math.radians(box["yaw"]))
    a, b, d = box["center"]
    for signs in itertools.product((-.5, .5), repeat=3):
        x, y, z = (v*t for v, t in zip(box["size"], signs))
        yield (a+x*c+z*s, b+y, d+z*c-x*s)


def verify_artifact(files, boxes):
    """Check the actual upstream gray export against the sealed primitives, in metres."""
    check(set(files) == {"shapes.json", "edit.glb"})
    shapes = parse(files["shapes.json"])
    check(shapes == {"scene": "", "shapes": [], "presets": {}}, "unexpected_physics")
    raw = files["edit.glb"]
    magic, version, length, n, kind = struct.unpack_from("<4sIII4s", raw)
    check((magic, version, length, kind) == (b"glTF", 2, len(raw), b"JSON"))
    model = parse(raw[20:20+n])
    check(set(model) == {"asset", "scene", "scenes", "nodes", "meshes", "accessors", "bufferViews", "buffers"})
    size, kind = struct.unpack_from("<I4s", raw, 20+n)
    data = raw[28+n:]
    check(kind == b"BIN\0" and size == len(data) and model["buffers"] == [{"byteLength": size}])
    names = {b["id"] for b in boxes}
    check(len(names) == len(model["nodes"]) == len(model["meshes"]) and
          {node["name"] for node in model["nodes"]} == names)
    check(model["scene"] == 0 and len(model["scenes"]) == 1 and
          sorted(model["scenes"][0]["nodes"]) == list(range(len(names))))
    for node in model["nodes"]:
        check(set(node) == {"mesh", "name"})
        prims = model["meshes"][node["mesh"]]["primitives"]
        check(len(prims) == 1 and set(prims[0]) == {"attributes", "indices"})
        p = prims[0]
        points = model["accessors"][p["attributes"]["POSITION"]]
        check(points["type"] == "VEC3" and points["componentType"] == 5126)
        block = model["bufferViews"][points["bufferView"]]
        offset = block.get("byteOffset", 0)+points.get("byteOffset", 0)
        count = points["count"]
        check(0 < count <= 4096 and block.get("byteStride", 12) == 12)
        vertices = set(struct.iter_unpack("<fff", data[offset:offset+count*12]))
        indices = model["accessors"][p["indices"]]
        block = model["bufferViews"][indices["bufferView"]]
        offset = block.get("byteOffset", 0)+indices.get("byteOffset", 0)
        check(indices["componentType"] in (5123, 5125))
        fmt = "H" if indices["componentType"] == 5123 else "I"
        parts = [b for b in boxes if b["id"] == node["name"]]
        check(indices["count"] == 36*len(parts))
        used = struct.unpack_from("<"+str(indices["count"])+fmt, data, offset)
        check(set(used) == set(range(count)))
        expected = {corner for b in parts for corner in _corners(b)}
        check(all(any(math.dist(x, y) < .00001 for x in other) for pool, other in
                  ((vertices, expected), (expected, vertices)) for y in pool), "export_drift")
    return digest(raw)


class JobQueue:
    """One bounded worker, one handoff per input, idempotent for the lifetime of a trial."""
    def __init__(self, current, *, priority=lambda: False, progress=lambda state: None):
        self._current = current
        self.priority = priority
        self.progress = progress
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="studio04")
        self._pending = {}
        self._cancelled = set()
        self._closed = False

    def _valid(self, ticket, ctx):
        # Observing a mismatch retires this ticket permanently, including a
        # completed preview. Returning to the old layout must not revive it.
        try:
            matches = not ctx.private_zone and self._current() == ctx and ctx.model == toolchain()
        except Exception:
            matches = False
        with self._lock:
            if not matches and ticket in self._pending:
                self._cancelled.add(ticket)
                self._pending.pop(ticket)
            return matches and not self._closed and ticket not in self._cancelled

    def submit(self, ctx, inputs, method):
        check(method in METHODS and type(ctx) is Context and ctx.owner == "fixtureOwner"
              and ctx.room == "digital" and ctx.site == "isolated", "unsupported_operation")
        files = {k: bytes(v) for k, v in inputs.items()}
        check(ctx == context_for(files, revision=ctx.revision, device=ctx.device,
                                 epoch=ctx.privacy_epoch), "mismatched_capture")
        ticket = identity(ctx, method)
        check(self._valid(ticket, ctx), "stale_job")
        with self._lock:
            check(not self._closed and ticket not in self._cancelled, "unavailable")
            if ticket not in self._pending:
                check(len(self._pending) < 18, "capacity")
                self._pending[ticket] = (ctx, self._pool.submit(self._run, ticket, ctx, files, method))
        return ticket

    def _run(self, ticket, ctx, files, method):
        start = time.monotonic()
        options = dict(available=lambda: self._valid(ticket, ctx), busy=self.priority, progress=self.progress)
        fit = restricted(method, files, **options)
        answer = parse(fit["answer.json"])
        boxes = geometry(answer, len(parse(files["capture.json"])["frames"]))
        result = {"ticket": ticket, "raw": digest(encode(answer)), "method": method,
                  "glb": None, "elapsedMs": 0, "evidence": ctx.inputs, "model": ctx.model}
        artifacts = {}
        if method != "simple" and boxes:
            artifacts = restricted("blender", {"boxes.json": encode(boxes)}, **options)
            result["glb"] = verify_artifact(artifacts, boxes)
        check(self._valid(ticket, ctx), "stale_fit")
        result["elapsedMs"] = max(1, round(1000*(time.monotonic()-start)))
        return encode(result), encode(answer), artifacts.get("edit.glb")

    def receive(self, ticket, *, timeout=200):
        with self._lock:
            check(ticket in self._pending, "missing_ticket")
            ctx, future = self._pending[ticket]
        check(self._valid(ticket, ctx), "stale_job")
        receipt, candidate, glb = future.result(timeout=timeout)
        output = parse(receipt), parse(candidate), glb
        check(self._valid(ticket, ctx), "stale_fit")
        return output

    def cancel(self, ticket):
        with self._lock:
            self._cancelled.add(ticket)
            self._pending.pop(ticket, None)

    def close(self):
        with self._lock:
            self._closed = True
            self._pending.clear()
        self._pool.shutdown(wait=True, cancel_futures=True)
