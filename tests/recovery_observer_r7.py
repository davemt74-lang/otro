"""Synthetic R7 witness and independent restart comparison. No physical fault injection.

Run in a disposable profile. Optional R7_OBSERVER_OUTPUT names a NEW directory
for redacted inputs, hashes and comparisons. These simulated files are suitable
for repeatable verifier tests only. Never stage them as evidence of a real drive.
"""
from __future__ import annotations

import base64
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import verify_recovery_r7 as audit

# No read or write to a user's application directory, even on a test failure.
WORK = tempfile.TemporaryDirectory(prefix="r7-observer-")
HOME = Path(WORK.name).resolve()
os.environ["HOMESERVER_DATA_DIR"] = str(HOME/"profile")
from private_store_r7 import fixture, turn, KEY, NOW
from app.database import initialize_database, db
from app.services import private_store as storage, pairing, https_bridge_session
from app.services.private_recovery_r7 import MemberRecovery
from app.services.private_checkpoints import CheckpointJob


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode()


def stamp(value):
    return sha256(value if isinstance(value, bytes) else encode(value)).hexdigest()


def attached(blobs):
    return {stamp(name): stamp(data) for name, data in blobs.items()}


def child_inventory(root, app, prior_cookie):
    """Reopen without any expected rows, acting only on a test-generated store."""
    store = storage.PrivateStore(root/"control", "owner", KEY)
    docs, _, _ = store.snapshot(now=NOW)
    inventory = json.loads(docs.pop("inventory.json"))
    with storage._open(store.control) as conn:
        state = store._state(conn)
    receipts = []
    for r in sorted(state["receipts"].values(), key=lambda item: item["sequence"]):
        receipts.append(dict(operation=stamp(r["operation"]), record=stamp(r["record"]),
                             sequence=r["sequence"], revision=r["revision"], digest=r["digest"],
                             delete=r["deleted"]))
    live, effects = [], []
    for path in list(docs):
        if not path.startswith("records/"):
            continue
        payload = json.loads(docs.pop(path))
        value = payload["record"]
        name = value["record"]
        blobs = {key:docs.pop(f"files/{name}/{key}.bin") for key in payload["links"]}
        value["files"] = {k:base64.b64encode(v).decode("ascii") for k,v in blobs.items()}
        live.append(dict(record=stamp(name), revision=payload["receipt"]["revision"],
                         digest=stamp(value), files=attached(blobs)))
        if "outcome" in value["data"]:
            effects.append(stamp(value["data"]["outcome"]))
    assert not docs and inventory["sequence"] == len(receipts)
    # Inspect the saved disposable identity. No enrollment or session creation.
    with db() as conn:
        identities = [dict(r) for r in conn.execute(
            "SELECT id,app_key,token_hash,status FROM paired_apps ORDER BY id")]
        prompts = conn.execute("SELECT COUNT(*) FROM pairing_requests WHERE status='pending'").fetchone()[0]
    current = pairing.authenticate(app)
    assert current
    from app.security import owner_session_matches
    return dict(receipts=receipts, records=live, effects=effects, pairing=stamp([identities,current]),
                pairing_prompts=prompts, pending=[stamp(op) for op in state.get("held", {})],
                withdrawn=[stamp(name) for name in inventory["withdrawn"]],
                grants=stamp([state["permission"],state["revoked"]]),
                remote_authority=bool(https_bridge_session.load_https_session()),
                sessions=int(owner_session_matches(prior_cookie)))


def inspect():
    # Invoked only by the test below. Never accept a command line data path.
    spec = json.load(sys.stdin)
    base = Path(spec["base"]).resolve(strict=True)
    assert base.parent == HOME.parent and base.name.startswith("r7-observer-")
    assert spec["case"] in ("before-0","before-1","after-0","after-1")
    from app.config import settings
    object.__setattr__(settings, "data_dir", base/"profile")
    print(json.dumps(child_inventory(base/spec["case"], spec["app"], spec["prior_cookie"])))


def isolated_run(*args, **kwargs):
    return subprocess.run([sys.executable,"-B",*args], check=False, timeout=60,
                          stdout=subprocess.PIPE, **kwargs)


class Evidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        initialize_database()
        request = pairing.create_pairing_request("vp3","VP3",["agent.chat"])
        pairing.approve_pairing_request(request["request_id"])
        cls.app = request["claim_token"]
        target = os.environ.get("R7_OBSERVER_OUTPUT")
        cls.evidence = Path(target) if target else HOME/"observer"
        assert cls.evidence.is_absolute()
        cls.evidence.mkdir(mode=0o700)
        sources = ("app/services/private_store.py", "app/services/private_recovery_r7.py",
                   "app/services/pairing.py", "scripts/verify_recovery_r7.py",
                   "tests/recovery_observer_r7.py")
        cls.candidate = stamp({p:stamp((ROOT/p).read_bytes()) for p in sources})

    def drill(self, member, before):
        # Both the app profile and the independent observer are simulated.
        case = ("before-" if before else "after-") + str(member)
        root = HOME/case
        store, nodes = fixture(root)
        store.fence(generation=1, revoke="old")
        spare = root/"spare"
        spare.mkdir()
        recovery = MemberRecovery(store, eligible=lambda path,level,index: path==spare and index==member)
        recovery.approve(spare,generation=2,index=member,owner_confirmed=True)
        self.assertTrue(store.status()["write_available"])
        t0 = time.perf_counter_ns()
        def ms():
            return (time.perf_counter_ns()-t0)//1_000_000

        base = dict(trial=stamp(os.urandom(32)),candidate=self.candidate,mode="simulated",
                    incident="member",level="protected")
        ack = []
        clocks = dict(start=ms())
        def commit(**kwargs):
            req = turn(generation=2,permission=2,**kwargs)
            expected = {"delete":False,"expires_at":None,"owner":"owner",**req}
            expected["files"] = {k:base64.b64encode(v).decode("ascii") for k,v in req["files"].items()}
            receipt = store.save(**req)
            self.assertEqual(receipt["status"],"rehearsal_verified")
            row = dict(operation=stamp(req["operation"]),record=stamp(req["record"]),
                       sequence=len(ack)+1,revision=req["prior"]+1,digest=stamp(expected),
                       delete=expected["delete"],files=attached(req["files"]),confirmed_ms=ms(),
                       effect=stamp(req["data"]["outcome"]) if "outcome" in req["data"] else None)
            self.assertEqual((receipt["sequence"],receipt["revision"],receipt["digest"]),
                             (row["sequence"],row["revision"],row["digest"]))
            ack.append(row)

        commit()
        commit(operation="edit",prior=1,data={"turn":"turn1","content":"second"})
        commit(operation="facts",record="knowledge",kind="knowledge",data={"value":"example"})
        commit(operation="fit",record="model",kind="fit",data={"fit":"old"})
        commit(operation="erase",record="model",kind="fit",delete=True,data={},prior=1,files={})
        commit(operation="job",record="work",kind="project",data={"outcome":"prepared-once"},files={})
        commit(operation="retain",record="new",kind="memory",data={"note":"last"})
        from app.security import OWNER_SESSION_TOKEN
        captured = child_inventory(root,self.app,OWNER_SESSION_TOKEN)
        self.assertEqual(captured["sessions"],1)
        self.assertEqual(captured["grants"],stamp([2,["old"]]))
        self.assertEqual(captured["pairing_prompts"],0)
        history, kit = HOME/(case+"-points"), HOME/(case+"-kit")
        history.mkdir()
        kit.mkdir()
        job = CheckpointJob(history,kit,"owner",os.urandom(32),rehearsal=True)
        self.assertEqual(job.checkpoint(store,source=root,initialize=True)["sequence"],1)
        observer = dict(base,ack=ack,pairing=captured["pairing"],grants=captured["grants"],
                        point_ms=ms(),pending=[stamp("unconfirmed")] if before else [])
        location = self.evidence/case
        location.mkdir()
        source = location/"observer.json"

        def detach():
            # Pin the independent reference before simulating member loss.
            observer["fault_ms"] = clocks["fault"] = ms()
            with source.open("xb") as stream:
                stream.write(encode(observer))
                stream.flush()
                os.fsync(stream.fileno())
            nodes[member+1].rename(root/"detached")

        if before:
            def fault(step, _):
                if step == "before_witness":
                    detach()
            with patch.object(storage,"_boundary",side_effect=fault):
                attempt = store.save(**turn(operation="unconfirmed",prior=2,generation=2,permission=2))
                self.assertEqual(attempt["status"],"pending")
        else:
            detach()
        pin = stamp(observer)
        self.assertEqual(recovery.step()["phase"],"degraded")
        clocks["detected"] = clocks["available"] = ms()
        self.assertEqual(store.read("msg1","me",now=NOW)[0]["data"]["content"],"second")
        self.assertEqual(store.read("knowledge","me",now=NOW)[0]["data"]["value"],"example")
        self.assertEqual(store.read("work","me",now=NOW)[0]["data"]["outcome"],"prepared-once")
        self.assertRaises(storage.Refused,store.read,"model","me",now=NOW)
        clocks["access"] = ms()
        if before:
            # Stop a disposable child after a real batch reaches the spare.
            stopped = isolated_run(ROOT/"tests/private_recovery_r7.py","--crash",str(root),"rebuilt_batch")
            self.assertEqual(stopped.returncode,74)
            self.assertTrue(store.status()["read_only"])
            self.assertEqual(store.read("msg1","me",now=NOW)[1]["revision"],2)
        for _ in range(16):
            status = recovery.step(limit=1)
            if status["phase"] == "verified":
                break
        self.assertEqual(status["phase"],"verified")
        self.assertFalse(status["zero_loss_certified"])
        clocks["repaired"] = ms()
        self.assertTrue(store.status()["write_available"])
        clocks["writes"] = ms()
        self.assertEqual(store.status()["sequence"],len(ack))
        self.assertEqual(job.checkpoint(store,source=root)["sequence"],2)
        self.assertEqual(job.review(now=int(time.time())),store.snapshot(now=NOW)[0])
        clocks["checkpoint"] = ms()

        boots = []
        for _ in range(2):
            result = isolated_run(__file__,"--inspect",input=encode(dict(base=str(HOME),case=case,
                                   app=self.app,prior_cookie=OWNER_SESSION_TOKEN)))
            self.assertEqual(result.returncode,0)
            boots.append(dict(json.loads(result.stdout), ms=ms()))
        clocks["complete"] = ms()
        inventory = dict(base,clock=clocks,boots=boots,continuous_local=True)
        recovered = location/"reopened.json"
        recovered.write_bytes(encode(inventory))
        result = isolated_run(ROOT/"scripts/verify_recovery_r7.py",source,recovered,"--pin",pin)
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode,0,report)
        self.assertTrue(report["matches"])
        self.assertFalse(report["release_authorized"])
        self.assertEqual(report["lost"],0)
        self.assertNotIn(self.app.encode(),result.stdout+source.read_bytes()+recovered.read_bytes())
        (location/"result.json").write_bytes(result.stdout)
        (location/"observer.sha256").write_text(pin+"\n")
        print("PASS simulated",case,"7 acknowledged, 2 restarts, 0 lost, access",report["elapsed_ms"],"ms")
        return observer, inventory

    def test_recovery_comparison(self):
        for member in (0,1):
            for before in (False,True):
                with self.subTest(member=member,before=before):
                    observer, inventory = self.drill(member,before)
        self.negative_controls(observer,inventory)
        self.objectives(observer,inventory)

    def negative_controls(self, observer, inventory):
        def corrupt_file(boot):
            files = next(r["files"] for r in boot["records"] if r["files"])
            files[next(iter(files))] = stamp("bad-file")
        mutations = [
            ("lost_confirmation", lambda b:b["receipts"].pop()),
            ("receipt_mismatch", lambda b:b["receipts"].pop(1)),
            ("receipt_mismatch", lambda b:b["receipts"][1].update(revision=4)),
            ("receipt_mismatch", lambda b:b["receipts"][0].update(sequence=3)),
            ("receipt_mismatch", lambda b:b["receipts"][4].update(delete=False)),
            ("receipt_mismatch", lambda b:b["receipts"][0].update(digest=stamp("bad"))),
            ("duplicate_operation", lambda b:b["receipts"].append(b["receipts"][0])),
            ("duplicate_record", lambda b:b["records"].append(b["records"][0])),
            ("record_or_attachment", corrupt_file),
            ("record_or_attachment", lambda b:b["records"].pop()),
            ("tombstones", lambda b:b["withdrawn"].clear()),
            ("effect_count_or_identity", lambda b:b["effects"].append(b["effects"][0])),
            ("effect_count_or_identity", lambda b:b["effects"].clear()),
            ("pending_operations", lambda b:b["pending"].clear()),
            ("pairing", lambda b:b.update(pairing=stamp("changed"))),
            ("grants", lambda b:b.update(grants=stamp("stale"))),
            ("authority_or_pairing_prompt", lambda b:b.update(sessions=1)),
            ("authority_or_pairing_prompt", lambda b:b.update(pairing_prompts=1)),
            ("authority_or_pairing_prompt", lambda b:b.update(remote_authority=True)),
        ]
        for which in (0,1):
            for expected, mutate in mutations:
                bad = deepcopy(inventory)
                mutate(bad["boots"][which])
                report = audit.compare(observer,bad)
                self.assertFalse(report["matches"])
                self.assertIn(expected,report["failures"])
        self.assertRaises(ValueError,audit.compare,observer,dict(inventory,boots=inventory["boots"][:1]))
        self.assertRaises(ValueError,audit.compare,observer,dict(inventory,body="private"))
        self.assertRaises(ValueError,audit.compare,observer,dict(inventory,trial=stamp("other")))
        self.assertRaises(ValueError,audit.compare,dict(observer,ack=observer["ack"]*2),inventory)
        frozen = deepcopy(inventory)
        frozen["boots"][1]["ms"] = frozen["boots"][0]["ms"]
        self.assertRaises(ValueError,audit.compare,observer,frozen)
        self.assertRaises(ValueError,audit.compare,observer,dict(inventory,clock=dict(inventory["clock"],access=True)))
        self.assertRaises(ValueError,audit.unique,[("same",1),("same",2)])
        self.assertRaises(ValueError,audit.load,self.evidence/"before-1"/"observer.json",stamp("wrong"))
        print("PASS",2*len(mutations),"restart mutations plus malformed evidence, mixed trial and pin mismatch")

    def objectives(self, src, target):
        for case, (origin,limit,strict) in audit.TARGETS.items():
            for delta in (-1,0,1):
                a,b = deepcopy(src),deepcopy(target)
                a["incident"] = b["incident"] = case
                c = b["clock"]
                c["detected"] = c["fault"]+1
                c["available"] = c["detected"]+100
                c["access"] = c[origin]+(limit or 1000)+delta
                c["writes"] = c["repaired"] = c["checkpoint"] = c["access"]+1
                for i,boot in enumerate(b["boots"]):
                    boot["ms"] = c["checkpoint"]+i+1
                c["complete"] = b["boots"][1]["ms"]+1
                report = audit.compare(a,b)
                self.assertEqual(report["matches"],limit is None or delta<0 or (delta==0 and not strict))
                if case == "disconnect":
                    self.assertFalse(audit.compare(a,dict(b,continuous_local=False))["matches"])
        for gap in (299_999,300_000,300_001):
            a,b = deepcopy(src),deepcopy(target)
            a["incident"] = b["incident"] = "site"
            a["point_ms"] = a["ack"][-2]["confirmed_ms"]
            a["fault_ms"] = a["point_ms"]+gap
            a["ack"][-1]["confirmed_ms"] = a["point_ms"]+1
            shift = a["fault_ms"] - b["clock"]["fault"]
            for key in audit.CLOCK[1:]:
                b["clock"][key] += shift
            for boot in b["boots"]:
                boot["ms"] += shift
                boot["receipts"].pop()
                boot["records"] = [r for r in boot["records"] if r["record"] != a["ack"][-1]["record"]]
            report = audit.compare(a,b)
            self.assertEqual(report["matches"],gap<=300_000)
            self.assertEqual(report["lost"],1)
            a["level"] = b["level"] = "maximum"
            self.assertFalse(audit.compare(a,b)["matches"])
        print("PASS recovery deadlines, 5-minute cutoff, bounded suffix and Maximum refusal")


if __name__ == "__main__":
    if sys.argv[1:] == ["--inspect"]:
        inspect()
    else:
        unittest.main(verbosity=2)
