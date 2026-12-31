"""R7 independent observer for *synthetic* recovery trials. Standard library only.

Keep the acknowledgements and their SHA-256 pin outside the target computer.
Use unique per-trial aliases (64 lower-case hex digits), never natural identifiers.
The observer records each confirmed operation exactly once, in order, with a
fingerprint of the requested content, expected links, and any external effect.
Obtain the other file independently from the reopened system after two restarts.
The fixture in tests/recovery_observer_r7.py illustrates the protocol.

    python scripts/verify_recovery_r7.py observer.json reopened.json --pin HEX

All times are integer milliseconds on the observer's single elapsed clock.
The result compares evidence, never attests the hardware or authorizes release.
No database, pairing, installation, device access or network is needed here.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys


# Origin, limit, strict upper bound. Internet outages use continuity and
# receipt reconciliation, with no invented reconnect deadline.
TARGETS = {
    "process": ("fault", 30_000, False),
    "windows": ("available", 120_000, False),
    "disconnect": ("available", None, False),
    "member": ("fault", 60_000, True),
    "system": ("available", 900_000, False),
    "pc": ("available", 1_800_000, False),
    "site": ("fault", 3_600_000, False),
    "upgrade": ("fault", 300_000, False),
}
LIMIT = 64 * 1024 * 1024
HEX = re.compile(r"[a-f0-9]{64}")
RECEIPT = ("operation", "record", "sequence", "revision", "digest", "delete")
RECORD = ("record", "revision", "digest", "files")
CLOCK = ("start", "fault", "detected", "available", "access", "writes",
         "repaired", "checkpoint", "complete")


def require(ok):
    if not ok:
        raise ValueError("invalid redacted evidence")


def fields(obj, keys):
    require(type(obj) is dict and obj.keys() == set(keys))


def number(n):
    require(type(n) is int and 0 <= n < 2**63)
    return n


def token(value):
    require(type(value) is str and HEX.fullmatch(value))
    return value


def sequence(rows):
    require(type(rows) is list and len(rows) <= 20_000)
    return rows


def aliases(rows):
    return [token(item) for item in sequence(rows)]


def receipt(row):
    token(row["operation"])
    token(row["record"])
    token(row["digest"])
    require(number(row["sequence"]) and number(row["revision"]) and type(row["delete"]) is bool)
    return {k: row[k] for k in RECEIPT}


def record(row):
    token(row["record"])
    token(row["digest"])
    require(number(row["revision"]))
    files = row["files"]
    require(type(files) is dict and len(files) <= 64)
    for alias, digest in files.items():
        token(alias)
        token(digest)
    return {k: row[k] for k in RECORD}


def expected(rows):
    """Independent history, including revisions superseded before the fault."""
    receipts, live, withdrawn, effects = [], {}, set(), set()
    operations = set()
    last = 0
    for row in sequence(rows):
        fields(row, (*RECEIPT, "files", "effect", "confirmed_ms"))
        receipts.append(receipt(row))
        op, item = row["operation"], row["record"]
        require(op not in operations and row["sequence"] == len(receipts))
        operations.add(op)
        require(last <= number(row["confirmed_ms"]))
        last = row["confirmed_ms"]
        require(item not in withdrawn and row["revision"] == live.get(item, {}).get("revision", 0) + 1)
        if row["delete"]:
            require(item in live and row["files"] == {} and row["effect"] is None)
            del live[item]
            withdrawn.add(item)
        else:
            live[item] = record(row)
        if row["effect"] is not None:
            require(token(row["effect"]) not in effects)
            effects.add(row["effect"])
    return receipts, live, withdrawn, effects


def compare(observer, recovered):
    """Compare two inventories against a separately held observer, never each other alone."""
    common = ("trial", "candidate", "mode", "incident", "level")
    fields(observer, (*common, "ack", "pairing", "grants", "pending", "point_ms", "fault_ms"))
    fields(recovered, (*common, "clock", "boots", "continuous_local"))
    require(all(observer[k] == recovered[k] for k in common))
    token(observer["trial"])
    token(observer["candidate"])
    token(observer["pairing"])
    token(observer["grants"])
    pending = aliases(observer["pending"])
    require(len(pending) == len(set(pending)))
    incident, level = observer["incident"], observer["level"]
    require(incident in TARGETS and level in ("protected", "maximum"))
    require(observer["mode"] in ("simulated", "physical_report"))
    require(type(recovered["continuous_local"]) is bool)
    clock = recovered["clock"]
    fields(clock, CLOCK)
    for value in clock.values():
        number(value)
    start, fault, detected, ready, access, writes, repair, checkpoint, end = (clock[k] for k in CLOCK)
    require(start <= fault == number(observer["fault_ms"]) <= detected <= access <= end)
    require(fault <= ready <= access and fault < access <= writes <= checkpoint <= end)
    require(detected <= repair <= end)
    if TARGETS[incident][0] == "available":
        require(ready < access)
    origin, limit, strict = TARGETS[incident]
    elapsed = access - clock[origin]
    failures = set()
    if limit is not None and (elapsed > limit or (strict and elapsed == limit)):
        failures.add("recovery_deadline")
    if incident == "disconnect" and not recovered["continuous_local"]:
        failures.add("local_interruption")

    rows = observer["ack"]
    full, _, _, _ = expected(rows)
    require(full and start <= rows[0]["confirmed_ms"] <= rows[-1]["confirmed_ms"] <= fault)
    require(set(pending).isdisjoint(r["operation"] for r in full))
    bounded = incident in ("pc", "site") and level == "protected"
    point = number(observer["point_ms"])
    require(start <= point <= fault)
    if bounded and fault - point > 300_000:
        failures.add("stale_point")
    if not bounded and rows[-1]["confirmed_ms"] > point:
        failures.add("unprotected_confirmation")

    boots = recovered["boots"]
    require(type(boots) is list and len(boots) == 2)
    prior_time = access
    results = []
    missing_ids = set()
    for boot in boots:
        fields(boot, ("ms", "receipts", "records", "withdrawn", "effects", "pending",
                      "pairing", "grants", "sessions", "pairing_prompts", "remote_authority"))
        require(prior_time < number(boot["ms"]) <= end)
        prior_time = boot["ms"]
        issues = set()
        actual = []
        for row in sequence(boot["receipts"]):
            fields(row, RECEIPT)
            actual.append(receipt(row))
        operations = {r["operation"] for r in actual}
        missing = [row for row in rows if row["operation"] not in operations]
        missing_ids.update(r["operation"] for r in missing)
        if len(operations) != len(actual):
            issues.add("duplicate_operation")
        if not actual or actual != full[:len(actual)]:
            issues.add("receipt_mismatch")
        if missing and (not bounded or any(r["confirmed_ms"] <= point for r in missing)):
            issues.add("lost_confirmation")
        # A bounded loss must never resurrect deleted data or replay a completed job.
        if any(r["delete"] or r["effect"] is not None for r in missing):
            issues.add("missing_tombstone_or_outcome")
        _, live, deleted, effects = expected(rows[:len(actual)])
        inventory = {}
        for row in sequence(boot["records"]):
            fields(row, RECORD)
            if row["record"] in inventory:
                issues.add("duplicate_record")
            inventory[row["record"]] = record(row)
        if inventory != live:
            issues.add("record_or_attachment")
        if sorted(aliases(boot["withdrawn"])) != sorted(deleted):
            issues.add("tombstones")
        if sorted(aliases(boot["effects"])) != sorted(effects):
            issues.add("effect_count_or_identity")
        if sorted(aliases(boot["pending"])) != sorted(pending):
            issues.add("pending_operations")
        for key in ("pairing", "grants"):
            if token(boot[key]) != observer[key]:
                issues.add(key)
        if number(boot["pairing_prompts"]) or number(boot["sessions"]) or boot["remote_authority"] is not False:
            issues.add("authority_or_pairing_prompt")
        if results and results[-1]["receipts"] != len(actual):
            issues.add("restart_changed_history")
        failures.update(issues)
        results.append(dict(ms=prior_time, receipts=len(actual), records=len(inventory),
                            attachments=sum(len(r["files"]) for r in inventory.values()),
                            deleted=len(deleted), effects=len(effects), failures=sorted(issues)))
    return {**{k: observer[k] for k in common}, "matches": not failures,
            "release_authorized": False, "zero_loss_certified": False,
            "failures": sorted(failures), "confirmed": len(full),
            "missing": sorted(missing_ids), "lost": len(missing_ids),
            "clock": clock, "boots": results, "rto_limit_ms": limit,
            "strict_limit": strict, "elapsed_ms": elapsed, "waiting_ms": ready-fault,
            "point_age_ms": fault-point, "rpo_limit_ms": 300_000 if bounded else 0}


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def load(path, pin=None):
    require(path.is_file())
    with path.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    require(len(raw) <= LIMIT)
    if pin is not None:
        require(hashlib.sha256(raw).hexdigest() == token(pin))
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observer", type=Path)
    parser.add_argument("reopened", type=Path)
    parser.add_argument("--pin", required=True)
    args = parser.parse_args()
    try:
        report = compare(load(args.observer, args.pin), load(args.reopened))
    except (ValueError, TypeError, OSError, RecursionError):
        # Do not echo input, credentials, paths, or native error strings.
        print('{"matches":false,"release_authorized":false,"error":"invalid_evidence"}')
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0 if report["matches"] else 1


if __name__ == "__main__":
    sys.exit(main())
