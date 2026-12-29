"""HomeServer incident ledger. No Cloud queues, browser URLs or push fallback.

Only the local monitor calls observe(). The trusted channel checks the current
account, device and opt-in on *each* read/ack, including a retry or open.
Allocate deliveries at authenticated pull time so a device coming back online
can only receive the latest state. Superseded states are local evidence only.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import json
import re
import secrets

from . import private_store as storage

_SLOT = "incidents-r7"
_STATES = {
    "backup": ("attention", "verified"),
    "storage": ("degraded", "repairing", "verified"),
}
_HISTORY = 32
_MAX_ENDPOINTS = 64


@contextmanager
def _ledger(*, write=True, commit_guard=None):
    from ..private_storage_api import _local
    store = _local()
    if store is None:
        yield None
        return
    with ExitStack() as lease, storage._open(store.control, write=write) as db:
        state = store._state(db)
        authority = [state[k] for k in ("vault", "generation", "permission")]
        raw = None
        if db.execute("SELECT 1 FROM sealed WHERE slot=?", (_SLOT,)).fetchone():
            raw = store._get(db, _SLOT)
        data = json.loads(raw) if raw is not None else None
        if data is None or data["authority"] != authority:
            # Neither historical deliveries nor acknowledgements transfer across
            # an authority replacement. Never bootstrap an absent private store.
            data = {"authority": authority, "current": {}, "history": []}
        yield data
        if commit_guard is not None and lease.enter_context(commit_guard(tuple(authority))) is not True:
            raise storage.Refused("access_changed")
        if write and data["current"] and storage._json(data) != raw:
            store._put(db, _SLOT, storage._json(data), mutable=True)


def observe(source: str, state: str, *, revision: int, expected_authority: list | None = None) -> bool:
    """Accept an ordered local observation, never a heartbeat inference or free text."""
    if (not isinstance(source, str) or state not in _STATES.get(source, ())
            or type(revision) is not int or not 0 < revision < 2**63):
        raise storage.Refused("invalid_observation")
    with _ledger() as data:
        if data is None or (expected_authority is not None and data["authority"] != expected_authority):
            return False
        current = data["current"].setdefault(source, {"seen": 0, "state": "verified"})
        if revision <= current["seen"]:
            return False
        # Remember even a healthy baseline and repeated observations. A delayed
        # warning predating either must never reopen a resolved incident.
        current["seen"] = revision
        if state == current["state"]:
            return False
        if "incident" in current:
            data["history"].append({k: v for k, v in current.items() if k != "seen"})
            del data["history"][:-_HISTORY]
        if current["state"] == "verified":
            current["incident"] = secrets.token_hex(16)
            current["revision"] = 0
        current.update(state=state, revision=current["revision"] + 1, deliveries={})
        return True


def _endpoint(device: str, account: str) -> str:
    if any(type(s) is not str or not s.isprintable() or not s.strip() or len(s) > 256
           for s in (device, account)):
        raise storage.Refused("invalid_endpoint")
    return storage._digest(storage._json([device, account]))


def pending_for(device: str, account: str, *, commit_guard=None) -> list[dict]:
    """Return only content-free status. A lost response reuses the delivery ID."""
    endpoint = _endpoint(device, account)
    result = []
    with _ledger(commit_guard=commit_guard) as data:
        if data is None:
            return []
        for item in data["current"].values():
            if "incident" not in item:
                continue
            deliveries = item["deliveries"]
            if endpoint not in deliveries:
                if len(deliveries) >= _MAX_ENDPOINTS:
                    raise storage.Unavailable("endpoint_limit")
                deliveries[endpoint] = {"delivery": secrets.token_hex(16), "ack": False}
            receipt = deliveries[endpoint]
            if not receipt["ack"]:
                result.append({"incident": item["incident"], "state": item["state"],
                               "revision": item["revision"], "delivery": receipt["delivery"]})
    return result


def acknowledge(device: str, account: str, delivery: str, *, commit_guard=None) -> bool:
    """An acknowledgement can only settle this endpoint's current transition."""
    endpoint = _endpoint(device, account)
    if type(delivery) is not str or not re.fullmatch("[0-9a-f]{32}", delivery):
        return False
    with _ledger(commit_guard=commit_guard) as data:
        if data is None:
            return False
        for item in data["current"].values():
            receipt = item.get("deliveries", {}).get(endpoint)
            if receipt and secrets.compare_digest(delivery, receipt["delivery"]):
                receipt["ack"] = True
                return True
    return False


def owner_history() -> list[dict]:
    """Local audit view only. Never expose the delivery ledger over a channel."""
    with _ledger(write=False) as data:
        if data is None:
            return []
        return data["history"] + [{k: v for k, v in item.items() if k != "seen"}
                                  for item in data["current"].values() if "incident" in item]


def storage_transition(store, db, state):
    """Attach one content-free status to the same durable member transition.

    Never carry endpoint deliveries across a writer change. The recovery ID
    itself comes from the current local witness, never from an imported kit.
    """
    source=state.get("recovery") or state["recovery_history"][-1]
    phase=source["phase"]
    # The member pointer changed, but the new writer is still paused. This
    # internal boundary does not change the user-visible repair state. Do not
    # generate a fresh delivery or carry an old session into the new epoch.
    if phase=="committed":
        return
    status=("verified" if phase=="verified" else
            "repairing" if phase in ("staged","rebuilding") else "degraded")
    authority=[state[k] for k in ("vault","generation","permission")]
    data=None
    if db.execute("SELECT 1 FROM sealed WHERE slot=?",(_SLOT,)).fetchone():
        data=json.loads(store._get(db,_SLOT))
    if not data or data["authority"]!=authority:
        data={"authority":authority,"current":{},"history":[]}
    old=data["current"].get("storage",{})
    if old.get("incident")==source["incident"] and old["state"]==status:
        return
    if "incident" in old:
        data["history"].append({k:v for k,v in old.items() if k!="seen"})
        del data["history"][:-_HISTORY]
    data["current"]["storage"]=dict(state=status,incident=source["incident"],
          revision=source["revision"],seen=old.get("seen",0)+1,deliveries={})
    store._put(db,_SLOT,storage._json(data),mutable=True)
