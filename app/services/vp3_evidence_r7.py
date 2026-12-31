"""Optional offline recording evidence for a currently authorized archive.

No statement grants playback. Missing, contradictory or incomplete history
suppresses the affected statement. No content classification or identity
inference is performed.
"""
from __future__ import annotations

from cryptography.exceptions import InvalidTag

from .vp3_reader_r7 import _signed, binary, canonical, decode, digest, integer, items, require, text, uid


def _eligible(origin, fact):
    """Match the web reader's restricted evidence policy, including source coverage."""
    parts = {p[0]: p for p in origin[6]}
    part = parts.get(fact[8])
    _, _, scope, result, role, _, method, policy = fact[8:16]
    require(policy == "1.0" and role == (part[2] if part else "mix"))
    if result == "declared":
        require(method == "declaration" or any(method == "Artist declaration · "+kind
                and (not part or part[3] == kind) for kind in
                ("capture", "import", "sample", "synth", "generated", "mix", "unknown")))
        return
    inputs = [part] if part else list(parts.values())
    require(scope)
    if result == "captured":
        require(method == "Capture log" and len(inputs) == 1 and inputs[0][3] == "capture")
    else:
        require(result == "matched" and method == "Private test render comparison" and origin[4] == "complete")

    def covers(maps):
        spans = sorted((m[2], m[3]) for m in maps)
        i = 0
        for lo, hi in scope:
            while i < len(spans) and spans[i][0] <= lo:
                lo = max(lo, spans[i][1])
                if lo >= hi:
                    break
                i += 1
            require(lo >= hi)

    pending, seen = list(inputs), set()
    while pending:
        row = pending.pop()
        if row[0] in seen:
            continue
        seen.add(row[0])
        # The signed graph already checks parent versions and rejects cycles.
        require(row[3] != "unknown" and row[4] == "documented" and row[8])
        if part:
            covers(row[8])
        pending.extend(parts[key] for key, _ in row[7])
    if not part:
        covers(m for row in inputs for m in row[8])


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
    _eligible(origin, body)
    return body


def _history(raw, header, binding, private):
    from Cryptodome.Protocol import HPKE
    require(56 < len(raw) <= 1 << 20 and raw[:8] == b"VP3U\x01\0\0\0")
    box = HPKE.new(receiver_key=private, aead_id=HPKE.AEAD.AES256_GCM,
                   enc=raw[8:40], info=b"VP3/1/update"+binding)
    v, subject, rows = items(decode(box.unseal(raw[40:], auth_data=raw[:8]+header)), 3)
    require(v == 1 and subject == binding)
    return items(rows, 1, 64)


def _restricted(prior, updated):
    require(updated[2:10] == prior[2:10] and updated[11:13] == prior[11:13]
            and updated[14:16] == prior[14:16] and updated[17] == prior[17]
            and updated[16] >= prior[16])
    if prior[10] is None:
        require(updated[10] is None)
    else:
        require(updated[10] and all(any(a <= lo < hi <= b for a, b in prior[10])
                                    for lo, hi in updated[10]))


def _latest(book, trust, edition, statement, original, origins, updates, names):
    fact = _bind(original, trust, edition, statement, origins, book.assets)
    require(fact[6] not in book.damaged)
    first = previous = digest(canonical(original))
    history = {}
    for record in updates:
        _, issuer, eid, sid, source, serial, parent, when, state, replacement, reason = record[2]
        # Keep a compromised evidence signer local to its own statement.
        # Other signed findings still use the latest authority independently.
        _signed(record, "update", trust.public(record[1], "evidence", uid(issuer)))
        require(issuer == fact[2] and eid == edition and sid == statement and source == first)
        binary(parent, 32)
        integer(when, fact[16])
        integer(serial, 1)
        require(serial != 1 or parent == first)
        if reason is not None:
            text(reason, 256)
        require(state in ("withdrawn", "disputed", "corrected", "confirmed"))
        updated = None
        if state == "corrected":
            identity = uid(items(items(replacement, 4)[2], 18)[1])
            require(identity not in names)
            updated = _bind(replacement, trust, edition, identity, origins, book.assets)
            _restricted(fact, updated)
            require(updated[16] <= when)
        else:
            require(replacement is None)
        history.setdefault(serial, {})[digest(canonical(record))] = (record, updated)

    issued, ids, state, applied = fact[16], set(names), "original", 0
    for i, serial in enumerate(sorted(history), 1):
        if len(history[serial]) > 1:
            state = "fork"
            break
        if serial != i:
            state = "pending"
            break
        fingerprint, (record, updated) = next(iter(history[serial].items()))
        require(record[2][6] == previous)
        issued = integer(record[2][7], issued)
        if updated:
            _restricted(fact, updated)
            require(updated[1] not in ids)
            ids.add(updated[1])
            fact = updated
        previous, state, applied = fingerprint, record[2][8], serial
    if any(len(slot) > 1 for slot in history.values()):
        state = "fork"
    summary = dict(role=fact[12], state=state, serial=applied, as_of=issued)
    if state in ("withdrawn", "disputed", "pending", "fork"):
        return None, summary
    return dict(issuer=fact[2].hex(), role=fact[12], credit=fact[13], result=fact[11],
                scope=fact[10], part=fact[8].hex() if fact[8] else None,
                method=fact[14], policy=fact[15], limits=fact[17], as_of=issued), summary


def resolve(book, trust, header, private, corrections, edition, origins, findings):
    """Combine encrypted sidecars by signed serial, never by path or arrival order."""
    keys = {tuple(origin[1:4]): origin for origin in origins}
    history, result = {}, {}
    names = {name for name, _ in findings}
    try:
        files = [corrections] if isinstance(corrections, bytes) else list(corrections)
        require(len(files) <= 64 and sum(map(len, files)) <= 16 << 20)
        for raw in files:
            for update in _history(raw, header, book.binding, private):
                body = items(items(update, 4)[2], 11)
                require(uid(body[3]) in names)
                history.setdefault(body[3], []).append(update)
    except (InvalidTag, ValueError, IndexError, KeyError, TypeError):
        book.history_invalid = True
        return {}, True
    gap = False
    for statement, asset in findings:
        try:
            original = book._small(book.assets[asset])
            latest, summary = _latest(book, trust, edition, statement, original, keys,
                                       history.get(statement, ()), names)
            # A signed dispute is a complete decision. Its credit is withheld
            # above even though the verified chain has no missing steps.
            gap |= summary["state"] in ("pending", "fork")
            for occurrence in keys[tuple(original[2][4:7])][5]:
                book.history.setdefault(occurrence, []).append(summary)
                if latest:
                    result.setdefault(occurrence, []).append(latest)
        except (InvalidTag, ValueError, IndexError, KeyError, TypeError):
            if statement in history:
                book.history_invalid = True
            gap = True
    return result, gap
