"""Local member replacement under a surviving, independently located authority.

No network election, path supplied by a browser, deletion, in-place repair or
rollback to an earlier point. Live protected stores require separate device evidence.
The service owns the SQLite write lease for each transition. A staged spare
has no authority, even if a crash leaves a complete copy on it.
"""
from __future__ import annotations

import base64
import json
import math
from pathlib import Path
import secrets
import shutil
import sqlite3
import time

from . import private_store as s

_FAILURES = (s.Unavailable, OSError, sqlite3.Error)
_RESERVE = 64 * 1024 * 1024


def _require(value, reason):
    if not value:
        raise s.Refused(reason)


def _audit(state):
    """Reproduce the confirmed chain, including superseded receipts and deletes."""
    head, latest = "0" * 64, {}
    receipts = sorted(state["receipts"].values(), key=lambda r:r["sequence"])
    for index, item in enumerate(receipts,1):
        payload = dict(item)
        stamp = payload.pop("head")
        previous = latest.get(item["record"], {})
        _require(item["previous"] == head and item["sequence"] == index
                 and state["receipts"][item["operation"]] == item
                 and state["owner"] == item["owner"] and state["vault"] == item["vault"]
                 and item["revision"] == previous.get("revision",0)+1
                 and not previous.get("deleted") and stamp == s._digest(s._json(payload)),
                 "inconsistent_receipts")
        head = stamp
        latest[item["record"]] = item
    _require(len(receipts)==state["sequence"] and head==state["head"]
             and latest == state["latest"], "inconsistent_head")


def _inventory(store, state, member):
    with store._member(member) as db:
        store._check_cursor(db,state)
        if db.execute("PRAGMA quick_check").fetchone()!=("ok",):
            raise s.Unavailable("failed_integrity")
        return sum(len(store._verified(db,r)) for r in state["latest"].values())


def _put(store, db, state):
    store._put(db,"witness",s._json(state),mutable=True)


def _bind(state):
    return [state[k] for k in ("vault","generation","permission","sequence","head")]


def _slot(receipt):
    return receipt.get("slot",receipt["operation"])


def _point(job, state, now):
    """A sole missing local member may only use an exact, authorized point.

    History is content-only. Never replace the witness, permissions, receipts,
    purchases or sessions from a kit. Missing live content blocks activation.
    """
    files = job.review(now=now)
    _require("inventory.json" in files, "missing_recovery_inventory")
    inventory = json.loads(files["inventory.json"])
    _require(_bind(inventory)==_bind(state), "recovery_point_differs")
    values = {}
    for name,r in state["latest"].items():
        if r["deleted"]:
            fields = ("operation","record","kind","owner","profile","actor","permission","generation","expires_at")
            req = {k:r[k] for k in fields}
            req.update(delete=True,prior=r["revision"]-1,data={},files={})
        else:
            _require(s.PrivateStore._visible(state,r,now) and r["kind"]!="purchase",
                     "isolated_owner_review_required")
            _require("records/"+name+".json" in files, "missing_recovery_record")
            record = json.loads(files["records/"+name+".json"])
            _require(record["receipt"]==r, "wrong_recovery_receipt")
            req = record["record"]
            _require(all(f"files/{name}/{key}.bin" in files for key in record["links"]),
                     "missing_recovery_attachment")
            req["files"] = {key:base64.b64encode(files[f"files/{name}/{key}.bin"]).decode("ascii")
                            for key in record["links"]}
        raw = s._json(req)
        _require(s._digest(raw)==r["digest"],"wrong_recovered_bytes")
        values[name] = raw
    return values


