"""Scheduled ledger checkpoints, two-kit publication boundaries and clean-machine proof."""
from pathlib import Path
import secrets
import shutil
import sys
import tempfile
from threading import Event
from unittest import main, TestCase
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.services.private_checkpoints import CheckpointJob, HistoryError, PrivateHistory
from app.services.private_store import PrivateStore


class Checkpoints(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name).resolve()
        self.source=root/"live"
        self.history=root/"history"
        self.kits=root/"kits"
        for d in (self.source/"authority",self.source/"records",self.kits,self.history):
            d.mkdir(parents=True)
        self.store=PrivateStore(self.source/"authority","local_owner",secrets.token_bytes(32))
        self.store.initialize([self.source/"records"])
        self.key=secrets.token_bytes(32)
        self.job=self.open()
        self.clock=1_833_000_000
        self.write(0)

    def open(self):
        return CheckpointJob(self.history,self.kits,"local_owner",self.key,rehearsal=True)

    def write(self,prior):
        self.store.save(actor="local_owner",permission=1,generation=1,profile="a",kind="turn",record="one",
                        operation=f"op{prior}",prior=prior,data={"text":f"synthetic secret {prior}","turn":"one"},
                        files={"file":b"internal"})

    def copy(self,init=False):
        return self.job.checkpoint(self.store,source=self.source,clock=lambda:self.clock,initialize=init)

    def test_rotation_and_source_loss(self):
        self.assertRaises(HistoryError, CheckpointJob,self.history,self.kits,"local_owner",self.key)
        self.assertRaises(FileNotFoundError,self.copy)
        self.copy(True)
        self.assertRaises(HistoryError,self.copy,True)
        self.assertIsNone(self.job.status(now=None)["age_seconds"])
        self.clock+=420
        self.assertEqual(self.job.status(now=self.clock)["age_seconds"],420)
        self.write(1)
        self.assertEqual(self.copy()["sequence"],2)
        self.assertEqual(self.job.status(now=self.clock)["missed_windows"],1)
        expected=self.store.snapshot(now=self.clock)[0]
        shutil.rmtree(self.source)
        self.assertEqual(self.open().review(now=self.clock),expected)
        self.assertRaises(HistoryError,self.open().review,now=None)
        wrong=CheckpointJob(self.history,self.kits,"local_owner",secrets.token_bytes(32),rehearsal=True)
        self.assertRaises(HistoryError,wrong.review,now=self.clock)
        for folder in (self.kits,self.history):
            for path in folder.iterdir():
                self.assertNotIn(b"synthetic secret",path.read_bytes())
                self.assertNotIn(self.key,path.read_bytes())

    def test_interrupted_before_catalog(self):
        self.copy(True)
        initial=self.store.snapshot(now=self.clock)[0]
        self.write(1)
        with patch.object(PrivateHistory,"_publish",side_effect=OSError):
            self.assertRaises(OSError,self.copy)
        self.assertEqual(self.open().review(now=self.clock),initial)
        self.assertEqual(self.copy()["sequence"],2)

    def test_interrupted_after_catalog(self):
        self.copy(True)
        self.write(1)
        with patch.object(self.job,"_promote",side_effect=OSError):
            self.assertRaises(OSError,self.copy)
        self.job=self.open()
        self.assertEqual(self.job.review(now=self.clock),self.store.snapshot(now=self.clock)[0])
        self.assertEqual(self.copy()["sequence"],3)
        self.assertFalse(self.job.incoming.exists())

    def test_quiet_schedule_missing_volume_and_clock_rollback(self):
        self.copy(True)
        results=[]
        stop=Event()
        def wait(seconds):
            self.assertGreater(seconds,200)
            self.assertLessEqual(seconds,240)
            self.clock+=240
            if len(results)==2:
                stop.set()
        stop.wait=wait
        self.job.watch(self.store,source=self.source,stop=stop,report=results.append,clock=lambda:self.clock)
        self.assertEqual([r["sequence"] for r in results],[2,3])
        self.clock-=500
        self.assertRaises(HistoryError,self.copy)
        self.clock+=550
        self.history.rename(self.history.with_name("missing"))
        self.assertRaises(FileNotFoundError,self.copy)
        self.assertFalse(self.history.exists())
        self.assertEqual(self.store.read("one","a",now=self.clock)[1]["revision"],1)


if __name__=="__main__":
    main(verbosity=2)
