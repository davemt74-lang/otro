"""Actual SQLite copies, restart boundaries and read-only recovery. All paths are disposable."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from unittest import TestCase, main
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from app.services import private_store as mod
from app.services.private_store import PrivateStore, Refused, Unavailable
from app.services.private_history import PrivateHistory

KEY = bytes(range(32))
NOW = int(time.time())


def fixture(root, mode="protected"):
    nodes = [root / name for name in ["control","one","two","site"]]
    for path in nodes:
        path.mkdir(parents=True)
    store = PrivateStore(nodes[0],"owner",KEY)
    store.initialize(nodes[1:1+mod.LEVELS[mode]],level=mode,rehearsal=mode!="local")
    return store, nodes


def turn(**changes):
    return dict(operation="op1",record="msg1",kind="turn",profile="me",actor="owner",generation=1,
                permission=1,prior=0,data={"content":"private-r7-test-string","turn":"turn1"},
                files={"attachment":b"document-55743"}) | changes


def stop_child():
    store = PrivateStore(Path(sys.argv[2]),"owner",KEY)
    def boundary(name,i):
        if name == sys.argv[3] and str(i) == sys.argv[4]:
            os._exit(91)
    mod._boundary=boundary
    store.save(**turn(operation="op2",prior=1,data={"content":"second","turn":"turn1"}))
    raise AssertionError("interruption not reached")


class SaveTests(TestCase):
    def setUp(self):
        loc=tempfile.TemporaryDirectory()
        self.addCleanup(loc.cleanup)
        self.root=Path(loc.name).resolve()
        self.store,self.nodes=fixture(self.root)

    def test_replay_restart_and_isolation(self):
        receipt=self.store.save(**turn())
        self.assertEqual(receipt["status"],"rehearsal_verified")
        reopened=PrivateStore(self.nodes[0],"owner",KEY)
        self.assertEqual(reopened.save(**turn()),receipt)
        self.assertEqual(reopened.status()["sequence"],1)
        self.assertFalse(reopened.status()["zero_loss_certified"])
        self.assertRaises(Refused,reopened.save,**turn(data={"changed":True}))
        self.assertRaises(Refused,reopened.save,**turn(operation="other"))
        self.assertRaises(Refused,reopened.read,"msg1","other",now=NOW)
        self.assertRaises(Unavailable,PrivateStore(self.nodes[0],"owner",os.urandom(32)).status)
        for path in self.root.rglob("*.sqlite3"):
            content=path.read_bytes()
            for raw in (b"document-55743",b"private-r7-test-string",b"msg1",KEY):
                self.assertNotIn(raw,content)

    def test_competing_writers(self):
        def save(index):
            try:
                return self.store.save(**turn(operation="action"+str(index)))["status"]
            except Refused:
                return "conflict"
        with ThreadPoolExecutor(max_workers=5) as pool:
            outcomes=list(pool.map(save,range(5)))
        self.assertEqual(outcomes.count("rehearsal_verified"),1)
        self.assertEqual(self.store.status()["sequence"],1)

    def test_member_loss_on_both_sides_of_confirmation(self):
        for index in (1,2):
            with self.subTest(index=index):
                store,nodes=fixture(self.root/f"pair{index}")
                original=store.save(**turn())
                anchor=store.recovery_anchor()
                lost=nodes[index].with_name("missing")
                nodes[index].rename(lost)
                self.assertEqual(store.read("msg1","me",now=NOW)[1],original)
                self.assertTrue(store.status()["read_only"])
                self.assertEqual(store.save(**turn(operation="op2",prior=1))["status"],"pending")
                self.assertFalse(nodes[index].exists())
                nodes[index].mkdir()
                self.assertEqual(store.save(**turn(operation="op2",prior=1))["status"],"pending")
                self.assertFalse(list(nodes[index].iterdir()))
                nodes[index].rmdir()
                lost.rename(nodes[index])
                self.assertEqual(store.save(**turn(operation="op2",prior=1))["revision"],2)
                later=store.recovery_anchor()
                latest=hashlib.sha256(later).hexdigest()
                shutil.rmtree(nodes[index])
                shutil.rmtree(nodes[0])
                with self.assertRaises(Refused):
                    store.recover_member(nodes[3-index],anchor,trusted_sha256=latest,now=NOW)
                recovered=store.recover_member(nodes[3-index],later,trusted_sha256=latest,now=NOW)
                self.assertEqual(base64.b64decode(recovered["msg1"]["files"]["attachment"]),b"document-55743")
                self.assertEqual(recovered["msg1"]["operation"],"op2")

    def test_before_after_each_write(self):
        cases=[("intent",-1),("before_witness",-1),("after_witness",-1)]
        cases.extend((phase,index) for phase in ("before_value","after_value","before_receipt","after_receipt")
                     for index in (0,1))
        for n,(name,index) in enumerate(cases):
            with self.subTest(name=name,index=index):
                store,nodes=fixture(self.root/str(n))
                first=store.save(**turn())
                child=subprocess.run([sys.executable,"-B",__file__,"kill",str(nodes[0]),name,str(index)],timeout=35)
                self.assertEqual(child.returncode,91)
                reopened=PrivateStore(nodes[0],"owner",KEY)
                seen=reopened.read("msg1","me",now=NOW)[1]
                if name!="after_witness":
                    self.assertEqual(seen,first)
                    self.assertRaises(Refused,reopened.save,**turn(operation="different",prior=1))
                else:
                    self.assertEqual(seen["operation"],"op2")
                second=turn(operation="op2",prior=1,data={"content":"second","turn":"turn1"})
                receipt=reopened.save(**second)
                self.assertEqual(receipt["revision"],2)
                self.assertEqual(receipt,reopened.save(**second))
                self.assertEqual(reopened.read("msg1","me",now=NOW)[0]["data"]["content"],"second")

    def test_paused_handoff_and_revocation(self):
        # Seed and catch up on a synthetic original. Switch only at a known head.
        store=self.store
        store.save(**turn())
        initial=store.snapshot(now=NOW)
        store.save(**turn(operation="edit",prior=1))
        current=store.snapshot(now=NOW)
        self.assertNotEqual(initial[1],current[1])
        self.assertEqual(store.fence(generation=1,pause=True),2)
        self.assertRaises(Refused,store.save,**turn(prior=2,operation="late"))
        self.assertEqual(store.fence(generation=2),3)
        self.assertRaises(Refused,store.save,**turn(prior=2,operation="late"))
        self.assertEqual(store.save(**turn(operation="new",generation=3,prior=2))["revision"],3)
        self.nodes[2].rename(self.root/"held")
        self.assertEqual(store.save(**turn(operation="delayed",generation=3,prior=3))["status"],"pending")
        store.fence(generation=3,revoke="me")
        (self.root/"held").rename(self.nodes[2])
        self.assertRaises(Refused,store.save,**turn(operation="delayed",generation=3,prior=3))
        self.assertRaises(Refused,store.read,"msg1","me",now=NOW)
        self.assertRaises(Refused,store.save,**turn(operation="delayed",generation=4,permission=2,prior=3))
        self.assertNotIn("records/msg1.json",store.snapshot(now=NOW)[0])

    def test_corrupt_and_replaced_members(self):
        store=self.store
        store.save(**turn())
        with closing(sqlite3.connect(mod._database(self.nodes[1]))) as db, db:
            db.execute("UPDATE sealed SET ciphertext=zeroblob(95) WHERE slot='value/op1'")
        self.assertEqual(store.read("msg1","me",now=NOW)[1]["revision"],1)
        self.assertEqual(store.save(**turn(operation="after",prior=1))["status"],"pending")
        self.nodes[2].rename(self.root/"held")
        self.assertRaises(Unavailable,store.read,"msg1","me",now=NOW)

    def test_no_production_claim_or_remote_downgrade(self):
        control=self.root/"real"
        control.mkdir()
        self.assertRaises(Refused,PrivateStore(control,"owner",KEY).initialize,self.nodes[1:3],level="protected")
        self.assertEqual(list(control.iterdir()),[])
        self.assertRaises(Refused,PrivateStore(control,"owner",KEY).initialize,[control])
        store, nodes=fixture(self.root/"multi","maximum")
        nodes[3].rename(self.root/"offline")
        self.assertEqual(store.save(**turn())["status"],"pending")
        (self.root/"offline").rename(nodes[3])
        self.assertEqual(len(store.save(**turn())["members"]),3)

    def test_validation_and_retention(self):
        store=self.store
        for field in ("session_token","rawFrame","reaction","password","grant","private_key"):
            self.assertRaises(Refused,store.save,**turn(data={"extra":[{field:"sensitive"}]}))
        self.assertRaises(Refused,store.save,**turn(actor="another"))
        self.assertRaises(Refused,store.save,**turn(files={"../escape":b"x"}))
        self.assertRaises(Refused,store.save,**turn(kind="recording"))
        store.save(**turn(kind="recording",expires_at=NOW+3600))
        self.assertRaises(Refused,store.save,**turn(kind="recording",operation="extend",expires_at=NOW+7200,prior=1))
        self.assertRaises(Refused,store.read,"msg1","me",now=None)
        self.assertNotEqual(store.snapshot(now=NOW)[1],store.snapshot(now=NOW+3600)[1])
        self.assertRaises(Refused,store.read,"msg1","me",now=NOW+3600)

    def test_stale_ledger_and_mixed_attachment(self):
        from app.services.private_history import HistoryError
        store=self.store
        target=self.root/"copies"
        target.mkdir()
        history=PrivateHistory(target,"owner",{1:os.urandom(32)},rehearsal=True)
        store.save(**turn())
        initial,head,_=store.snapshot(now=NOW)
        def capture(files,head):
            return history.capture(files,head,covered_at=NOW,now=NOW,source=self.nodes[1],key_version=1)
        capture(initial,head)
        changed=initial | {"files/msg1/attachment.bin": b"document-55555"}
        self.assertRaises(HistoryError,capture,changed,head)
        self.assertRaises(Refused,store.save,**turn(prior=1,operation="op2",data={"turn":"another"}))
        store.save(**turn(prior=1,operation="op2",delete=True,data={},files={}))
        current,head2,_=store.snapshot(now=NOW)
        latest=capture(current,head2)
        self.assertRaises(HistoryError,capture,initial,head)
        self.assertEqual(history.recover(latest,latest=latest,now=NOW),current)

    def test_fenced_copy_and_cutover(self):
        # The original in this drill is a disposable SQLite installation.
        # No copy or cutover action is available through the owner API.
        source, paths=fixture(self.root/"original","local")
        target=self.store
        ledger=[]
        def submit(**changes):
            operation=turn(**changes)
            self.assertEqual(source.save(**operation)["status"],"saved_locally")
            ledger.append(operation)
        def reconcile():
            for operation in ledger:
                self.assertEqual(target.save(**operation)["revision"],operation["prior"]+1)
        submit()
        submit(record="discard",operation="op2")
        reconcile()
        old=source.status()["head"]
        submit(operation="edit",prior=1,files={"attachment":b"updated"})
        submit(operation="remove",record="discard",prior=1,data={},delete=True,files={})
        self.assertRaises(Refused,source.fence,generation=1,pause=True,expected_head=old)
        self.assertTrue(source.status()["write_available"])
        self.assertEqual(source.fence(generation=1,pause=True,expected_head=source.status()["head"]),2)
        self.assertRaises(Refused,source.save,**turn(operation="late",generation=2,prior=2))
        reconcile()
        def compare(store):
            with mod._open(store.control) as db:
                state=store._state(db)
                return {k:tuple(v[f] for f in ("operation","digest","permission","subject","revision","deleted"))
                        for k,v in state["latest"].items()}
        self.assertEqual(compare(source), compare(target))
        self.assertEqual(source.read("msg1","me",now=NOW)[0],target.read("msg1","me",now=NOW)[0])
        self.assertRaises(Refused,target.read,"discard","me",now=NOW)
        expected=target.status()["head"]
        self.assertEqual(target.fence(generation=1,expected_head=expected),2)
        self.assertRaises(Refused,target.fence,generation=1,expected_head=expected)
        self.assertRaises(Refused,target.save,**turn(prior=2,operation="stale"))
        self.nodes[1].rename(self.root/"removed")
        retry=turn(generation=2,prior=2,operation="after")
        self.assertEqual(target.save(**retry)["status"],"pending")
        self.assertTrue(source.status()["read_only"])
        self.assertEqual(source.read("msg1","me",now=NOW)[1]["revision"],2)
        (self.root/"removed").rename(self.nodes[1])
        self.assertEqual(target.save(**retry)["revision"],3)
        self.assertEqual(source.read("msg1","me",now=NOW)[1]["revision"],2)

    def test_restored_old_witness_cannot_revive_a_deleted_record(self):
        self.store.save(**turn())
        old=[mod._database(p).read_bytes() for p in self.nodes[:2]]
        self.store.save(**turn(operation="remove",prior=1,data={},files={},delete=True))
        for p,raw in zip(self.nodes,old):
            mod._database(p).write_bytes(raw)
        self.assertRaises(Unavailable,self.store.read,"msg1","me",now=NOW)
        self.assertRaises(Unavailable,self.store.snapshot,now=NOW)
        self.assertFalse(self.store.status()["write_available"])

    def test_history_and_deletion(self):
        store=self.store
        target=self.root/"history"
        target.mkdir()
        history=PrivateHistory(target,"owner",{1:os.urandom(32)},rehearsal=True)
        store.save(**turn())
        store.save(**turn(operation="op3",record="msg2"))
        def capture(now):
            files,head,expiry=store.snapshot(now=now)
            return history.capture(files,head,covered_at=now,now=now,source=self.nodes[1],
                                   expires_at=expiry,key_version=1)
        before=capture(NOW)
        store.save(**turn(operation="erase",prior=1,delete=True,files={},data={}))
        self.assertRaises(Refused,store.save,**turn(operation="resurrect",prior=2))
        latest=capture(NOW+300)
        contents=history.recover(before,latest=latest,now=NOW+300)
        self.assertNotIn("records/msg1.json",contents)
        self.assertNotIn("files/msg1/attachment.bin",contents)
        self.assertEqual(contents["files/msg2/attachment.bin"],b"document-55743")
        self.assertEqual(json.loads(contents["records/msg2.json"])["receipt"]["operation"],"op3")

    def test_member_vanishing_before_publish(self):
        self.store.save(**turn())
        def interrupt(name, index):
            if name=="before_witness":
                self.nodes[1].rename(self.root/"offline")
        with patch.object(mod,"_boundary",side_effect=interrupt):
            self.assertEqual(self.store.save(**turn(operation="op2",prior=1))["status"],"pending")
        self.assertEqual(self.store.read("msg1","me",now=NOW)[1]["revision"],1)
        (self.root/"offline").rename(self.nodes[1])
        self.assertEqual(self.store.save(**turn(operation="op2",prior=1))["revision"],2)


if __name__ == "__main__":
    if sys.argv[1:2]==["kill"]:
        stop_child()
    else:
        main(verbosity=2)
