"""Synthetic framing and opaque random bytes. No playable content or production reader."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import os
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.services import music_recovery_r7 as kit, private_store as storage


def manifest(issued,files,revision=1):
    return kit.Manifest(issued,revision,tuple(sorted(
        (role,len(data),storage._digest(data)) for role,data in files.items())))


class Archive(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()/"private-r7"/"music"
        self.root.mkdir(parents=True)
        self.issued=kit.Issued("artist","order1","line1",1,"unit1","recipient")
        length=kit._BLOCK+221
        p=(b"VP3M\r\n\x1a\n\x01\0\0\0"+(17).to_bytes(4,"big")+length.to_bytes(8,"big")
           +os.urandom(16)+bytes(8)+os.urandom(length-48)+b"VP3L\x01\0\0\0"+os.urandom(65528))
        self.files={"personal.vp3":p,"owner.vp3b":b"VP3B\x01\0\0\0"+os.urandom(144),
                    "reader":b"synthetic reader","decoder":b"test adapter","trust":b"trusted history",
                    "incident":b"incident evidence"}
        self.receipt=manifest(self.issued,self.files)
        self.key=os.urandom(32)
        self.approved=True
        self.local=True
        self.archive=self.open()

    def open(self):
        return kit.MusicKit(self.root,self.issued.listener,self.key,
            authorize=lambda _:self.approved,owner=lambda who,device:self.local and who=="recipient")

    def retain(self):
        return self.archive.retain(self.receipt,self.files,initialize=True)

    def test_delivery_retry_after_lost_report(self):
        with patch.object(self.archive,"review",side_effect=ConnectionError):
            with self.assertRaises(ConnectionError):
                self.retain()
        reopened=self.open()
        self.assertTrue(reopened.retain(self.receipt,self.files)["bytes_complete"])
        self.assertTrue(reopened.retain(self.receipt,self.files)["bytes_complete"])
        with storage._open(self.root) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sealed WHERE slot LIKE 'unit:%'").fetchone()[0],1)
        for change in (dict(unit="unit2"),dict(line="line2"),dict(order="order2"),
                       dict(seller="other"),dict(ordinal=2),dict(listener="payer")):
            with self.assertRaises(storage.Refused):
                reopened.retain(manifest(replace(self.issued,**change),self.files),self.files)
        self.assertNotIn(b"incident evidence",storage._database(self.root).read_bytes())

    def test_corrected_gift_offline_and_independent_evidence(self):
        self.retain()
        changed=self.files|{"corrections":b"corrected optional statement"}
        updated=manifest(self.issued,changed,2)
        self.archive.retain(updated,changed)
        registration_slots=tuple(range(5))
        def reader(m,files,device):
            self.assertEqual(registration_slots,tuple(range(5)))
            self.assertEqual(files,changed)
            return kit.ReaderEvidence(m.fingerprint(),"recipient",device,True,True,True,True,True)
        with patch.object(socket,"create_connection",side_effect=AssertionError),patch("time.time",return_value=-3600):
            current=self.open()
            report=current.review(updated)
            self.assertEqual(report,dict(bytes_complete=True,file_verified=False,local_playback=False,
                available_offline=False,backup_verified=False,remote_grants=False))
            with self.assertRaises(storage.Refused):
                current.retain(self.receipt,self.files)
            with self.assertRaises(storage.Refused):
                current.retain(manifest(self.issued,self.files,3),self.files)
            self.local=False
            with self.assertRaises(storage.Refused):
                current.review(updated,installation="new",reader=reader)
            self.local=True
            report=current.review(updated,installation="new",reader=reader,original_volume=current.identity[0])
            self.assertTrue(report["available_offline"])
            self.assertFalse(report["backup_verified"] or report["remote_grants"])
            self.assertFalse(current.review(updated,installation="new",
                reader=lambda *a:replace(reader(*a),disconnected_restart=False))["available_offline"])
            with self.assertRaises(storage.Refused):
                current.review(updated,installation="new",reader=lambda *a:replace(reader(*a),listener="payer"))
            if os.environ.get("R7_TEST_KIT_VOLUME"):
                original=Path(os.environ["R7_TEST_KIT_VOLUME"]).resolve()
                self.assertNotEqual(original.stat().st_dev,current.identity[0])
                self.assertTrue(current.review(updated,installation="new",reader=reader,
                    original_volume=original.stat().st_dev)["backup_verified"])

    def test_incomplete_backup_cannot_evict_last_good(self):
        self.retain()
        for part in self.files:
            with self.assertRaises(storage.Unavailable):
                self.archive.retain(self.receipt,{k:v for k,v in self.files.items() if k!=part})
        for altered in ({"secret":os.urandom(32)},{"personal.vp3":self.files["personal.vp3"][:-65536]},
                        {"owner.vp3b":b"x"*515},{"personal.vp3":self.files["personal.vp3"][:-1]+b"xy"}):
            files=self.files|altered
            with self.assertRaises(storage.Refused):
                self.archive.retain(manifest(self.issued,files,2),files)
        self.assertTrue(self.open().review(self.receipt)["bytes_complete"])

    def test_abort_while_writing_new_receipt(self):
        self.retain()
        changed=self.files|{"corrections":b"amendment"}
        updated=manifest(self.issued,changed,2)
        write=self.archive.store._put
        def interrupt(db,slot,*args,**kwargs):
            result=write(db,slot,*args,**kwargs)
            if slot.startswith("unit:"):
                raise OSError("disk_full")
            return result
        with patch.object(self.archive.store,"_put",side_effect=interrupt):
            self.assertRaises(OSError,self.archive.retain,updated,changed)
        self.assertTrue(self.open().review(self.receipt)["bytes_complete"])
        self.assertRaises(storage.Refused,self.open().review,updated)

    def test_missing_key_or_component(self):
        self.retain()
        self.approved=False
        self.assertRaises(storage.Refused,self.archive.review,self.receipt)
        self.approved=True
        self.key=os.urandom(32)
        self.assertRaises(storage.Unavailable,self.open().review,self.receipt)
        with storage._open(self.root,write=True) as db:
            db.execute("DELETE FROM sealed WHERE slot=?",("music:"+storage._digest(self.files["decoder"])+":0",))
        self.assertRaises(storage.Unavailable,self.archive.review,self.receipt)

    def test_revocation_before_unlock_result(self):
        self.retain()
        def reader(m,files,device):
            self.local=False
            return kit.ReaderEvidence(m.fingerprint(),"recipient",device,True,True,True,True,True)
        with self.assertRaises(storage.Refused):
            self.archive.review(self.receipt,reader=reader,installation="new")


if __name__=="__main__":
    unittest.main(verbosity=2)
