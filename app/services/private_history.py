"""Full, isolated recovery points for complete H2 projections.

The caller owns the live writer and the current deletion/permission check. No
automatic activation, destination discovery, grants, upload or live SQL writes.
Keep the latest receipt independently of the destination to detect rollback.
Only callers with separately established UTC time may supply an epoch.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from base64 import b64encode
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import struct
from typing import Callable, Iterator

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .component_packages import safe_path
from .restore_io import move, sync_dir

_MAGIC = b"VP3H2\0"
_CATALOG = "history.vp3h"
_LIMIT = 512 * 1024 * 1024
_INDEX_LIMIT = 16 * 1024 * 1024
_RESERVE = 32 * 1024 * 1024
_HEX = re.compile(r"[0-9a-f]{64}")
_RECORD = re.compile(r"records/([A-Za-z0-9_-]{1,160})\.json")
_FILE = re.compile(r"files/([A-Za-z0-9_-]{1,160})/[A-Za-z0-9_-]{1,160}\.bin")


class HistoryError(RuntimeError):
    """No source file or trusted version should be discarded after this error."""


def _json(value: object) -> bytes:
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _epoch(value: object) -> bool:
    return type(value) is int and 0 <= value < 253402300800


def _owner(value: str) -> bytes:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise HistoryError("An explicit owner is required.")
    return sha256(value.encode("utf-8")).digest()


def _seal(key: bytes, scope: bytes, data: bytes) -> bytes:
    nonce = secrets.token_bytes(12)
    return nonce + AESGCM(key).encrypt(nonce, data, _MAGIC + scope)


def _open(key: bytes, scope: bytes, data: bytes) -> bytes:
    try:
        return AESGCM(key).decrypt(data[:12], data[12:], _MAGIC + scope)
    except (InvalidTag, ValueError) as exc:
        raise HistoryError("Wrong owner, missing key or damaged recovery data.") from exc


def _group(name: str) -> str:
    if name == "inventory.json":
        return "@inventory"
    try:
        safe_path(name)
    except (TypeError, ValueError) as exc:
        raise HistoryError("Invalid member name.") from exc
    match = _RECORD.fullmatch(name) or _FILE.fullmatch(name)
    if not match:
        raise HistoryError("Only the private record projection and its attached files are eligible.")
    return match[1]


def _check_files(files: dict[str, bytes]) -> None:
    if (len(files) > 100_000 or any(not isinstance(n, str) for n in files)
            or len({name.casefold() for name in files}) != len(files)):
        raise HistoryError("Ambiguous or oversized inventory.")
    size = 0
    for name, payload in files.items():
        if (type(payload) is not bytes or
                (name != "inventory.json" and f"records/{_group(name)}.json" not in files)):
            raise HistoryError("Expected immutable records and complete file groups.")
        size += len(payload)
        if size > _LIMIT:
            raise HistoryError("Recovery point exceeds the supported size. Retain the source.")


def _ledger(files: dict[str, bytes], owner: bytes, expiries: dict) -> set[str]:
    """Check the complete file inventory against the private ledger projection."""
    if "inventory.json" not in files:
        return set()
    try:
        manifest = json.loads(files["inventory.json"])
        if set(manifest) != {"vault", "generation", "permission", "head", "withdrawn", "sequence"}:
            raise HistoryError("Unrecognized private recovery inventory.")
        withdrawn = set(manifest["withdrawn"])
        attached = set()
        for name, payload in files.items():
            if not _RECORD.fullmatch(name):
                continue
            item = json.loads(payload)
            key = _group(name)
            receipt = item["receipt"]
            if (key in withdrawn or receipt["record"] != key or _owner(receipt["owner"]) != owner
                    or receipt["kind"] == "purchase" or receipt["deleted"]):
                raise HistoryError("Private record is outside the allowed projection.")
            if "operation" in receipt:
                from .private_store import _json as canonical
                original = item["record"] | {"files": {
                    slot: b64encode(files[f"files/{key}/{slot}.bin"]).decode("ascii") for slot in item["links"]}}
                metadata = {k: v for k, v in receipt.items() if k != "head"}
                if (receipt["vault"] != manifest["vault"] or receipt["sequence"] > manifest["sequence"]
                        or receipt["generation"] > manifest["generation"]
                        or receipt["permission"] > manifest["permission"]
                        or sha256(canonical(original)).hexdigest() != receipt["digest"]
                        or sha256(canonical(metadata)).hexdigest() != receipt["head"]):
                    raise HistoryError("Linked content does not match its receipt.")
            attached.update(f"files/{key}/{slot}.bin" for slot in item["links"])
            if receipt["expires_at"] is not None and expiries.get(name) != receipt["expires_at"]:
                raise HistoryError("Private expiry evidence is missing.")
        if attached != {name for name in files if _FILE.fullmatch(name)}:
            raise HistoryError("Private member inventory is incomplete.")
        return withdrawn
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise HistoryError("Invalid private recovery inventory.") from exc


def _directory(path: Path) -> tuple[int, int]:
    if not path.is_absolute() or ".." in path.parts:
        raise HistoryError("Use an existing absolute storage location.")
    for parent in (*reversed(path.parents), path):
        info = parent.lstat()
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise HistoryError("Redirected storage is not eligible.")
    return info.st_dev, info.st_ino


def _stat(path: Path) -> os.stat_result:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise HistoryError("Redirected recovery file.")
    return info


def _blob(path: Path, limit: int) -> bytes:
    info = _stat(path)
    if not 0 < info.st_size <= limit:
        raise HistoryError("Invalid recovery file size.")
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise HistoryError("Recovery file was replaced.")
        data = stream.read(info.st_size + 1)
    if len(data) != info.st_size:
        raise HistoryError("Recovery file changed.")
    return data


def _install(path: Path, data: bytes, *, replace: bool = False) -> None:
    # The temporary file contains authenticated ciphertext only. A crash before
    # catalog publication leaves an unreferenced, never automatically used file.
    tmp = path.with_name("." + secrets.token_hex(16) + ".staging")
    with tmp.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    if _blob(tmp, len(data)) != data:
        raise HistoryError("Storage verification failed.")
    move(tmp, path, replace=replace)


def retained_ids(points: list[dict], now: int) -> set[str]:
    """Keep the most recent fully verified source checkpoint in each UTC bucket."""
    if not _epoch(now):
        raise HistoryError("A trusted retention clock is required.")
    current = datetime.fromtimestamp(now, timezone.utc)
    month = current.year * 12 + current.month
    buckets = {}
    for item in sorted(points, key=lambda p: (p["covered_at"], p["sequence"])):
        timestamp = item["covered_at"]
        if timestamp > now:
            raise HistoryError("Time moved backward. Leave history intact.")
        utc = datetime.fromtimestamp(timestamp, timezone.utc)
        for interval, count in ((300, 288), (3600, 168), (86400, 30), (604800, 12)):
            # A partial newest interval cannot shorten the preceding window.
            offset = 3 * 86400 if interval == 604800 else 0  # ISO weeks start Monday.
            if now - timestamp <= interval * count:
                buckets[interval, (timestamp + offset) // interval] = item["id"]
        ordinal = utc.year * 12 + utc.month
        if month - ordinal <= 12:
            buckets["month", ordinal] = item["id"]
    return set(buckets.values())


class PrivateHistory:
    """Single-owner backup target. Keys come from the independent recovery kit."""

    def __init__(self, directory: Path, owner: str, keys: dict[int, bytes], *, rehearsal: bool = False):
        self.root = Path(directory)
        self.identity = _directory(self.root)
        self._owner = _owner(owner)
        self._keys = dict(keys)
        if (not self._keys or any(type(v) is not int or not 0 < v < 2**32 or
                                  type(k) is not bytes or len(k) != 32 for v, k in self._keys.items())
                or len(set(self._keys.values())) != len(self._keys)):
            raise HistoryError("Supply distinct 32-byte recovery keys and positive versions.")
        self.rehearsal = rehearsal
        self._last = None

    def _key(self, version: int) -> bytes:
        if type(version) is not int or version not in self._keys:
            raise HistoryError("Required recovery key version unavailable. Preserve the encrypted copy.")
        return self._keys[version]

    @contextmanager
    def _writer(self) -> Iterator[None]:
        if _directory(self.root) != self.identity:
            raise HistoryError("Recovery destination changed.")
        lock = self.root / ".history.lock"
        try:
            _stat(lock)
        except FileNotFoundError:
            pass
        with lock.open("a+b") as stream:
            if not os.path.samestat(_stat(lock), os.fstat(stream.fileno())):
                raise HistoryError("Recovery lock changed.")
            try:
                if os.name == "nt":
                    import msvcrt
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise HistoryError("Recovery writer is busy.") from exc
            yield

    def _catalog(self, latest: dict | None) -> dict:
        if _directory(self.root) != self.identity:
            raise HistoryError("Recovery destination changed.")
        if latest is None:
            if any(f.name != ".history.lock" for f in self.root.iterdir()):
                raise HistoryError("An independent latest receipt is required for an existing history.")
            return {"points": [], "active": {}, "deleted": {}, "verified": None,
                    "missed_windows": 0, "last_gap": None}
        data = _blob(self.root / _CATALOG, _INDEX_LIMIT)
        version = latest["key_version"]
        catalog = json.loads(_open(self._key(version), b"index" + self._owner, data))
        if catalog["points"][-1] != latest or latest["rehearsal"] != self.rehearsal:
            raise HistoryError("Stale recovery receipt or substituted destination.")
        return catalog

    def _publish(self, catalog: dict) -> None:
        key = self._key(catalog["points"][-1]["key_version"])
        data = _seal(key, b"index" + self._owner, _json(catalog))
        if len(data) > _INDEX_LIMIT:
            raise HistoryError("Recovery index is full. Keep all points.")
        if _directory(self.root) != self.identity:
            raise HistoryError("Recovery volume changed before confirmation.")
        _install(self.root / _CATALOG, data, replace=True)
        if self._catalog(catalog["points"][-1]) != catalog:
            raise HistoryError("Recovery catalog write not confirmed.")

    def _path(self, receipt: dict) -> Path:
        if not _HEX.fullmatch(receipt["id"]):
            raise HistoryError("Invalid recovery point identifier.")
        return self.root / (receipt["id"] + ".vp3h")

    def _decode(self, receipt: dict) -> tuple[dict[str, bytes], dict]:
        data = _blob(self._path(receipt), _LIMIT + _INDEX_LIMIT + 64)
        if sha256(data).hexdigest() != receipt["id"]:
            raise HistoryError("Damaged or substituted recovery point.")
        clear = _open(self._key(receipt["key_version"]), b"point" + self._owner, data)
        offset = 4 + int.from_bytes(clear[:4], "big")
        if offset > len(clear) or offset > _INDEX_LIMIT + 4:
            raise HistoryError("Incomplete point metadata.")
        header = json.loads(clear[4:offset])
        if header["receipt"] != {k: v for k, v in receipt.items() if k != "id"}:
            raise HistoryError("Receipt does not match the protected inventory.")
        output = {}
        for name, size, expected in header["members"]:
            payload = clear[offset:offset + size]
            if len(payload) != size or sha256(payload).hexdigest() != expected:
                raise HistoryError("Invalid recovery member.")
            output[name] = payload
            offset += size
        if offset != len(clear):
            raise HistoryError("Unexpected recovery data.")
        _check_files(output)
        return output, header["expires_at"]

    def capture(self, files: dict[str, bytes], head: str, *, key_version: int, covered_at: int,
                now: int, source: Path, previous: dict | None = None,
                expires_at: dict[str, int] | None = None,
                prepare_kit: Callable[[bytes], None] | None = None, unlock: bytes | None = None) -> dict:
        """Capture one complete immutable projection. Never infer a checkpoint from wall time."""
        origin = Path(source)
        if self.root.is_relative_to(origin) or origin.is_relative_to(self.root):
            raise HistoryError("Backup and live roots must be separate.")
        src = _directory(origin)
        independent_volume = src[0] != self.identity[0]
        if not independent_volume and not self.rehearsal:
            raise HistoryError("Use another volume for independent recovery.")
        if not _epoch(now) or not _epoch(covered_at) or covered_at > now:
            raise HistoryError("Untrusted source coverage time.")
        if not isinstance(head, str) or not head or len(head) > 256:
            raise HistoryError("A committed source head is required.")
        key = self._key(key_version)
        files = dict(files)
        _check_files(files)
        expiries = dict(expires_at or {})
        if any(n not in files or not _epoch(t) or t <= now for n, t in expiries.items()):
            raise HistoryError("Expired or unknown input. Refresh the projection.")
        withdrawn = _ledger(files, self._owner, expiries)
        ledger = None
        if "inventory.json" in files:
            ledger = json.loads(files["inventory.json"])
            if head != sha256(_json({k: sha256(v).hexdigest() for k,v in files.items()})).hexdigest():
                raise HistoryError("Private projection changed after capture.")
        members = [[n, len(data), sha256(data).hexdigest()] for n, data in sorted(files.items())]
        size = sum(row[1] for row in members)
        with self._writer():
            prior = previous if previous is not None else self._last
            catalog = self._catalog(prior)
            if prior and (prior["recorded_at"] > now or prior["covered_at"] > covered_at
                          or prior["key_version"] > key_version):
                raise HistoryError("Clock, key or source rollback. Check the current writer.")
            baseline = catalog.get("ledger")
            if baseline and (not ledger or ledger["vault"] != baseline["vault"]
                    or any(ledger[k] < baseline[k] for k in ("generation", "permission", "sequence"))
                    or not set(baseline["withdrawn"]).issubset(withdrawn)
                    or (ledger["sequence"] == baseline["sequence"] and ledger["head"] != baseline["head"])):
                raise HistoryError("Stale or conflicting private ledger. Keep the current checkpoint.")
            catalog["ledger"] = ledger
            sequence = prior["sequence"] + 1 if prior else 1
            active = catalog["active"]
            for identifier in withdrawn:
                catalog["deleted"][identifier] = sequence
            for name in active.keys() - files.keys():
                catalog["deleted"][_group(name)] = sequence
            for name in files:
                if active.get(name) is not None:
                    expiries[name] = min(expiries.get(name, active[name]), active[name])
                    if expiries[name] <= now:
                        raise HistoryError("An expired record cannot be extended.")
            content = sha256(_json([members, expiries])).hexdigest()
            if prior and prior["head"] == head and prior["inventory"] != content:
                raise HistoryError("One committed head cannot describe conflicting revisions.")
            receipt = {"head": head, "key_version": key_version, "inventory": content,
                       "sequence": sequence, "covered_at": covered_at, "recorded_at": now,
                       "parent": prior["id"] if prior else None, "different_volume": independent_volume,
                       "rehearsal": self.rehearsal}
            metadata = _json({"receipt": receipt, "members": members, "expires_at": expiries})
            if len(metadata) > _INDEX_LIMIT or shutil.disk_usage(self.root).free < (
                    size + len(metadata) + 2 * _INDEX_LIMIT + _RESERVE):
                raise HistoryError("Insufficient recovery capacity. Keep the last usable copy.")
            payload = struct.pack(">I", len(metadata)) + metadata + b"".join(files[n] for n, _, _ in members)
            blob = _seal(key, b"point" + self._owner, payload)
            receipt["id"] = sha256(blob).hexdigest()
            _install(self._path(receipt), blob)
            del payload, blob
            if self._decode(receipt) != (files, expiries) or _directory(origin) != src:
                raise HistoryError("Recovery checkpoint not confirmed.")
            previous_time = prior["covered_at"] if prior else covered_at
            if now - previous_time > 300:
                catalog["missed_windows"] += 1
                catalog["last_gap"] = {"covered_at": previous_time, "observed_at": now}
            catalog["active"] = {name: expiries.get(name) for name in files}
            catalog["points"].append(receipt)
            # Keep both old and incoming owner kits until the authenticated
            # catalog is durable. A crash at either boundary remains recoverable.
            if prepare_kit is not None:
                prepare_kit(self._encode_kit(catalog, unlock))
            self._publish(catalog)
            self._last = dict(receipt)
            return receipt

    def recover(self, receipt: dict, *, latest: dict, now: int, revoked: tuple[str, ...] = ()) -> dict[str, bytes]:
        """Open isolated bytes. Require current authority again before any installation."""
        catalog = self._catalog(latest)
        if not _epoch(now) or now < latest["recorded_at"] or receipt not in catalog["points"]:
            raise HistoryError("Unknown time or untrusted recovery point.")
        files, expiries = self._decode(receipt)
        excluded = set(revoked)
        for name in files:
            group = _group(name)
            if name not in catalog["active"] or catalog["deleted"].get(group, 0) > receipt["sequence"]:
                excluded.add(group)
            if any(deadline is not None and now >= deadline for deadline in
                   (expiries.get(name), catalog["active"].get(name))):
                excluded.add(group)
        result = {n: data for n, data in files.items() if _group(n) not in excluded}
        if self._catalog(latest) != catalog:
            raise HistoryError("Authority changed during recovery.")
        return result

    def verify_restore(self, receipt: dict, *, latest: dict, now: int, expected: dict[str, bytes]) -> None:
        """Rehearse recovery against a separately retained expected projection."""
        if self.recover(receipt, latest=latest, now=now) != expected:
            raise HistoryError("Independent comparison failed.")
        with self._writer():
            catalog = self._catalog(latest)
            catalog["verified"] = {"id": receipt["id"], "at": now}
            self._publish(catalog)

    def consolidate(self, *, latest: dict, now: int) -> int:
        """Only remove previously referenced, superseded, self-contained ciphertext."""
        with self._writer():
            catalog = self._catalog(latest)
            verified = catalog["verified"]
            if (not verified or verified["id"] != latest["id"] or not _epoch(now) or now < verified["at"]):
                raise HistoryError("Verify a newer restore and trusted time before cleanup.")
            keep = retained_ids(catalog["points"], now) | {latest["id"]}
            # No changes unless every point and historical key is verified.
            for point in catalog["points"]:
                self._decode(point)
            retire = [p for p in catalog["points"] if p["id"] not in keep]
            if not retire:
                return 0
            catalog["points"] = [p for p in catalog["points"] if p["id"] in keep]
            self._publish(catalog)
            for point in retire:
                self._path(point).unlink()
            sync_dir(self.root)
            return len(retire)

    def status(self, *, latest: dict, now: int | None) -> dict:
        """Verify complete point coverage. A missing key or unreadable file is never fresh."""
        catalog = self._catalog(latest)
        healthy, failed = [], []
        for point in catalog["points"]:
            try:
                self._decode(point)
                healthy.append(point)
            except (HistoryError, OSError):
                failed.append(point["id"])
        trusted = _epoch(now) and now >= latest["recorded_at"]
        age = now - healthy[-1]["covered_at"] if trusted and healthy else None
        return {"age_seconds": age, "overdue": None if age is None else age > 300,
                "oldest_age_seconds": now - healthy[0]["covered_at"] if trusted and healthy else None,
                "usable_points": len(healthy), "unavailable": failed,
                "required_key_versions": sorted({p["key_version"] for p in catalog["points"]}),
                "verified_restore": catalog["verified"], "missed_windows": catalog["missed_windows"],
                "last_gap": catalog["last_gap"], "protection_certified": False}

    def export_kit(self, *, latest: dict, unlock: bytes) -> bytes:
        """Return an encrypted, owner-held kit. Store it and the unlock key separately."""
        return self._encode_kit(self._catalog(latest), unlock)

    def _encode_kit(self, catalog: dict, unlock: bytes) -> bytes:
        latest = catalog["points"][-1]
        versions = {p["key_version"] for p in catalog["points"]}
        if type(unlock) is not bytes or len(unlock) != 32 or unlock in self._keys.values():
            raise HistoryError("Use a distinct random 32-byte owner unlock key.")
        data = {"latest": latest, "keys": {v: self._key(v).hex() for v in versions}}
        return _MAGIC + _seal(unlock, b"kit" + self._owner, _json(data))

    @classmethod
    def from_kit(cls, directory: Path, owner: str, kit: bytes, unlock: bytes, *,
                 rehearsal: bool = False) -> tuple[PrivateHistory, dict]:
        if not kit.startswith(_MAGIC) or len(kit) > _INDEX_LIMIT or len(unlock) != 32:
            raise HistoryError("Invalid recovery kit.")
        data = json.loads(_open(unlock, b"kit" + _owner(owner), kit[len(_MAGIC):]))
        history = cls(directory, owner, {int(v): bytes.fromhex(k) for v, k in data["keys"].items()},
                      rehearsal=rehearsal)
        latest = data["latest"]
        history._catalog(latest)
        return history, latest
