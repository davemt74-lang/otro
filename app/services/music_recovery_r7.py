"""HomeServer retention of an already-issued personal music unit.

This local service accepts a manifest from the trusted issuance adapter.
An installed offline reader must independently verify the owner grant.
Nothing in an archive runs as code or confers authority by itself. No
ordinary restore can publish this vault.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re

from ..config import settings
from . import private_store as storage


# Exact, bounded roles. No session, pairing, account, signing or unlock keys.
_REQUIRED = {"personal.vp3", "owner.vp3b", "reader", "decoder", "trust", "incident"}
_OPTIONAL = {"corrections"}
_BLOCK = 1024 * 1024


@dataclass(frozen=True)
class Issued:
    seller: str
    order: str
    line: str
    ordinal: int
    unit: str
    listener: str

    def dispatch(self):
        for item in (self.seller,self.order,self.line,self.unit,self.listener):
            storage._identifier(item)
        if not storage._number(self.ordinal):
            raise storage.Refused("positive_copy_number_required")
        return storage._digest(storage._json([self.seller,self.order,self.line,self.ordinal]))


@dataclass(frozen=True)
class Manifest:
    issued: Issued
    revision: int
    # Sorted, immutable tuples of (role, size, SHA-256) from an independent
    # approved receipt. Never trust hashes reconstructed from the archive.
    members: tuple[tuple[str,int,str], ...]

    def verify(self):
        if (type(self.issued) is not Issued or not storage._number(self.revision)
                or type(self.members) is not tuple or not 6 <= len(self.members) <= 7):
            raise storage.Refused("invalid_kit")
        self.issued.dispatch()
        names = set()
        for role,size,sha in self.members:
            if (role in names or role not in _REQUIRED|_OPTIONAL or not 0 < storage._number(size) <= 256*_BLOCK
                    or type(sha) is not str or not re.fullmatch("[a-f0-9]{64}",sha)):
                raise storage.Refused("invalid_member")
            names.add(role)
        if (not _REQUIRED <= names or self.members != tuple(sorted(self.members))
                or sum(item[1] for item in self.members) > 512*_BLOCK):
            raise storage.Refused("incomplete_kit")

    def fingerprint(self):
        self.verify()
        return storage._digest(storage._json([vars(self.issued),self.revision,self.members]))


def _framing(files):
    # Only classify the outer lengths/version. Neither these checks nor a
    # successful digest comparison establish readable media or a valid license.
    personal = files["personal.vp3"]
    backup = files["owner.vp3b"]
    length = int.from_bytes(personal[16:24],"big")
    directory = int.from_bytes(personal[12:16],"big")
    if (personal[:12] != b"VP3M\r\n\x1a\n\x01\0\0\0" or personal[40:48] != bytes(8)
            or not 17 <= directory <= 4194320 or not 112+directory < length <= 268369920
            or len(personal) != length+65536 or personal[length:length+8] != b"VP3L\x01\0\0\0"
            or not 36 < len(backup) <= 512 or backup[:8] != b"VP3B\x01\0\0\0"):
        raise storage.Refused("unrecognized_personal_kit")


def _check(manifest, files):
    if (type(files) is not dict or set(files) != {item[0] for item in manifest.members}
            or any(type(files[k]) is not bytes or len(files[k]) != size or storage._digest(files[k]) != sha
                   for k,size,sha in manifest.members)):
        raise storage.Unavailable("incomplete_kit")
    _framing(files)


@dataclass(frozen=True)
class ReaderEvidence:
    """Only an independently trusted local reader may return this evidence."""
    fingerprint: str
    listener: str
    installation: str
    verified_file: bool
    owner_unlocked: bool
    decoded: bool
    disconnected_restart: bool
    clean_restore: bool


def _status(verified=False, local=False, cold=False, independent=False):
    return dict(bytes_complete=True, file_verified=verified, local_playback=local,
                available_offline=cold, backup_verified=independent, remote_grants=False)


class MusicKit:
    """Dedicated location and independently supplied archive key, outside app replacement.

    The local controller owns both callbacks. authorize() checks the current
    dispatch receipt and intended recipient, including while offline. owner()
    checks current explicit local approval for this installation. Neither is a
    request field. The .vp3b unlock secret stays with the local reader.
    """

    def __init__(self, root, listener, key, *, authorize, owner):
        self.root = Path(root)
        if (not callable(authorize) or not callable(owner) or 'private-r7' not in self.root.parts
                or self.root.is_relative_to(settings.data_dir.resolve())):
            raise storage.Refused("independent_owner_location_required")
        self.identity = storage._safe(self.root,directory=True)
        self.store = storage.PrivateStore(self.root,listener,key)
        self.authorize = authorize
        self.owner = owner

    def _validate(self, m):
        if (type(m) is not Manifest or storage._safe(self.root,directory=True) != self.identity
                or m.issued.listener != self.store.owner or self.authorize(m) is not True):
            raise storage.Refused("owner_kit_locked")
        return m.fingerprint()

    def _member(self,db,sha,size):
        value = bytearray()
        for offset in range(0,size,_BLOCK):
            block = self.store._get(db,f"music:{sha}:{offset}")
            if len(block) != min(_BLOCK,size-offset):
                raise storage.Unavailable("invalid_member")
            value.extend(block)
        return bytes(value)

    def _read(self,db,m):
        files = {role:self._member(db,sha,size) for role,size,sha in m.members}
        _check(m,files)
        return files

    def retain(self, manifest, files, *, initialize=False):
        """Idempotent sale delivery. Corrections append a new retained generation."""
        fingerprint = self._validate(manifest)
        files = dict(files)
        _check(manifest,files)
        issued = manifest.issued
        slot = "unit:"+issued.dispatch()
        media = storage._digest(files["personal.vp3"])
        with storage._open(self.root,create=initialize,write=True) as db:
            if initialize:
                self.store._put(db,"archive",b"r7.music.1")
            if self.store._get(db,"archive") != b"r7.music.1":
                raise storage.Refused("unknown_archive")
            if db.execute("SELECT 1 FROM sealed WHERE slot=?",(slot,)).fetchone():
                last = json.loads(self.store._get(db,slot))
                if (last["unit"] != issued.unit or last["media"] != media
                        or manifest.revision < last["revision"]
                        or (manifest.revision == last["revision"] and last["fingerprint"] != fingerprint)
                        or last["corrected"] and "corrections" not in files):
                    raise storage.Refused("issued_unit_conflict")
            # A second order cannot reuse an existing issued unit.
            self.store._put(db,"dispatch:"+storage._digest(issued.unit.encode()),slot.encode())
            for role,size,sha in manifest.members:
                for offset in range(0,size,_BLOCK):
                    self.store._put(db,f"music:{sha}:{offset}",files[role][offset:offset+_BLOCK])
            self.store._put(db,"receipt:"+fingerprint,storage._json(manifest.members))
            self.store._put(db,slot,storage._json(dict(unit=issued.unit,media=media,
                revision=manifest.revision,fingerprint=fingerprint,
                corrected="corrections" in files)),mutable=True)
            self._validate(manifest)
        # Lost commit acknowledgement is safe to retry. Confirmation requires
        # another connection to reopen the exact current set.
        return self.review(manifest)

    def review(self, manifest, *, installation=None, reader=None, original_volume=None):
        fingerprint = self._validate(manifest)
        with storage._open(self.root) as db:
            issued = manifest.issued
            slot = "unit:"+issued.dispatch()
            if (self.store._get(db,"archive") != b"r7.music.1"
                    or self.store._get(db,"dispatch:"+storage._digest(issued.unit.encode())) != slot.encode()
                    or json.loads(self.store._get(db,slot))["fingerprint"] != fingerprint
                    or self.store._get(db,"receipt:"+fingerprint) != storage._json(manifest.members)):
                raise storage.Refused("wrong_edition")
            files = self._read(db,manifest)
            self._validate(manifest)
            if reader is None:
                return _status()
            storage._identifier(installation)
            if self.owner(issued.listener,installation) is not True:
                raise storage.Refused("local_owner_required")
            proof = reader(manifest,files,installation)
            self._validate(manifest)
            if (self.owner(issued.listener,installation) is not True or type(proof) is not ReaderEvidence
                    or proof.fingerprint != fingerprint or proof.listener != issued.listener
                    or proof.installation != installation):
                raise storage.Refused("reader_proof_mismatch")
            verified = proof.verified_file is True
            local = verified and proof.owner_unlocked is True and proof.decoded is True
            cold = local and proof.disconnected_restart is True
            independent = (cold and proof.clean_restore is True and type(original_volume) is int
                           and original_volume >= 0 and original_volume != self.identity[0])
            return _status(verified,local,cold,independent)


class OfflineKitReader:
    """Adapter between the immutable owner kit and the installed Format 1.0 reader.

    The local host supplies independent pins and the listener's transient
    secret. Neither an archived executable nor a key inside the kit is loaded.
    IDs use the lowercase hexadecimal form of the corresponding 16 bytes.
    This proves decode on this launch only. A separate cold-start witness and
    a separate backup drill are required for the stronger status indicators.
    """
    def __init__(self, *, trust, unlock_secret, installed_reader_sha256, installed_decoder_sha256):
        self.trust = trust
        self.secret = unlock_secret
        self.pins = {"reader": installed_reader_sha256, "decoder": installed_decoder_sha256}

    def __call__(self, manifest, files, installation):
        import io
        from .vp3_reader_r7 import Album, require

        for name, expected in self.pins.items():
            require(storage._digest(files[name]) == expected, "installed_reader_mismatch")
        require(storage._digest(files["trust"]) == self.trust.fingerprint, "trust_required")
        issued = manifest.issued
        with io.BytesIO(files["personal.vp3"]) as stream:
            album = Album(stream, files["owner.vp3b"], self.secret, self.trust,
                          retained_corrections=files.get("corrections"))
            require((issued.listener, issued.unit) == (album.listener.hex(), album.unit.hex()), "wrong_unit")
            seen = set()
            for i in range(len(album.tracks)):
                audio = album.audio(i)
                if audio.name in seen:
                    continue
                count = sum(len(block) for block in album.pcm(i))
                require(count == 2*audio.detail[1]*audio.samples, "decoder_length")
                seen.add(audio.name)
            # Untrusted claims never invalidate independently verified music.
            # A bad asset digest still prevents a complete-file receipt.
            verified = not album.damaged
        return ReaderEvidence(manifest.fingerprint(), issued.listener, installation,
                              verified, True, True, False, False)
