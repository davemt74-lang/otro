"""Exercise the production receipt path on disposable stores with mock disk inventory.

Use --separate-volumes for a second Linux trial on three filesystems. No test
certifies a physical device, enrolls real storage, or recovers a live session.
"""
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from private_store_r7 import turn, KEY, NOW
from storage_eligibility_r7 import layout
from private_channel_r7 import Fixtures, CHAT
from app.services import private_store as s, protected_disks_r7 as disks
from app.services.private_recovery_r7 import MemberRecovery


def operation(**args):
    return turn(actor="local_owner", required_level="protected", **args)


def pin(path):
    return {"volume":path.name, "device":"disk-" + path.name}


def bindings(control, members):
    return list(map(pin, [control, *members]))


def store_at(root):
    paths = [root / name for name in ("boot", "one", "two", "spare")]
    for p in paths:
        p.mkdir(parents=True)
    store = s.PrivateStore(paths[0], "local_owner", KEY)
    store.initialize(paths[1:3], level="protected")
    return store, paths


class Inventory(unittest.TestCase):
    def test_independent_hardware_and_proof(self):
        rows = layout()
        for disk in rows["Physical"]:
            disk["WriteCache"] = False
        paths = ["C:/authority", "D:/one", "E:/two"]
        with patch.object(disks, "_volume", side_effect=lambda path:"volume"+str(ord(path[0])-67)):
            self.assertEqual(len(disks._inspect(rows, paths)), 3)
            for bad in (["C:/authority","D:/one","D:/other"], ["D:/one","C:/boot","E:/two"]):
                self.assertRaises(s.Unavailable, disks._inspect, rows, bad)
            for change in (dict(WriteCache=None),dict(WriteCache=True),dict(Serial="DEV-1"),
                           dict(Operational=["Offline"]), dict(Bus="USB"), dict(UniqueId="SSD-1")):
                changed = deepcopy(rows)
                changed["Physical"][2].update(change)
                self.assertRaises(s.Unavailable, disks._inspect, changed, paths)
            for change in (dict(Offline=True), dict(ReadOnly=True)):
                changed = deepcopy(rows)
                changed["Disks"][1].update(change)
                self.assertRaises(s.Unavailable, disks._inspect, changed, paths)
        with patch.object(disks, "_volume", return_value="different"):
            self.assertRaises(s.Unavailable, disks._inspect, rows, paths)

    def test_same_filesystem_cannot_enroll(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp).resolve()/name for name in ("authority","first","second")]
            for p in paths:
                p.mkdir()
            store = s.PrivateStore(paths[0], "local_owner", KEY)
            self.assertRaises(s.Unavailable, store.initialize, paths[1:], level="protected")
            self.assertTrue(all(not list(p.iterdir()) for p in paths))


