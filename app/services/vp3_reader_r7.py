"""Read-only, offline VP3M 1.0 and 1.1 audio profile. No downloader or file writer.

The host supplies a release-pinned root and trust snapshot independently of
the album. Only signed summaries are eligible for display. Evidence statements
are suppressed until a verified correction history is available.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import io
import re
import threading
import zlib
from dataclasses import dataclass

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

BLOCK = 262144
MAX_FILE = 256 << 20
LICENSE = 65536
SAMPLES = 1152
RATES = (44100, 48000)
BITRATE = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)


def require(ok, reason="invalid"):
    if not ok:
        raise ValueError(reason)


def digest(raw):
    return hashlib.sha256(raw).digest()


def integer(value, low=0, high=(1 << 53)-1):
    require(type(value) is int and low <= value <= high)
    return value


def binary(value, n):
    require(type(value) is bytes and len(value) == n)
    return value


def uid(value):
    require(binary(value, 16) != bytes(16))
    return value


def items(value, low, high=None):
    require(type(value) is list and low <= len(value) <= (low if high is None else high))
    return value


def text(value, limit=4096):
    require(type(value) is str and 0 < len(value.encode()) <= limit
            and not re.search(r"[\x00-\x08\x0b-\x1f]", value))
    return value


def _prefix(kind, n):
    integer(n)
    if n < 24:
        return bytes([kind+n])
    size = next(s for s in (1, 2, 4, 8) if n < 1 << (s*8))
    return bytes([kind+23+size.bit_length()])+n.to_bytes(size, "big")


def canonical(x):
    """Only the deterministic, positive-integer CBOR subset in section 03."""
    if x is None:
        return b"\xf6"
    if type(x) is int:
        return _prefix(0, x)
    if isinstance(x, (bytes, str)):
        raw = x.encode() if isinstance(x, str) else x
        return _prefix(96 if isinstance(x, str) else 64, len(raw))+raw
    require(type(x) is list)
    return _prefix(128, len(x))+b"".join(map(canonical, x))


def decode(raw):
    stream = io.BytesIO(raw)
    remaining = 262144

    def read(n):
        require(n <= len(raw)-stream.tell())
        return stream.read(n)

    def one(depth):
        nonlocal remaining
        remaining -= 1
        require(depth <= 20 and remaining >= 0)
        code = read(1)[0]
        if code == 246:
            return None
        kind, n = divmod(code, 32)
        require(kind in (0, 2, 3, 4) and n <= 27)
        if n >= 24:
            size = 1 << (n-24)
            n = integer(int.from_bytes(read(size), "big"))
            require(24 <= n if size == 1 else n >= 1 << (size*4))
        if kind == 0:
            return n
        if kind == 2:
            return read(n)
        if kind == 3:
            return text(read(n).decode())
        require(n <= remaining)
        return [one(depth+1) for _ in range(n)]

    result = one(1)
    require(stream.tell() == len(raw))
    return result


def _verify(public, signature, message):
    from cryptography.exceptions import InvalidSignature
    try:
        Ed25519PublicKey.from_public_bytes(binary(public, 32)).verify(binary(signature, 64), message)
    except InvalidSignature as exc:
        raise ValueError("signature") from exc


def _signed(record, kind, public):
    label, kid, body, signature = items(record, 4)
    require(label == kind and kid == digest(public)[:16] and items(body, 1, 32)[0] == 1)
    _verify(public, signature, canonical(["VP3/1/record", label, kid, body]))
    return body


class Trust:
    """Immutable snapshot from the installed reader. No import from a file picker."""
    def __init__(self, pinned_root, snapshot):
        require(0 < len(snapshot) <= 1 << 20)
        data = _signed(decode(snapshot), "trust", binary(pinned_root, 32))
        _, sequence, issued, entries = items(data, 4)
        self.fingerprint = digest(snapshot).hex()
        self.generation = integer(sequence, 1)
        self.issued = integer(issued)
        self.keys = {}
        for entry in items(entries, 1, 4096):
            kid, public, role, namespace, state = items(entry, 5)
            require(kid == digest(binary(public, 32))[:16] and public != pinned_root and kid not in self.keys)
            require(state in ("active", "retired", "compromised"))
            if role in ("publisher", "evidence"):
                uid(namespace)
            else:
                require(role in ("distribution", "purchase") and namespace is None)
            self.keys[kid] = (public, role, namespace, state)

    @classmethod
    def release_upgrade(cls, pinned_root, retained_snapshot, candidate):
        """Validate release inputs against the independently retained highest generation.

        This is an offline comparison. It never writes or replaces the installed pins.
        """
        previous = cls(pinned_root, retained_snapshot)
        successor = cls(pinned_root, candidate)
        if successor.generation == previous.generation:
            require(successor.fingerprint == previous.fingerprint, "trust_conflict")
            return successor
        require(successor.generation > previous.generation, "trust_rollback")
        for kid, prior in previous.keys.items():
            current = successor.keys.get(kid)
            require(current and current[:3] == prior[:3], "trust_history")
            if prior[3] == "compromised":
                require(current[3] == "compromised", "trust_history")
        return successor

    def public(self, kid, role, namespace=None):
        row = self.keys.get(binary(kid, 16))
        require(row and row[1:3] == (role, namespace) and row[3] != "compromised", "trust_required")
        return row[0]


def unlock(backup, secret):
    """Portable owner backup. The 43-character random secret never leaves this reader."""
    from Cryptodome.Protocol.DH import import_x25519_private_key
    require(36 < len(backup) <= 512 and backup[:8] == b"VP3B\x01\0\0\0", "locked")
    require(re.fullmatch(b"[a-zA-Z0-9_-]{43}", secret), "locked")
    key = base64.urlsafe_b64decode(secret+b"=")
    require(base64.urlsafe_b64encode(key) == secret+b"=", "locked")
    raw = AESGCM(key).decrypt(backup[8:20], backup[20:], b"VP3/1/backup"+backup[:20])
    v, listener, generation, sk, pk = items(decode(raw), 5)
    private = import_x25519_private_key(binary(sk, 32))
    require(v == 1 and private.public_key().export_key(format="raw") == pk, "locked")
    return uid(listener), integer(generation, 1), private, pk


def _license(envelope, user, h, binding, trust):
    from Cryptodome.Protocol import HPKE
    _, generation, private, pk = user
    require(envelope[:8] == b"VP3L\x01\0\0\0")
    try:
        box = HPKE.new(receiver_key=private, aead_id=HPKE.AEAD.AES256_GCM,
                       enc=envelope[8:40], info=b"VP3/1/license"+binding)
        plain = box.unseal(envelope[40:], auth_data=envelope[:8]+h)
    except (TypeError, ValueError) as exc:
        raise ValueError("locked") from exc
    # Once the envelope opened, the owner credential worked. A bad grant or
    # unavailable issuing authority cannot be repaired by retyping the secret.
    n = integer(int.from_bytes(plain[:4], "big"), 1, 65476)
    require(len(plain) == 65480 and not any(plain[4+n:]))
    record = items(decode(plain[4:4+n]), 4)
    body = items(_signed(record, "license", trust.public(record[1], "purchase")), 14)
    for i in (1, 2, 3, 4, 8):
        uid(body[i])
    for i in (5, 6, 7, 10, 13):
        binary(body[i], 32)
    integer(body[12])
    require(body[6] == binding and body[9] == generation and body[11] == 3)
    require(body[10] == digest(canonical(["VP3/1/holder", body[2], body[8], generation, pk])))
    return body


@dataclass(frozen=True)
class Asset:
    name: bytes
    kind: str
    size: int
    fingerprint: bytes
    detail: object
    packed: int
    hashes: list
    offset: int
    initial: int

    @property
    def samples(self):
        return self.detail[2]*SAMPLES-self.detail[3]-self.detail[4]


def _custom(rows):
    seen = set()
    for row in items(rows, 0, 64):
        key, value = items(row, 2)
        require(text(key, 128) not in seen)
        seen.add(key)
        text(value)


def _language(value):
    """RFC 5646 syntax only. Preserve the original case and require no online registry."""
    if value is None:
        return
    require(re.fullmatch(r"[A-Za-z]{1,8}(?:-[A-Za-z0-9]{1,8})*", text(value, 63)))
    tag = value.lower()
    if tag in ("en-gb-oed i-ami i-bnn i-default i-enochian i-hak i-klingon i-lux i-mingo "
               "i-navajo i-pwn i-tao i-tay i-tsu sgn-be-fr sgn-be-nl sgn-ch-de art-lojban "
               "cel-gaulish no-bok no-nyn zh-guoyu zh-hakka zh-min zh-min-nan zh-xiang").split():
        return
    primary, *tail = tag.split("-")
    if primary == "x":
        require(tail)
        return
    require(len(primary) >= 2)
    if len(primary) <= 3:
        for _ in range(3):
            if tail and re.fullmatch("[a-z]{3}", tail[0]):
                tail.pop(0)
    for field in ("[a-z]{4}", "[a-z]{2}|[0-9]{3}"):
        if tail and re.fullmatch(field, tail[0]):
            tail.pop(0)
    used = set()
    while tail and re.fullmatch("[0-9][a-z0-9]{3}|[a-z0-9]{5,8}", tail[0]):
        require(tail[0] not in used)
        used.add(tail.pop(0))
    while tail and tail[0] != "x":
        require(len(tail[0]) == 1 and tail[0] not in used)
        used.add(tail.pop(0))
        require(tail and len(tail[0]) >= 2)
        while tail and len(tail[0]) >= 2:
            tail.pop(0)
    require(not tail or len(tail) > 1)


class Album:
    """Seekable ciphertext input. Caller owns the handle and serializes access."""
    def __init__(self, stream, backup, secret, trust, *, retained_corrections=None, evidence_trust=None):
        self.stream = stream
        self._cursor = threading.Condition()
        self._busy = False
        self._audio_waiting = 0
        size = stream.seek(0, 2)
        require(48 < size <= MAX_FILE)
        h = self._read(0, 48)
        require(h[:12] == b"VP3M\r\n\x1a\n\x01\0\0\0" and h[40:] == bytes(8), "unsupported")
        d = integer(int.from_bytes(h[12:16], "big"), 17, (4 << 20)+16)
        end = integer(int.from_bytes(h[16:24], "big"), 113+d, MAX_FILE-LICENSE)
        require(size in (end, end+LICENSE))
        index, seal = self._read(48, d), self._read(48+d, 64)
        _verify(trust.public(h[24:40], "distribution"), seal, b"VP3/1/seal"+h+index)
        require(size != end, "claim_needed")
        self.binding = digest(h+index+seal)
        try:
            user = unlock(backup, secret)
        except Exception as exc:
            raise ValueError("locked") from exc
        license = _license(self._read(end, LICENSE), user, h, self.binding, trust)
        self.listener = user[0]
        self._cipher = AESGCM(license[13])
        directory = decode(self._cipher.decrypt(bytes(12), index, b"VP3/1/index"+h))
        v, self.unit, root, children, edition, storage, extensions = items(directory, 7)
        require(v == 1 and [self.unit, root] == license[2:4] and self.unit != root)
        require(digest(canonical(edition)) == license[5])
        manifest = items(items(edition, 4)[2], 11)
        _signed(edition, "edition", trust.public(edition[1], "publisher", uid(manifest[1])))
        _, _, edition_id, approved, kind, self.release, self.tracks, self.tabs, assets, origins, findings = manifest
        require(edition_id == license[4] and kind in ("single", "ep", "album"))
        self.approved = integer(approved)
        last = ""
        for row in items(extensions, 0, 16):
            name, blob = items(row, 2)
            require(re.fullmatch(r"[a-z0-9.-]{1,64}", name) and last < name)
            require(type(blob) is bytes and len(blob) <= 4096)
            last = name
        self.assets = self._layout(assets, storage, 112+d, end)
        self._structure(kind, root, children, origins, findings)
        # The signed asset inventory defines the album profile. The R7
        # application version and the binary header are separate identifiers.
        self.profile = "VP3M 1.1" if any(asset.kind == "mp4" for asset in self.assets.values()) else "VP3M 1.0"
        self.damaged = set()
        self._validate_media(h+index+seal, license[7])
        self.history = {}
        self.history_invalid = False
        self.evidence = {}
        self.evidence_gap = self.has_findings
        if retained_corrections is not None:
            from .vp3_evidence_r7 import resolve
            self.evidence, self.evidence_gap = resolve(
                self, evidence_trust or trust, h, user[2], retained_corrections, edition_id, origins, findings)


    def _read(self, offset, size, *, audio=False):
        # A waiting speaker gets the next cursor turn, even if an extras tab
        # immediately requests another chunk. No codec runs inside this gate.
        with self._cursor:
            self._audio_waiting += int(audio)
            try:
                self._cursor.wait_for(lambda: not self._busy and (audio or not self._audio_waiting))
                self._busy = True
            finally:
                self._audio_waiting -= int(audio)
        try:
            self.stream.seek(offset)
            return binary(self.stream.read(size), size)
        finally:
            with self._cursor:
                self._busy = False
                self._cursor.notify_all()

    def _layout(self, assets, storage, cursor, end):
        items(storage, len(items(assets, 1, 1024)))
        result = {}
        videos = 0
        total = images = pixels = other = facts = block = audio = 0
        for row, layout in zip(assets, storage):
            key, kind, size, sha, info = items(row, 5)
            name, method, packed, hashes = items(layout, 4)
            require(uid(key) == name and key not in result and method in (0, 1))
            total += integer(size, 1, 272 << 20)
            require(total <= 272 << 20)
            integer(packed, 1, size)
            if method:
                require(kind in ("text", "cues") and packed < size <= packed*64)
            else:
                require(size == packed)
            count = (packed+BLOCK-1)//BLOCK
            items(hashes, count)
            for sha256 in hashes:
                binary(sha256, 32)
            entry = Asset(key, kind, size, binary(sha, 32), info, packed, hashes, cursor, block+1)
            if kind == "mp3":
                audio += 1
                rate, channels, frames, start, tail, seeks = items(info, 6)
                require(rate in RATES and channels in (1, 2) and audio <= 40)
                integer(frames, 1, 300016)
                integer(start, 0, 8192)
                integer(tail, 0, 8192)
                integer(entry.samples, 1, rate*7200)
                require(items(seeks, 1, frames)[0] == [0, 0])
                for pos, seek in enumerate(seeks):
                    frame, pointer = items(seek, 2)
                    integer(frame, 0, frames-1)
                    integer(pointer, 0, size-1)
                    if pos:
                        require(0 < frame-seeks[pos-1][0] <= 400 and pointer > seeks[pos-1][1])
                require(frames-seeks[-1][0] <= 400)
            elif kind in ("text", "cues", "fact"):
                require(info is None)
                if kind == "fact":
                    facts += size
                    require(size <= 65536 and facts <= 8 << 20)
                else:
                    other += size
                    require(size <= 1 << 20 and other <= 8 << 20)
            elif kind == "mp4":
                # VP3M 1.1 optional extra. Authenticate without loading the
                # video into an output decoder or serving an asset URL.
                videos += 1
                width, height, duration, alt, captions = items(info, 5)
                require(videos <= 4 and size <= 24 << 20)
                require(integer(width, 1, 1920)*integer(height, 1, 1920) <= 2073600)
                integer(duration, 1, 300000)
                text(alt, 512)
                previous = 0
                for caption in items(captions, 0, 512):
                    start, stop, value = items(caption, 3)
                    integer(start, previous, duration-1)
                    previous = integer(stop, start+1, duration)
                    text(value, 512)
            elif kind in ("jpeg", "png"):
                w, height, alt, caption = items(info, 4)
                images += 1
                area = integer(w, 1, 4096)*integer(height, 1, 4096)
                pixels += area
                require(images <= 128 and area <= 8388608 and pixels <= 134217728 and size <= 8 << 20)
                text(alt)
                if caption is not None:
                    text(caption)
            else:
                raise ValueError("unsupported")
            result[key] = entry
            cursor += packed+16*count
            block += count
            require(block <= 2048 and cursor <= end)
        require(cursor == end)
        return result

    def _structure(self, kind, root, children, origins, findings):
        references, wrappers, triples = set(), {root}, {}
        self.cue_limits = {}
        track_count = len(items(self.tracks, 1, 40))
        if kind == "single":
            require(track_count == 1 and children == [])
        else:
            items(children, track_count)

        def ref(key, kinds):
            asset = self.assets.get(uid(key))
            require(asset and asset.kind in kinds)
            references.add(key)
            return asset

        def tabs(rows, samples=None):
            for row in items(rows, 0, 32):
                tag, label, language, value = items(row, 4)
                text(label, 128)
                _language(language)
                if tag == "photos":
                    for key in items(value, 1, 128):
                        ref(key, ("jpeg", "png"))
                elif tag == "video":
                    require(samples is None)
                    video = ref(value, ("mp4",))
                    require(not video.detail[4] or language is not None)
                elif tag in ("notes", "credits"):
                    ref(value, ("text",))
                elif tag == "lyrics":
                    if ref(value, ("text", "cues")).kind == "cues":
                        require(samples is not None)
                        self.cue_limits[value] = min(self.cue_limits.get(value, samples), samples)
                elif tag == "custom":
                    _custom(value)
                else:
                    raise ValueError("unsupported")

        title, artist, version, date, language, explicit, cover, description, custom = items(self.release, 9)
        text(title)
        text(artist)
        _language(language)
        if version is not None:
            text(version)
        if date is not None:
            require(datetime.date.fromisoformat(date).isoformat() == date)
        integer(explicit, 0, 1)
        if cover is not None:
            ref(cover, ("jpeg", "png"))
        if description is not None:
            ref(description, ("text",))
        _custom(custom)
        tabs(self.tabs)
        total_tabs = len(self.tabs)
        seen = set()
        # The least common multiple avoids losing fractions of samples.
        ticks = 0
        for position, track in enumerate(self.tracks):
            occurrence, content, revision, disc, number, label, suffix, audio, rows = items(track, 9)
            require(uid(occurrence) not in seen)
            seen.add(occurrence)
            integer(disc, 1, 255)
            integer(number, 1, 255)
            text(label)
            if suffix is not None:
                text(suffix)
            a = ref(audio, ("mp3",))
            ticks += a.samples*(7056000//a.detail[0])
            require(ticks <= 28800*7056000)
            tabs(rows, a.samples)
            total_tabs += len(rows)
            require(total_tabs <= 256)
            triples.setdefault((uid(content), uid(revision), audio), []).append(occurrence)
            if children:
                child = items(children[position], 6)
                require(uid(child[1]) not in wrappers and child == [1, child[1], root, self.unit, occurrence, 3])
                wrappers.add(child[1])

        total_parts = total_maps = 0
        for origin in items(origins, len(triples)):
            v, content, revision, key, status, occurrences, parts = items(origin, 7)
            require(v == 1 and status in ("complete", "partial", "unknown"))
            require(triples.pop((content, revision, key), None) == items(occurrences, 1, 40))
            graph = {}
            for part in items(parts, 1, 128):
                name, rev, role, source, standing, rate, count, parents, maps, actions = items(part, 10)
                total_parts += 1
                require(total_parts <= 2048 and uid(name) not in graph)
                uid(rev)
                text(role, 128)
                require(source in ("capture", "import", "sample", "synth", "generated", "mix", "unknown"))
                require(standing in ("documented", "declared", "unresolved", "unknown"))
                if rate is not None or count is not None:
                    integer(rate, 1, 384000)
                    integer(count, 1)
                edges = {}
                for parent in items(parents, 0, 32):
                    p, version = items(parent, 2)
                    require(uid(p) not in edges)
                    edges[p] = uid(version)
                graph[name] = (rev, edges)
                if maps is not None:
                    require(rate is not None)
                    for m in items(maps, 1, 256):
                        a, b, c, d, route = items(m, 5)
                        integer(b, integer(a)+1, count)
                        integer(d, integer(c)+1, self.assets[key].samples)
                        text(route, 128)
                        total_maps += 1
                        require(total_maps <= 8192)
                for action in items(actions, 0, 64):
                    text(action, 256)
            done = set()
            while len(done) < len(graph):
                ready = {k for k, (_, deps) in graph.items() if k not in done
                         and all(p in done and graph[p][0] == version for p, version in deps.items())}
                require(ready)
                done.update(ready)
        statements = set()
        self.has_findings = bool(findings)
        for finding in items(findings, 0, 512):
            statement, asset = items(finding, 2)
            require(uid(statement) not in statements and asset not in references)
            statements.add(statement)
            ref(asset, ("fact",))
        require(len(references) == len(self.assets))

    def _block(self, asset, i, factory=None):
        n = min(BLOCK, asset.packed-i*BLOCK)
        j = asset.initial+i
        offset = asset.offset+i*(BLOCK+16)
        if asset.kind == "mp3":
            ciphertext = self._read(offset, n+16, audio=True)
        else:
            # Yield the shared stream between short reads, then authenticate
            # the entire original block before decoding any part of the tab.
            chunk = 32 << 10
            ciphertext = b"".join(self._read(offset+at, min(chunk, n+16-at))
                                  for at in range(0, n+16, chunk))
        if factory is not None:
            factory.update(ciphertext)
        aad = b"VP3/1/block"+self.binding+j.to_bytes(4, "big")+n.to_bytes(4, "big")
        raw = self._cipher.decrypt(j.to_bytes(12, "big"), ciphertext, aad)
        require(digest(raw) == asset.hashes[i])
        return raw

    def _small(self, asset):
        require(asset.kind not in ("mp3", "mp4") and asset.name not in self.damaged)
        raw = b"".join(self._block(asset, i) for i in range(len(asset.hashes)))
        if asset.size != asset.packed:
            decoder = zlib.decompressobj()
            raw = decoder.decompress(raw, asset.size+1)
            require(decoder.eof and not decoder.unused_data and not decoder.unconsumed_tail)
        require(len(raw) == asset.size and digest(raw) == asset.fingerprint)
        if asset.kind == "text":
            return text(raw.decode(), 1 << 20)
        if asset.kind == "cues":
            last = 0
            lines = items(decode(raw), 1, 4096)
            for line in lines:
                start, end, label = items(line, 3)
                integer(start, last)
                last = integer(end, start+1, self.cue_limits[asset.name])
                text(label)
            return lines
        if asset.kind == "fact":
            return items(decode(raw), 4)  # Evidence authority is verified separately.
        return _picture(raw, asset)

    def _validate_media(self, sealed, expected):
        from cryptography.exceptions import InvalidTag
        import av
        factory = hashlib.sha256(sealed)
        localized = False
        for a in self.assets.values():
            asset_digest = hashlib.sha256()
            for i in range(len(a.hashes)):
                try:
                    asset_digest.update(self._block(a, i, factory))
                except (ValueError, InvalidTag):
                    localized = True
                    self.damaged.add(a.name)
            if a.name in self.damaged:
                continue
            try:
                if a.kind == "mp4":
                    require(asset_digest.digest() == a.fingerprint)
                elif a.kind == "mp3":
                    require(asset_digest.digest() == a.fingerprint)
                    # Headers alone cannot prove that the payload decodes. Test once
                    # per asset, including frames removed by the final trim.
                    for _ in self._decoded(a, 0, 0, validate=True):
                        pass
                else:
                    self._small(a)
            except (ValueError, OSError, zlib.error, InvalidTag, av.error.FFmpegError):
                self.damaged.add(a.name)
        require(localized or factory.digest() == expected, "unlocalized_damage")

    def _frames(self, asset, first, pointer, *, validate=False):
        rate, channels, frames, _, _, seeks = asset.detail
        offset = pointer
        chunk = memoryview(b"")
        block = -1
        pos = 0

        def read(count):
            nonlocal offset, chunk, block
            require(offset+count <= asset.size)
            buf = bytearray()
            while len(buf) < count:
                i, part = divmod(offset, BLOCK)
                if block != i:
                    chunk = memoryview(self._block(asset, i))
                    block = i
                n = min(count-len(buf), len(chunk)-part)
                require(n > 0)
                buf.extend(chunk[part:part+n])
                offset += n
            return bytes(buf)

        for index in range(first, frames):
            begin = offset
            head = read(4)
            require(head[0] == 255 and head[1] & 254 == 250 and head[3] & 3 != 2)
            kbps = BITRATE[head[2] >> 4]
            require(kbps and (head[2] >> 2 & 3) == RATES.index(rate))
            require(channels == (1 if head[3] >> 6 == 3 else 2))
            length = 144000*kbps//rate+(head[2] >> 1 & 1)
            packet = head+read(length-4)
            if validate and pos < len(seeks) and seeks[pos][0] == index:
                side = 4 if head[1] & 1 else 6
                require(seeks[pos][1] == begin and int.from_bytes(packet[side:side+2], "big") >> 7 == 0)
                pos += 1
            yield index, packet
        require(offset == asset.size and (not validate or pos == len(seeks)))

    def audio(self, track):
        return self.assets[self.tracks[integer(track, 0, len(self.tracks)-1)][7]]

    def _decoded(self, asset, first, pointer, *, validate=False):
        import av
        import numpy as np

        rate, channels = asset.detail[:2]
        codec = av.CodecContext.create("mp3float", "r")
        codec.options = {"err_detect": "explode"}
        for index, packet in self._frames(asset, first, pointer, validate=validate):
            decoded = codec.decode(av.Packet(packet))
            require(len(decoded) == 1)
            frame = decoded[0]
            require(not frame.is_corrupt and frame.samples == SAMPLES and frame.sample_rate == rate
                    and len(frame.layout.channels) == channels and frame.format.name == "fltp")
            signal = frame.to_ndarray()
            require(np.isfinite(signal).all())
            yield index, signal

    def pcm(self, track, sample=0):
        """Stream one verified MPEG frame at a time. No demux or automatic trim."""
        from bisect import bisect_right
        import numpy as np

        a = self.audio(track)
        require(a.name not in self.damaged, "damaged_track")
        _, _, frames, start, end, seeks = a.detail
        target = start+integer(sample, 0, a.samples-1)
        preroll = max(0, target//SAMPLES-10)
        first, pointer = seeks[bisect_right(seeks, preroll, key=lambda x: x[0])-1]
        for index, signal in self._decoded(a, first, pointer):
            left = max(0, target-index*SAMPLES)
            right = min(SAMPLES, (frames-index)*SAMPLES-end)
            if right > left:
                yield np.clip(np.rint(signal[:, left:right].T*32768), -32768, 32767).astype("<i2").tobytes()


def _picture(raw, asset):
    """Allow only passive baseline images. Do not return original image bytes."""
    from PIL import Image
    with Image.open(io.BytesIO(raw), formats=("JPEG", "PNG")) as image:
        require(image.size == tuple(asset.detail[:2]) and not getattr(image, "is_animated", False))
        if asset.kind == "png":
            require(image.format == "PNG" and raw[24] == 8 and raw[25] in (2, 6) and raw[28] == 0)
            offset = 8
            chunks = set()
            while offset < len(raw):
                n = int.from_bytes(raw[offset:offset+4], "big")
                name = raw[offset+4:offset+8]
                require(n <= len(raw)-offset-12)
                require(name in (b"IHDR", b"IDAT", b"IEND", b"sRGB", b"gAMA", b"cHRM"))
                require(name == b"IDAT" or name not in chunks)
                require(b"IDAT" not in chunks or name in (b"IDAT", b"IEND"))
                require(zlib.crc32(raw[offset+4:offset+8+n]) ==
                        int.from_bytes(raw[offset+8+n:offset+12+n], "big"))
                chunks.add(name)
                offset += n+12
                if name == b"IEND":
                    require(n == 0 and b"IDAT" in chunks)
                    break
            require(offset == len(raw) and raw[-8:-4] == b"IEND")
        else:
            require(image.format == "JPEG" and image.mode in ("L", "RGB") and not image.info.get("progressive")
                    and image.bits == 8 and "comment" not in image.info and raw.find(b"\xff\xd9") == len(raw)-2)
            require(all(label == "APP0" and data.startswith(b"JFIF\0") and len(data) == 14
                        and data[-2:] == b"\0\0" for label, data in image.applist))
            # A sequential extended frame is not baseline, even at 8 bits.
            # Walk the marker lengths so image payload bytes never act as markers.
            offset = 2
            while offset < len(raw):
                require(raw[offset] == 255 and offset+4 <= len(raw))
                if raw[offset+1] == 255:
                    offset += 1
                    continue
                if raw[offset+1] == 0xc0:
                    break
                require(raw[offset+1] in (0xe0, 0xdb, 0xc4, 0xdd))
                size = int.from_bytes(raw[offset+2:offset+4], "big")
                require(size >= 2)
                offset += 2+size
            require(offset < len(raw))
        image.thumbnail((1280, 1280))
        output = io.BytesIO()
        image.convert("RGBA" if image.mode == "RGBA" else "RGB").save(output, "PNG")
        return output.getvalue()
