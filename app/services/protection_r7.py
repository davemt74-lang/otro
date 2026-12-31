"""Private protection indicators and the local owner's bounded checkpoint requests.

The foreground checkpoint job alone holds the owner kit. The mailbox is one
authenticated slot in the current authority. It cannot select paths, import
records, restore, format a drive, issue grants, or promote a writer.
"""
from __future__ import annotations

import json
import re
import secrets
import shutil
import sqlite3
import threading
import time

from . import private_store as storage
from .private_history import HistoryError, _stat
from .private_checkpoints import verify_order

_SLOT = "dashboard-r7"
LIFETIME = 20
_ACTIONS = ("backup", "verify", "preview")
_SCAN = threading.Lock()
UNAVAILABLE = (storage.Unavailable, storage.Refused, OSError, sqlite3.Error, HistoryError, ValueError)


def _mail(store, db, state):
    if not db.execute("SELECT 1 FROM sealed WHERE slot=?", (_SLOT,)).fetchone():
        return {}
    data = json.loads(store._get(db, _SLOT))
    if data.get("authority") != _binding(state):
        return {}
    return data


def _binding(state):
    return [state[k] for k in ("vault", "generation", "permission")]


def _active(box, now):
    return bool(box and box.get("online") and 0 <= now - box["seen"] < LIFETIME)


def _tickets(box, now):
    return {key:at for key,at in box.get("tickets",{}).items() if 0 <= now-at < LIFETIME}


def _point_identity(history, latest):
    info = _stat(history._path(latest))
    return latest["id"], info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _write(store, db, box):
    store._put(db, _SLOT, storage._json(box), mutable=True)


def _live_store():
    from ..private_storage_api import _local
    return _local()


def recovery_pending():
    """No startup guard, lease, recovery, initialization or journal writes."""
    from ..config import settings
    from . import workload_r7
    if "recovery" in workload_r7.status()["active"]:
        return True
    for name in ("active-restore.json", "pending", ".pending-before-stage", "recovery-required.json"):
        try:
            (settings.restore_dir / name).lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return True
        return True
    return False


def _summary():
    now = int(time.time())
    view = {"state":"unknown", "level":"unknown", "copies":None, "required":None,
            "pending":None, "checked_at":now, "proof_seconds":LIFETIME,
            "backup_age_seconds":None, "zero_loss_certified":False}
    local = {"worker":"unknown", "last_backup":None, "covered_at":None, "verified_at":None,
             "verify_ms":None, "preview":None, "request":None, "ticket":None, "free_bytes":None}
    try:
        if recovery_pending():
            return view, local
        store = _live_store()
        if store is None:
            return view | {"state":"unprotected", "level":"unconfigured", "pending":False}, local
        with storage._open(store.control, observe=True) as db:
            state = store._state(db)
            if state["rehearsal"]:
                return view, local
            box = _mail(store, db, state)
            ready = not state["paused"] and not storage.unfinished(state)
            copies = 0
            for member in store._readable(state):
                try:
                    with store._member(member, observe=True) as replica:
                        store._check_cursor(replica, state)
                        for receipt in state["latest"].values():
                            store._verified(replica, receipt)
                        copies += 1
                except UNAVAILABLE:
                    ready = False
            # Copy counts alone cannot certify a physical installation.
            level = state["level"]
            view.update(state="unprotected" if ready and level=="local" else "verification_required",
                        level=level, copies=copies, required=storage.LEVELS[level],
                        pending=bool(storage.unfinished(state) or state.get("held")))
            recovery = state.get("recovery") or (state.get("recovery_history") or [{}])[-1]
            if recovery:
                local["repair"]={k:recovery.get(k) for k in ("phase","copied","essential_ms","writes_ms","rebuild_ms")}
                local["repair"]["records"]=len(state["latest"])
                if state.get("recovery") and recovery["phase"] in ("rebuilding","committed","staged"):
                    view["state"]="rebuilding"
            coverage=state.get("coverage")
            if coverage:
                local.update(uncovered=state["sequence"]-coverage["source"],
                             missed_windows=coverage["gaps"],last_point=coverage["destination"])
            active = _active(box, now)
            local["worker"] = "unavailable"
            if active:
                local["worker"] = "ready"
                local["request"] = box.get("request",{}).get("action")
                if box.get("busy") or local["request"]:
                    local["worker"] = "busy"
                elif ready:
                    available = _tickets(box, now)
                    local["ticket"] = max(available, key=available.get, default=None)
                evidence = box.get("evidence", {})
                local["completed"] = evidence.get("completed")
                covered = evidence.get("covered_at")
                if (covered is not None and box.get("clock_ok",False)
                        and covered <= evidence["last_backup"] <= evidence["verified_at"] <= now):
                    local.update({k:evidence[k] for k in ("last_backup","covered_at","verified_at","verify_ms")})
                    local["restore_check_at"] = evidence.get("restore_check_at")
                    # Reading the sealed receipt must not extend its lifetime.
                    view["checked_at"] = box["seen"]
                    view["backup_age_seconds"] = box["seen"] - covered
                    expires = evidence.get("preview_until")
                    if ready and evidence.get("head")==state["head"] and (expires is None or now < expires):
                        local["preview"] = evidence.get("preview")
        try:
            local["free_bytes"] = shutil.disk_usage(store.control).free
        except OSError:
            pass
        if recovery_pending() or not 0 <= int(time.time()) - view["checked_at"] < LIFETIME:
            raise storage.Unavailable("stale_check")
        return view, local
    except UNAVAILABLE:
        return {"state":"unknown","level":"unknown","copies":None,"required":None,"pending":None,
                "checked_at":now,"proof_seconds":LIFETIME,"backup_age_seconds":None,
                "zero_loss_certified":False}, {"worker":"unknown"}