class Protected(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.object(disks, "bind", side_effect=bindings))
        stack.enter_context(patch.object(disks, "_volume", side_effect=lambda p:p.name))
        self.store, self.paths = store_at(self.root)

    def test_confirmations_and_attachments_survive_either_loss(self):
        for index in (1, 2):
            store, paths = store_at(self.root / str(index))
            receipt = store.save(**operation())
            self.assertEqual(receipt["status"], "saved_protected")
            self.assertEqual(len(set(receipt["members"])), 2)
            self.assertEqual(disks.verify_pair(*paths[1:3], KEY)["head"], receipt["head"])
            self.assertRaises(s.Unavailable, disks.verify_pair, paths[1], paths[1], KEY)
            self.assertRaises(s.Unavailable, disks.verify_pair, *paths[1:3], bytes(reversed(KEY)))
            paths[index].rename(paths[0].parent / "lost")
            for _ in range(2):
                reopened = s.PrivateStore(paths[0], "local_owner", KEY)
                data, verified = reopened.read("msg1", "me", now=NOW)
                self.assertEqual(verified, receipt)
                self.assertEqual(data["files"]["attachment"],"ZG9jdW1lbnQtNTU3NDM=")
                self.assertEqual(reopened.save(**operation())["status"], "pending")
                self.assertEqual(reopened.save(**operation(operation="edit",prior=1))["status"], "pending")
            self.assertFalse(paths[index].exists())

    def test_interruption_states_and_retries(self):
        phases = [(event,i) for i in (0,1) for event in
                  ("before_value","after_value","before_receipt","after_receipt","after_flush")]
        phases += [(step,-1) for step in ("intent","before_witness","after_witness","before_confirmation")]
        for n,(event,index) in enumerate(phases):
            with self.subTest(event=event,index=index):
                store,paths = store_at(self.root / str(n))
                def interrupt(phase, member):
                    if (phase,member)==(event,index):
                        raise OSError("interrupted")
                with patch.object(s,"_boundary",interrupt):
                    pending = store.save(**operation())
                self.assertEqual(pending["status"], "pending")
                self.assertTrue(pending["retain_source"])
                store = s.PrivateStore(paths[0],"local_owner",KEY)
                self.assertTrue(store.status()["pending"])
                self.assertFalse(store.status()["write_available"])
                self.assertRaises(s.PendingSave,store.snapshot,now=NOW)
                if event in ("after_flush","after_witness","before_confirmation"):
                    self.assertRaises(s.PendingSave,store.read,"msg1","me",now=NOW)
                    self.assertEqual(store.save(**operation(operation="edit",prior=1))["status"],"pending")
                first = store.save(**operation())
                self.assertEqual(first["status"],"saved_protected")
                self.assertEqual(first, store.save(**operation()))
                self.assertEqual(store.status()["sequence"],1)
                self.assertFalse(store.status()["pending"])

    def test_after_commit_corruption_or_missing_copy_cannot_confirm(self):
        for index in (1,2):
            store,paths=store_at(self.root / ("fault"+str(index)))
            def damage(step,_):
                if step=="before_confirmation":
                    with s._open(paths[index],write=True) as db:
                        db.execute("UPDATE sealed SET ciphertext=zeroblob(64) WHERE slot='value/op1'")
            with patch.object(s, "_boundary", damage):
                self.assertEqual(store.save(**operation())["status"],"pending")
            self.assertEqual(store.save(**operation())["status"],"pending")
            self.assertRaises(s.PendingSave,store.read,"msg1","me",now=NOW)

    def test_unproven_mount_timeout_and_flush(self):
        store=self.store
        with patch.object(disks,"bind",return_value=[pin(self.paths[0])]*3):
            self.assertEqual(store.save(**operation())["status"],"pending")
        self.assertEqual(store.save(**operation(deadline=time.monotonic()-1))["status"],"pending")
        self.assertEqual(store.save(**(operation()|{"required_level":"local"}))["status"],"pending")
        self.assertFalse(store.status()["pending"])
        with patch.object(disks.os,"fsync",side_effect=OSError("flush failed")):
            self.assertEqual(store.save(**operation())["status"],"pending")
        self.assertEqual(store.status()["sequence"],0)
        self.assertEqual(store.save(**operation())["sequence"],1)

    def test_reconcile_cannot_restore_revoked_access(self):
        def lose_reply(name,i):
            if name=="after_flush" and i==0:
                raise OSError
        with patch.object(s,"_boundary",lose_reply):
            self.assertEqual(self.store.save(**operation())["status"],"pending")
        self.store.fence(generation=1,revoke="me")
        self.assertFalse(self.store.reconcile()["pending"])
        self.assertRaises(s.Refused,self.store.read,"msg1","me",now=NOW)
        self.assertRaises(s.Refused,self.store.save,**operation())

    def test_backup_placement_checked_before_capture(self):
        from app.services.private_checkpoints import CheckpointJob
        history,kit=self.root/"history",self.root/"kits"
        history.mkdir()
        kit.mkdir()
        job=CheckpointJob(history,kit,"local_owner",KEY,rehearsal=True)
        with patch.object(disks,"inspect",side_effect=s.Unavailable("overlap")) as scan:
            self.assertRaises(s.Unavailable,job.checkpoint,self.store,source=self.root/"boot",initialize=True)
            scan.assert_called_once_with([*self.paths[:3],history,kit])
        self.assertFalse(list(history.iterdir()) or list(kit.iterdir()))

    def test_delete_and_survivor_rebuild(self):
        store,paths=self.store,self.paths
        self.assertEqual(store.save(**operation())["sequence"],1)
        self.assertEqual(store.save(**operation(operation="remove",prior=1,delete=True,files={},data={}))["sequence"],2)
        worker=MemberRecovery(store)
        old_id=s._safe
        # Only the simulated volume numbers differ. Keep actual directory
        # inodes, SQLite commits, file locks, flushes and content checks.
        def identities(path, *, directory):
            identity=old_id(path,directory=directory)
            return [100+paths.index(path),identity[1]] if directory and path in paths else identity
        paths[2].rename(self.root/"lost")
        self.assertEqual(worker.step()["phase"],"degraded")
        with patch.object(s,"_safe",side_effect=lambda path,*,directory:
                          identities(path,directory=directory) if path==paths[3] else old_id(path,directory=directory)):
            worker.approve(paths[3],generation=2,index=1,owner_confirmed=True)
            for _ in range(7):
                result=worker.step(limit=1)
                if result["phase"]=="verified":
                    break
            self.assertEqual(result["phase"],"verified")
            self.assertRaises(s.Refused,store.read,"msg1","me",now=NOW)
            new=store.save(**operation(operation="new",record="other",generation=result["generation"]))
            self.assertEqual(new["status"],"saved_protected")
            self.assertEqual(disks.verify_pair(paths[1],paths[3],KEY)["sequence"],3)


