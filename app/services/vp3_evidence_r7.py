"""Optional offline recording evidence for a currently authorized archive.

No statement grants playback. Missing, contradictory or incomplete history
suppresses the affected statement. No content classification or identity
inference is performed.
"""
from __future__ import annotations

from cryptography.exceptions import InvalidTag

from .vp3_reader_r7 import _signed, canonical, decode, digest, integer, items, require, text, uid


def _bind(record, trust, edition, name, origins, assets):
    w = items(record, 4)
    body = items(w[2], 18)
    (_, statement, issuer, edition_id, content, revision, audio, fingerprint, part,
     part_revision, scope, result, role, credit, method, policy, issued, exclusions) = body
    _signed(w, "fact", trust.public(w[1], "evidence", uid(issuer)))
    require(uid(statement) == name and edition_id == edition)
    origin = origins[(content, revision, audio)]
    asset = assets[audio]
    require(asset.fingerprint == fingerprint and result in ("declared", "matched", "captured"))
    if part is None:
        require(part_revision is None)
    else:
        require(any(p[0:2] == [uid(part), uid(part_revision)] for p in origin[6]))
    if scope is None:
        require(result == "declared")
    else:
        last = 0
        for row in items(scope, 1, 256):
            start, end = items(row, 2)
            integer(start, last)
            last = integer(end, start+1, asset.samples)
    if result == "matched":
        require(origin[4] == "complete")
    for value in (role, method, policy):
        text(value)
    if credit is not None:
        text(credit)
    integer(issued)
    for label in items(exclusions, 0, 32):
        text(label)
    return body


def _history(raw, header, binding, private, trust):
    from Cryptodome.Protocol import HPKE
    require(56 < len(raw) <= 1 << 20 and raw[:8] == b"VP3U\x01\0\0\0")
    box = HPKE.new(receiver_key=private, aead_id=HPKE.AEAD.AES256_GCM,
                   enc=raw[8:40], info=b"VP3/1/update"+binding)
    v, subject, rows = items(decode(box.unseal(raw[40:], auth_data=raw[:8]+header)), 3)
    require(v == 1 and subject == binding)
    result = {}
    for update in items(rows, 1, 64):
        w = items(update, 4)
        body = items(w[2], 11)
        _signed(w, "update", trust.public(w[1], "evidence", uid(body[1])))
        uid(body[3])
        serials = result.setdefault(body[3], {})
        same = serials.setdefault(integer(body[5], 1), [])
        if update not in same:
            same.append(update)
    return result


def _latest(book, trust, edition, statement, original, origins, history):
    fact = _bind(original, trust, edition, statement, origins, book.assets)
    require(fact[6] not in book.damaged)
    first = previous = digest(canonical(original))
    issued = fact[16]
    ids = {statement}
    state = "confirmed"
    for i, serial in enumerate(sorted(history), 1):
        require(serial == i and len(history[serial]) == 1)
        record = history[serial][0]
        _, issuer, eid, sid, source, _, parent, when, state, replacement, reason = record[2]
        require(issuer == fact[2] and eid == edition and sid == statement and source == first and parent == previous)
        issued = integer(when, issued)
        if reason is not None:
            text(reason, 256)
        require(state in ("withdrawn", "disputed", "corrected", "confirmed"))
        if state == "corrected":
            identity = uid(items(items(replacement, 4)[2], 18)[1])
            require(identity not in ids)
            ids.add(identity)
            updated = _bind(replacement, trust, edition, identity, origins, book.assets)
            require(updated[2:10] == fact[2:10] and updated[11:13] == fact[11:13]
                    and fact[16] <= updated[16] <= when)
            if updated[10] is not None:
                require(fact[10] is not None and all(any(lo <= a < b <= hi for lo, hi in fact[10])
                                                    for a, b in updated[10]))
            fact = updated
        else:
            require(replacement is None)
        previous = digest(canonical(record))
    if state in ("withdrawn", "disputed"):
        return None
    return dict(issuer=fact[2].hex(), role=fact[12], credit=fact[13], result=fact[11],
                scope=fact[10], part=fact[8].hex() if fact[8] else None,
                method=fact[14], policy=fact[15], limits=fact[17], as_of=issued)


def resolve(book, trust, header, private, corrections, edition, origins, findings):
    """Use the exact correction set retained by the approved current kit."""
    keys = {tuple(origin[1:4]): origin for origin in origins}
    try:
        history = _history(corrections, header, book.binding, private, trust)
    except (InvalidTag, ValueError, IndexError, KeyError, TypeError):
        return {}, True
    statements = {name for name, _ in findings}
    gap = bool(history.keys()-statements)
    result = {}
    for statement, asset in findings:
        try:
            original = book._small(book.assets[asset])
            latest = _latest(book, trust, edition, statement, original, keys, history.get(statement, {}))
            if latest:
                for occurrence in keys[tuple(original[2][4:7])][5]:
                    result.setdefault(occurrence, []).append(latest)
        except (InvalidTag, ValueError, IndexError, KeyError, TypeError):
            gap = True
    return result, gap