def remote_summary():
    """Only for an already authorized status.read on a verified client."""
    return _summary()[0]


def local_summary():
    view, local = _summary()
    return view | local


def inspect_drives(letter=None):
    """Run the H1 read-only provider on explicit local request only."""
    from desktop.inventory import _windows_disks
    from desktop.storage_qualification import assess_storage, _mount, volume_root
    from ..config import settings
    if letter is not None and (type(letter) is not str or not re.fullmatch("[A-Z]", letter)):
        raise storage.Refused("drive_letter_required")
    if not _SCAN.acquire(blocking=False):
        raise storage.Refused("inventory_busy")
    try:
        topology = _windows_disks()
        report = assess_storage(topology, str(settings.data_dir), backup_volume=letter + ":" if letter else None)
        blockers = report.get("blockers",[])
        available = bool(report.get("data")) and "incomplete_disk_inventory" not in blockers
        health = "unknown"
        if available:
            if any(issue in blockers for issue in ("data_disk_unavailable", "data_unhealthy_member",
                                                   "data_volume_unavailable", "data_mirror_unverified")):
                health = "attention"
            elif not any(issue.startswith("data_") or issue == "ambiguous_disk_map" for issue in blockers):
                health = "no_reported_faults"
        candidate = report.get("backup", {})
        members = set(candidate.get("members", []))
        overlaps = bool(members & (set(report.get("boot_members", [])) | set(report.get("data",{}).get("members",[]))))
        used = free = None
        if letter and candidate and not any(issue in blockers for issue in
                ("incomplete_disk_inventory", "backup_volume_unavailable", "ambiguous_disk_map")):
            _, partition = _mount(topology["Disks"], volume_root(letter+":"))
            free = candidate["free_bytes"]
            used = partition["Volumes"][0]["Size"] - free
        return {"checked_at":int(time.time()), "available":available, "health":health,
                "candidate_count":len(report.get("poolable_candidates",[])) if topology else None,
                "letter":letter, "target_free":free, "target_used":used, "overlaps":overlaps,
                "eligible":False, "changed":False}
    finally:
        _SCAN.release()


def request_check(action, ticket):
    if action not in _ACTIONS or type(ticket) is not str or not re.fullmatch("[0-9a-f]{32}",ticket):
        raise storage.Refused("invalid_command")
    store = _live_store()
    if not store:
        raise storage.Refused("store_unavailable")
    with storage._open(store.control,write=True) as db:
        state = store._state(db)
        box = _mail(store,db,state)
        now = int(time.time())
        if (state["rehearsal"] or state["paused"] or storage.unfinished(state) or not _active(box,now)
                or box.get("busy") or box.get("request") or ticket not in _tickets(box, now)):
            raise storage.Refused("worker_unavailable")
        box.update(request={"action":action, "issued":now, "id":ticket}, tickets={})
        _write(store,db,box)
    return {"queued":True}


