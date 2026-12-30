"""Release-pinned owner recovery. No online lookup, trust-on-first-use or media cache.

The owner may supply newer public statements signed by an installed authority,
a witnessed proof covering this exact encrypted copy and sealed corrections.
No listener secret, unsealed correction or part of the album is retained.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import os
import re
import sqlite3

from .private_store import _safe
from .vp3_reader_r7 import (Album, Trust, _signed, binary, canonical, decode, digest,
                            integer, items, require)

MIB = 1 << 20
MAX_RECORDS = 18*MIB + 8192


def layout(header):
    """Lengths only. No paths, URLs, public keys or executable options."""
    if header is None:
        return [0, 0, 0, 0]
    require(len(header) <= 544 and re.fullmatch(r"[0-9]{1,7}(?:,[0-9]{1,7}){3,67}", header),
            "record_limit")
    lengths = list(map(int, header.split(",")))
    require(max(lengths[:2]) <= MIB and max(lengths[2:4]) <= 4096 and
            all(56 < n <= MIB for n in lengths[4:]) and sum(lengths[4:]) <= 16*MIB,
            "record_limit")
    return lengths


@contextmanager
def _store(data_dir):
    # Private OS profile, separate from knowledge files, system backups and
    # workspace synchronization. All accepted changes use atomic transactions.
    path = data_dir.absolute() / "security" / "music-history-r7"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    _safe(path, directory=True)
    db = path / "history.db"
    if not db.exists():
        os.close(os.open(db, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    _safe(db, directory=False)
    with closing(sqlite3.connect(db, timeout=5)) as con:
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("PRAGMA synchronous=FULL")
        con.execute("CREATE TABLE IF NOT EXISTS retained(slot BLOB PRIMARY KEY, body BLOB NOT NULL)")
        con.execute("BEGIN IMMEDIATE")
        yield con
        con.commit()


def _load(con, slot, maximum):
    row = con.execute("SELECT length(body) FROM retained WHERE slot=?", (slot,)).fetchone()
    if not row:
        return None
    require(0 < row[0] <= maximum+65536, "trust_history")
    payload = con.execute("SELECT body FROM retained WHERE slot=?", (slot,)).fetchone()[0]
    if os.name == "nt":
        from .owner_secret import _unprotect_windows
        payload = _unprotect_windows(payload)
    require(payload[:32] == slot and len(payload) <= maximum+32, "trust_history")
    return payload[32:]


def _save(con, slot, raw):
    payload = slot+raw
    if os.name == "nt":
        from .owner_secret import _protect_windows
        payload = _protect_windows(payload)
    con.execute("INSERT OR REPLACE INTO retained(slot, body) VALUES (?,?)", (slot, payload))


def _authority(con, pins, kid, update):
    # Never allow a root for one publisher to authorize another publisher's
    # purchase. Validate every installed set and reject ambiguous key reuse.
    matching = []
    roots = {digest(root)[:16] for root, _ in pins}
    require(len(roots) == len(pins), "trust_conflict")
    used = set(roots)
    author = items(decode(update), 4)[1] if update else None
    for root, floor in pins:
        slot = digest(b"R7/music/trust"+root)
        prior = _load(con, slot, MIB)
        latest = floor
        trusted = Trust(root, floor)
        if prior and prior != floor:
            if Trust(root, prior).generation >= trusted.generation:
                trusted = Trust.release_upgrade(root, floor, prior)
                latest = prior
            else:
                Trust.release_upgrade(root, prior, floor)
        if update and author == digest(root)[:16]:
            # A statement for another distributor must never change this
            # opening, even if that publisher is installed independently.
            require(kid in trusted.keys or kid in Trust(root, update).keys, "trust_required")
            trusted = Trust.release_upgrade(root, latest, update)
            latest = update
        require(not used.intersection(trusted.keys), "trust_conflict")
        used.update(trusted.keys)
        if kid in trusted.keys and trusted.keys[kid][1] == "distribution":
            require(not update or author == digest(root)[:16], "trust_required")
            matching.append((root, floor, trusted, latest))
        if prior != latest:
            _save(con, slot, latest)
    require(len(matching) == 1, "trust_required")
    return matching[0]


def _witness(root, original, latest, current, incident, proof, length, fingerprint):
    """Independent pre-incident receipt for the full file, including the grant."""
    try:
        require(original and latest != original and incident and proof)
        historical = Trust(root, original)
        Trust.release_upgrade(root, original, latest)
        _, tag, witness, cutoff = items(_signed(decode(incident), "recovery-incident", root), 4)
        require(tag == digest(latest) and binary(witness, 32) != root and
                all(row[0] != witness for row in current.keys.values()))
        integer(cutoff, 1, current.issued)
        _, anchor, previous, file_hash, size, stamp = items(
            _signed(decode(proof), "recovery-proof", witness), 6)
        require(anchor == digest(root) and previous == digest(original) and
                file_hash == fingerprint and size == length)
        integer(stamp, historical.issued, cutoff-1)
        return historical
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("history_required") from exc


def _timeline(floor, original, root):
    # The historical and installed snapshots must themselves be consistent,
    # even if both are valid predecessors of the newest signed generation.
    if original != floor:
        if Trust(root, original).generation < Trust(root, floor).generation:
            Trust.release_upgrade(root, original, floor)
        else:
            Trust.release_upgrade(root, floor, original)


def open_verified(data_dir, pins, stream, backup, secret, fingerprint, records, authorized):
    historical, update, incident, proof, *incoming = records
    size = stream.seek(0, 2)
    stream.seek(0)
    header = stream.read(48)
    require(header[:8] == b"VP3M\r\n\x1a\n", "unsupported")
    with _store(data_dir) as con:
        root, floor, current, latest = _authority(con, pins, header[24:40], update)
        require(authorized())
        # Commit a valid newer public incident *even if* the user has not yet
        # provided the required proof. A subsequent retry may not downgrade it.
        con.commit()
        con.execute("BEGIN IMMEDIATE")
        require(_load(con, digest(b"R7/music/trust"+root), MIB) == latest, "trust_conflict")
        slot = digest(b"R7/music/copy"+root+fingerprint)
        saved = _load(con, slot, MAX_RECORDS)
        old, statement, receipt, packets = items(decode(saved), 4) if saved else (b"", b"", b"", [])
        require(type(old) is bytes and len(old) <= MIB and type(statement) is bytes and
                len(statement) <= 4096 and type(receipt) is bytes and len(receipt) <= 4096)
        items(packets, 0, 64)
        require(all(type(p) is bytes and 56 < len(p) <= MIB for p in packets))
        combined = list(dict.fromkeys(packets+incoming))
        require(len(combined) <= 64 and sum(map(len, combined)) <= 16*MIB, "record_limit")

        def read(trust):
            return Album(stream, backup, secret, trust, retained_corrections=combined,
                         evidence_trust=current)

        mode = "current"
        try:
            album = read(current)
        except ValueError as exc:
            if str(exc) != "trust_required" or not any(
                    key[1] != "evidence" and key[3] == "compromised" for key in current.keys.values()):
                raise
            mode = "witness"
            old, statement, receipt = historical or old or floor, incident or statement, proof or receipt
            _timeline(floor, old, root)
            prior = _witness(root, old, latest, current, statement, receipt, size, fingerprint)
            album = read(prior)
            require(not album.damaged, "invalid_root")
        if historical and mode == "current":
            _timeline(floor, historical, root)
            Trust.release_upgrade(root, historical, latest)
            old = historical
        if incoming and album.history_invalid:
            raise ValueError("invalid_updates")
        require(authorized())
        if incoming or mode == "witness" or historical:
            payload = canonical([old, statement, receipt, combined])
            if saved != payload:
                _save(con, slot, payload)
        album.recovery_mode = mode
        album.signed_generation = current.generation
        return album