class Delivery(Fixtures):
    def test_owner_and_private_channel(self):
        from app.config import settings
        from app.private_storage_api import _local, _dispatch
        from private_owner_r7 import save
        root=settings.data_dir/"separate"
        root.mkdir()
        object.__setattr__(settings, "data_dir", root)
        paths=[root/"one",root/"two"]
        for p in paths:
            p.mkdir()
        with patch.object(disks,"bind",side_effect=bindings), patch.object(disks,"_volume",side_effect=lambda p:p.name):
            _local(True, protected_paths=paths, retained_key=KEY)
            self.assertTrue(_dispatch(save())["retain_source"])
            protected=save()|{"level":"protected"}
            pose=_dispatch(protected)
            self.assertEqual(pose["status"],"saved_protected")
            self.assertEqual(pose,_dispatch(protected))
            self.issue(level="protected")
            with self.connect(relay=True) as (client,_):
                result=client.exchange("chat.save",CHAT)
                self.assertEqual(result["status"],"saved_protected")
                self.assertEqual(client.exchange("chat.save",CHAT),result)
                self.assertEqual(client.exchange("chat.read",{"operation":CHAT["operation"]})["text"],CHAT["text"])
            self.issue(level="local")
            with self.connect() as (client,_):
                self.assertNotIn("chat.save",client._grant["actions"])
            self.assertEqual(_local().status()["sequence"],2)


def volumes():
    with ExitStack() as stack:
        roots=[Path(stack.enter_context(tempfile.TemporaryDirectory(dir=location))).resolve()
               for location in (Path.cwd(),"/dev/shm","/tmp")]
        assert len(set(p.stat().st_dev for p in roots)) == 3
        with patch.object(disks, "inspect",side_effect=lambda paths:list(map(pin,paths))), \
                patch.object(disks, "_volume",side_effect=lambda p:p.name):
            store=s.PrivateStore(roots[0],"local_owner",KEY)
            store.initialize(roots[1:],level="protected")
            for i in range(24):
                result=store.save(**operation(operation="op"+str(i),record="record"+str(i)))
                assert result["status"]=="saved_protected"
            assert disks.verify_pair(*roots[1:],KEY)["sequence"]==24
            for i in (1,2):
                moved=roots[i]/"absent"
                db=s._database(roots[i])
                db.rename(moved)
                try:
                    for _ in range(2):
                        live=s.PrivateStore(roots[0],"local_owner",KEY)
                        for n in range(24):
                            _,r=live.read("record"+str(n),"me",now=NOW)
                            assert r["operation"]=="op"+str(n) and r["sequence"]==n+1
                finally:
                    moved.rename(db)
            print("PASS 24 confirmed records, three filesystems, either member withheld, 96 restart reads. Simulated disk identity.")


if __name__=="__main__":
    if sys.argv[1:]==["--separate-volumes"]:
        volumes()
    else:
        unittest.main(verbosity=2)