class OwnerWatch:
    """One short-lived mailbox per local owner's unlocked foreground job."""
    def __init__(self, job, store, *, source):
        if store.owner != "local_owner" or not store.control.is_relative_to(source):
            raise storage.Refused("wrong_installation")
        self.job, self.store, self.source = job, store, source
        self.identity = secrets.token_hex(16)
        self.point = None
        self.origin = (time.time(),time.monotonic())

    def _clock_ok(self):
        wall,elapsed=time.time()-self.origin[0],time.monotonic()-self.origin[1]
        return wall>=0 and elapsed>=0 and abs(wall-elapsed)<=3

    def start(self):
        with storage._open(self.store.control,write=True) as db:
            state = self.store._state(db)
            box = _mail(self.store, db, state)
            now = int(time.time())
            if (state["rehearsal"] or state["paused"] or _active(box,now)
                    or (box.get("busy") and 0 <= now-box["seen"] < 360)):
                raise storage.Refused("watch_unavailable")
            if storage.unfinished(state):
                raise storage.PendingSave("unfinished_save")
            _write(self.store,db,{"authority":_binding(state), "watch":self.identity,
                                  "seen":now, "online":True, "busy":True})

    def _current(self, db):
        state = self.store._state(db)
        box = _mail(self.store,db,state)
        if box.get("watch") != self.identity or not box["online"] or state["paused"]:
            raise storage.Refused("expired_watch")
        return state, box

    def poll(self, *, due=False):
        # Idle polls never rewrite the witness. The capability expires on
        # restart or a generation / permission change. No delayed replay.
        now = int(time.time())
        with storage._open(self.store.control, recover=True) as db:
            _, box = self._current(db)
            if not due and not box.get("request") and 0 <= now-box["seen"] < 7:
                return None
        self.job._guard(self.source)
        # Only renew when the independent kit, catalog and observed point
        # still agree. This does not claim a new full recovery read.
        history, latest = self.job._load()
        if self.point != _point_identity(history, latest):
            raise HistoryError("Recheck the owner kit and the last recovery point.")
        with storage._open(self.store.control,write=True) as db:
            state, box = self._current(db)
            verify_order(state,latest)
            box["clock_ok"]=box.get("clock_ok",True) and self._clock_ok()
            now = int(time.time())
            if not _active(box, now):
                raise storage.Refused("expired_watch")
            # A normal save commits its intent before publishing the record.
            # Do not consume a request, renew proof or move the scheduled
            # deadline during that gap. A stranded intent expires the watch.
            if storage.unfinished(state) and (due or box.get("request")):
                return None
            request = box.pop("request", None)
            if request and not 0 <= now-request["issued"] < LIFETIME:
                request = None
            if due and request and request["action"] != "backup":
                # A series of preview clicks must never postpone a checkpoint.
                # Leave at most one unexpired read request for the next poll.
                box["request"] = request
                request = None
            action = request["action"] if request else "backup" if due else None
            if action and action not in _ACTIONS:
                raise storage.Refused("unknown_action")
            box.update(busy=bool(action), seen=now, command=request["id"] if request else None,
                       issued=request["issued"] if request else now)
            box["tickets"] = {} if action else _tickets(box, now) | {secrets.token_hex(16):now}
            _write(self.store,db,box)
            return action

    def run_action(self, action):
        if action not in _ACTIONS:
            raise storage.Refused("unknown_action")
        with storage._open(self.store.control, recover=True) as db:
            state, box = self._current(db)
            if not box.get("busy") or not 0 <= int(time.time()) - box.get("issued",box["seen"]) < LIFETIME:
                raise storage.Refused("inactive_request")
            if storage.unfinished(state):
                raise storage.PendingSave("unfinished_save")
            before = state["head"]
        result = None
        previous = None
        if action=="backup":
            _, previous = self.job._load()
            result = self.job.checkpoint(self.store, source=self.source)
        start = time.monotonic()
        history, latest = self.job._load()
        identity = _point_identity(history, latest)
        now = int(time.time())
        recovered = history.recover(latest, latest=latest, now=now)
        checked = history._catalog(latest)["verified"]
        point = json.loads(recovered["inventory.json"])
        if (not checked or checked["id"] != latest["id"]
                or not latest["recorded_at"] <= checked["at"] <= now
                or point["vault"] != state["vault"] or identity != _point_identity(history, latest)
                or (result and result["sequence"] != latest["sequence"])):
            raise HistoryError("Unable to reconcile versions.")
        self.point = identity
        evidence = {"last_backup":latest["recorded_at"], "covered_at":latest["covered_at"],
                    "restore_check_at":checked["at"],
                    "verified_at":int(time.time()), "verify_ms":round((time.monotonic()-start)*1000),
                    "head":before, "completed":box.get("command")}
        # Compare only isolated bytes. The dashboard receives counts, never
        # contents, paths, subjects, identifiers, grants or recovery material.
        if action=="preview":
            live, _, expiries = self.store.snapshot(now=now)
            saved = {n for n in recovered if n.startswith("records/")}
            current = {n for n in live if n.startswith("records/")}
            matching = {n for n in current & saved if live[n] == recovered[n]}
            evidence["preview_until"] = min(expiries.values(), default=None)
            evidence["preview"] = {
                "unchanged":len(matching), "newer":len(current-matching), "excluded":len(saved-current),
                "attachment_count":sum(n.startswith("files/") and "records/"+n.split("/")[1]+".json" in matching
                                       for n in recovered),
            }
        with storage._open(self.store.control,write=True) as db:
            current, box = self._current(db)
            if point["sequence"] > current["sequence"]:
                raise HistoryError("Stale local authority.")
            if current["head"] != before or current["intent"]:
                evidence.pop("preview",None)
            seen = int(time.time())
            if seen < evidence["verified_at"] or evidence["verified_at"] < now:
                raise HistoryError("Check the local clock.")
            verify_order(current,latest)
            box.update(evidence=evidence, busy=False, seen=seen, tickets={secrets.token_hex(16):seen},
                       clock_ok=box.get("clock_ok",True) and self._clock_ok())
            _write(self.store,db,box)
        response = result or {"verified_at":evidence["verified_at"], "activated":False}
        if not self.job.rehearsal:
            from .private_incidents import observe
            try:
                revision = latest["sequence"] * 2
                # A new point covers future changes. Preserve any earlier gap
                # before recording the new observation, even after downtime.
                if (previous and latest["parent"] == previous["id"]
                        and latest["recorded_at"] - previous["covered_at"] > 300):
                    observe("backup", "attention", revision=revision-1, expected_authority=_binding(state))
                overdue = seen - latest["covered_at"] > 300
                observe("backup", "attention" if overdue else "verified",
                        revision=revision+int(overdue), expected_authority=_binding(state))
            except UNAVAILABLE:
                # The operator needs to see the failure. Notification trouble
                # must never disable the next automatic checkpoint.
                response["incident_recording"] = "unverified"
        return response

    def stop(self):
        with storage._open(self.store.control,write=True) as db:
            state = self.store._state(db)
            box = _mail(self.store,db,state)
            if box.get("watch")==self.identity:
                _write(self.store,db,{})

    def watch(self, *, stop, report):
        # A save can start after poll, even immediately before snapshot().
        # Only retry that specific pre-snapshot condition, outside all DB
        # transactions. Never retry publication, storage or authority errors.
        cancelled = object()
        def after_save(operation):
            deadline = time.monotonic() + 8
            while True:
                try:
                    return operation()
                except storage.PendingSave:
                    if time.monotonic() >= deadline:
                        raise
                    if stop.wait(0.2):
                        return cancelled

        if after_save(self.start) is cancelled:
            return
        try:
            action = "backup"
            while True:
                if action:
                    if action=="backup":
                        deadline=time.monotonic()+240
                    result = after_save(lambda: self.run_action(action))
                    if result is cancelled:
                        return
                    report(result)
                if stop.wait(2):
                    return
                action = self.poll(due=time.monotonic()>=deadline)
        finally:
            self.stop()