class MemberRecovery:
    """Run from the owner's local supervisor. A physical verifier is never inferred.

    eligible(path, level, index) is a trusted, fresh inventory check of the
    selected disk and its failure domain. A missing verifier cannot approve
    a spare. The third (remote) Maximum member cannot be replaced locally.
    """

    def __init__(self, store, *, eligible=None, clock=time.time, monotonic=time.perf_counter):
        self.store = store
        self.eligible = eligible
        self.clock, self.monotonic = clock, monotonic
        self._origin = None

    def _spare_ok(self, state, path, index, size):
        _require(0 <= index < min(2,len(state["members"])), "spare_not_qualified")
        if "disk" in state:
            from . import protected_disks_r7 as disks
            if "spare" in state:
                disks.check_mount(path, state["spare"]["disk"])
            elif state.get("recovery", {}).get("phase") == "committed":
                disks.verify(self.store.control, state)
        else:
            _require(callable(self.eligible) and self.eligible(path,state["level"],index) is True,
                     "spare_not_qualified")
        _require(shutil.disk_usage(path).free >= _RESERVE + size, "spare_space")

    def approve(self, path: Path, *, generation, index, owner_confirmed):
        """Prepare one empty directory. Never claim an existing installation."""
        path = Path(path)
        with s._open(self.store.control,write=True) as db:
            state = self.store._state(db)
            rec = state.get("recovery")
            _require(owner_confirmed is True and s._number(generation)==state["generation"]
                     and type(index) is int
                     and ("spare" not in state or ("disk" in state and rec and rec["phase"]=="degraded"
                                                  and index != state["spare"]["marker"]["index"]))
                     and (not rec or (rec["phase"]=="degraded" and rec["index"]==index))
                     and (not state["paused"] or rec), "approval_required")
            identity = s._safe(path,directory=True)
            for root in [self.store.control]+[Path(m["path"]) for m in state["members"]]:
                _require(not (root.is_relative_to(path) or path.is_relative_to(root)), "overlap")
            _require(not any(path.iterdir()), "unused_directory_required")
            if not state["rehearsal"]:
                _require(identity[0] not in {state["control"][0],*(m["identity"][0] for m in state["members"])},
                         "separate_destination_required")
            if "disk" in state:
                from . import protected_disks_r7 as disks
                binding = disks.spare_binding(self.store.control, state, index, path)
            self._spare_ok(state,path,index,0)
            marker = dict(vault=state["vault"],id=secrets.token_hex(16),index=index)
            with s._open(path,create=True) as target:
                self.store._put(target,"member",s._json(marker))
            _require(identity==s._safe(path,directory=True),"spare_changed")
            if "spare" in state:
                # A preapproved target for the other slot cannot serve this
                # failure. Preserve it and its marker without erasing anything.
                state.setdefault("retired_spares", []).append(state.pop("spare"))
            state["spare"]=dict(path=str(path),identity=identity,marker=marker,
                                file_id=s._safe(s._database(path),directory=False))
            if "disk" in state:
                state["spare"]["disk"] = binding
                disks.flush(state["spare"])
            _put(self.store,db,state)

    def _elapsed(self, rec):
        wall = self.clock()-rec["start"]
        if not math.isfinite(wall) or wall<0 or self._origin is None or self._origin[0]!=rec["incident"]:
            return None
        elapsed = self.monotonic()-self._origin[1]
        if not math.isfinite(elapsed) or elapsed<0 or abs(elapsed-wall)>3:
            return None
        return round(elapsed*1000)

    def _begin(self,state):
        # Start the clock before probing. Multiple or contradictory failures
        # never elect a newer-looking member. Only the witness selects a head.
        start, tick = self.clock(), self.monotonic()
        _audit(state)
        bad, sizes, conflict = [], [], False
        for i,m in enumerate(state["members"]):
            try:
                sizes.append(_inventory(self.store,state,m))
            except _FAILURES as exc:
                bad.append(i)
                if isinstance(exc,(s.Unavailable,sqlite3.DatabaseError)):
                    conflict=True
        if not bad:
            return
        i = bad[0]
        local = state["level"]=="local"
        session = secrets.token_hex(16)
        self._origin = (session,tick)
        rec = dict(incident=session, start=start, index=i, length=max(sizes,default=0),
                   phase="degraded", quarantined=state["members"][i]["marker"]["id"],
                   original=_bind(state), copied=0, essential_ms=None, revision=1)
        if conflict or len(bad)!=1 or i==2 or local:
            rec["phase"]="restricted"
            if not conflict and len(bad)==1 and i==2:
                rec["phase"]="remote_wait"
                rec["essential_ms"]=self._elapsed(rec)
        else:
            rec["essential_ms"]=self._elapsed(rec)
        if state["intent"]:
            intent = state["intent"]
            state.setdefault("held",{})[intent["operation"]]=dict(
                generation=state["generation"],digest=intent["digest"])
            if "room_binding" in intent:
                state["held"][intent["operation"]]["room_binding"] = intent["room_binding"]
            state["intent"]=None
        state["paused"]=True
        state["generation"]+=1
        state["recovery"]=rec

    def _approved_point(self, state, job):
        rec = state["recovery"]
        _require(state["level"]=="local" and job.owner==state["owner"] and
                 (state["rehearsal"] or not job.rehearsal), "owner_kit_required")
        original = state | {"generation":rec["original"][1]}
        _require(_bind(original)==rec["original"],"point_changed")
        return _point(job,original,int(self.clock()))

    def preview(self, job):
        with s._open(self.store.control, recover=True) as db:
            state=self.store._state(db)
            rec=state["recovery"]
            _require(rec["phase"]=="restricted", "no_replacement_needed")
            values=self._approved_point(state,job)
            return dict(incident=rec["incident"],generation=state["generation"],
                        sequence=state["sequence"],records=len(values),bytes=sum(map(len,values.values())),
                        replacements=0,head=state["head"])

    def accept_point(self, job, *, preview, owner_confirmed):
        """Only the stopped local owner can approve a full exact-head reconstruction."""
        _require(owner_confirmed is True and self.preview(job)==preview, "review_required")
        with s._open(self.store.control,write=True) as db:
            state=self.store._state(db)
            rec=state["recovery"]
            _require(rec["incident"]==preview["incident"] and rec["phase"]=="restricted"
                     and state["generation"]==preview["generation"], "stale_preview")
            self._approved_point(state,job)
            rec.update(phase="degraded",length=preview["bytes"],approved_point=True)
            _put(self.store,db,state)

    def _copy(self,state,rec,spare,limit,job):
        store=self.store
        records=sorted(state["latest"].items())
        end=min(len(records),rec["copied"]+limit)
        source=next(iter(store._readable(state)),None)
        if rec.get("approved_point"):
            values=self._approved_point(state,job)
        else:
            _require(source is not None, "no_survivor")
            with store._member(source) as db:
                store._check_cursor(db,state)
                values={n:store._verified(db,r) for n,r in records[rec["copied"]:end]}
        with store._member(spare,write=True) as db:
            for name,r in records[rec["copied"]:end]:
                slot=_slot(r)
                store._put(db,"value/"+slot,values[name])
                store._put(db,"receipt/"+slot,s._json(r))
                store._verified(db,r)
            if end==len(records):
                store._put(db,"cursor",s._json([state["sequence"],state["head"],None]))
        s._boundary("rebuilt_batch",end)
        rec.update(copied=end,phase="staged" if end==len(records) else "rebuilding",revision=rec["revision"]+1)

    def _advance(self,state,limit,job):
        rec=state["recovery"]
        index=rec["index"]
        if rec["phase"]=="restricted":
            return
        _audit(state)
        if rec["phase"]=="remote_wait":
            # Never substitute another local directory for the off-site member.
            # Only the originally bound, complete third copy can rejoin.
            try:
                for item in state["members"]:
                    _inventory(self.store,state,item)
            except FileNotFoundError:
                return
            rec.update(phase="committed",revision=rec["revision"]+1)
            return
        if rec["phase"]=="committed":
            for item in state["members"]:
                _inventory(self.store,state,item)
                # Retain pending bytes, but remove the uncommitted cursor lead
                # so each member can be opened with the confirmed owner anchor.
                with self.store._member(item,write=True) as db:
                    self.store._check_cursor(db,state)
                    if json.loads(self.store._get(db,"cursor"))[:2]!=[state["sequence"],state["head"]]:
                        self.store._put(db,"cursor",s._json([state["sequence"],state["head"],None]),mutable=True)
            projection = {k:state[k] for k in ("vault","owner","latest","revoked","head","sequence",
                                              "permission","generation","members","rehearsal")}
            anchor=self.store._seal("recovery",s._json(projection))
            for member in state["members"]:
                self.store.recover_member(Path(member["path"]),anchor,
                                          trusted_sha256=s._digest(anchor),now=int(self.clock()))
            if index!=2:
                self._spare_ok(state,Path(state["members"][index]["path"]),index,0)
            if "disk" in state:
                from . import protected_disks_r7 as disks
                for member in state["members"]:
                    with self.store._member(member, write=True) as db:
                        self.store._put(db, "committed-view", s._json(projection), mutable=True)
                    disks.flush(member)
                    with self.store._member(member) as db:
                        _require(self.store._get(db, "committed-view") == s._json(projection),
                                 "cutover_view_mismatch")
                state.pop("confirmation_due", None)
            s._boundary("verified_cutover",index)
            duration=self._elapsed(rec)
            rec.update(phase="verified",revision=rec["revision"]+1,rebuild_ms=duration,
                       writes_ms=duration,sequence=state["sequence"],confirmed_losses=0)
            if rec["essential_ms"] is None and rec.get("approved_point"):
                rec["essential_ms"]=duration
            state.setdefault("recovery_history",[]).append(state.pop("recovery"))
            del state["recovery_history"][:-32]
            state["paused"]=False
            return
        spare=state.get("spare")
        if not spare or spare["marker"]["index"]!=index:
            return
        self._spare_ok(state,Path(spare["path"]),index,rec["length"]*2 if rec["copied"]==0 else 0)
        if rec["phase"]!="staged":
            self._copy(state,rec,spare,limit,job)
            return
        if rec.get("approved_point"):
            self._approved_point(state,job)
        for item in [*self.store._readable(state),spare]:
            _inventory(self.store,state,item)
        if "disk" in state:
            from . import protected_disks_r7 as disks
            _require(spare["disk"] == disks.spare_binding(self.store.control, state, index,
                                                           Path(spare["path"])), "spare_changed")
            disks.flush(spare)
        s._boundary("before_member_commit",index)
        rec["retired"]=state["members"][index]
        state["members"][index]=state.pop("spare")
        rec.update(phase="committed",revision=rec["revision"]+1)
        state["generation"]+=1

    def step(self, *, limit=16, job=None):
        _require(type(limit) is int and 1<=limit<=64,"invalid_batch")
        with s._open(self.store.control,write=True) as db:
            state=self.store._state(db)
            before=s._digest(s._json(state))
            if state.get("recovery"):
                self._advance(state,limit,job)
            elif not state["paused"]:
                self._begin(state)
            if before!=s._digest(s._json(state)):
                from .private_incidents import storage_transition
                storage_transition(self.store,db,state)
                _put(self.store,db,state)
            phase=state.get("recovery",{}).get("phase")
        if phase=="committed":
            s._boundary("after_member_commit",-1)
        return self.status()

    def status(self):
        with s._open(self.store.control, recover=True) as db:
            state=self.store._state(db)
            rec=state.get("recovery") or (state.get("recovery_history") or [{}])[-1]
            public={k:rec.get(k) for k in ("incident","revision","phase","copied","essential_ms",
                                         "writes_ms","rebuild_ms","confirmed_losses")}
            public.update(generation=state["generation"],records=len(state["latest"]),
                          writes_paused=state["paused"],pending=len(state.get("held",{}))+int(s.unfinished(state)),
                          zero_loss_certified=False)
            return public

    def watch(self, *, stop, report, job=None):
        """No dependency on a browser, network or model. Retry only local inspection."""
        while not stop.is_set():
            try:
                result=self.step(job=job)
            except (*_FAILURES,ValueError,KeyError,TypeError):
                result={"phase":"review_required","writes_paused":True,"zero_loss_certified":False}
            report(result)
            if stop.wait(1 if result["phase"] in ("rebuilding","staged","committed") else 5):
                break


def measure_essentials(job, *, verify_owner, authorized_view, knowledge_check,
                       target_seconds, elapsed_before=0, now=time.time, timer=time.perf_counter):
    """Measure an isolated restore against independently retained evidence.

    The host supplies current permission, deletion, inventory and receipt proof,
    plus a known-answer query. Only counts and timings leave the probe.
    Use the high-resolution counter for reads that can finish within one
    Windows clock tick. A stationary counter still cannot prove a rate.
    No interpolation to larger data sets or claim of write or player readiness.
    """
    _require(type(target_seconds) is int and target_seconds in (60,900,1800,3600)
             and type(elapsed_before) in (int,float) and math.isfinite(elapsed_before)
             and elapsed_before>=0, "invalid_recovery_clock")
    start=timer()
    wall=now()
    _require(verify_owner(job.owner) is True, "owner_locked")
    ready=timer()
    contents=job.review(now=int(now()))
    read=timer()
    inventory=json.loads(contents["inventory.json"])
    records={name[8:-5]:json.loads(raw) for name,raw in contents.items() if name.startswith("records/")}
    digest=s._digest(s._json({n:s._digest(raw) for n,raw in contents.items()}))
    _require(authorized_view(inventory,digest) is True, "authority_not_current")
    for name,record in records.items():
        r=record["receipt"]
        _require(r["record"]==name and not r["deleted"] and name not in inventory["withdrawn"]
                 and r["owner"]==job.owner and r["vault"]==inventory["vault"]
                 and r["sequence"]<=inventory["sequence"],"record_not_current")
    _require(knowledge_check({name:r["record"]["data"] for name,r in records.items()
                              if r["receipt"]["kind"]=="knowledge"}) is True,"query_unverified")
    end_wall=now()
    _require(verify_owner(job.owner) is True and authorized_view(inventory,digest) is True
             and all(r["receipt"]["expires_at"] is None or end_wall<r["receipt"]["expires_at"]
                     for r in records.values()),"authority_changed")
    end=timer()
    size=sum(map(len,contents.values()))
    trusted=(start<=ready<read<=end and end_wall>=wall and abs((end-start)-(end_wall-wall))<=3)
    return dict(records=len(records),bytes=size,setup_ms=round((ready-start)*1000) if trusted else None,
                read_ms=round((read-ready)*1000) if trusted else None,
                verify_ms=round((end-read)*1000) if trusted else None,
                read_bytes_per_second=int(size/(read-ready)) if trusted else None,
                incident_ms=round((elapsed_before+end-start)*1000) if trusted else None,
                target_seconds=target_seconds,within_target=(end-start+elapsed_before<target_seconds) if trusted else None,
                activated=False,write_access=False,playback_verified=False)
