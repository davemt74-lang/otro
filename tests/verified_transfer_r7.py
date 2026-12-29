"""Only temporary files and in-memory simulated packet sources."""
from __future__ import annotations

from dataclasses import replace
import base64
import hashlib
import json
from pathlib import Path
import os
import sys
import tempfile
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.services import verified_transfer_r7 as transfer, workspace_sync as sync
from app.services.private_media_policy import private_media_path
from app.services.private_store import Refused, Unavailable

BLOCK = transfer.BLOCK


class Transfer(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.original = b"synthetic clip" + os.urandom(BLOCK*2)
        self.source = self.original
        self.offer = transfer.Copy("alice","phone","clip","rev1","scope",hashlib.sha256(self.source).hexdigest(),len(self.source))
        self.key = os.urandom(32)
        self.allowed = True
        self.offsets = []
        self.stop_at = None

    def fetch(self,offset):
        self.offsets.append(offset)
        if offset == self.stop_at:
            raise ConnectionError()
        return self.source[offset:offset+BLOCK]

    def save(self,offer=None):
        return transfer.save_copy(self.root,offer or self.offer,self.fetch,lambda:self.allowed,RLock(),stage_key=self.key)

    def interrupted(self):
        self.stop_at = BLOCK
        with self.assertRaises(ConnectionError):
            self.save()
        self.stop_at = None
        self.offsets.clear()
        self.assertFalse((self.root/self.offer.digest).exists())
        pending = next(self.root.glob('*.part'))
        self.assertNotIn(self.original[:100],pending.read_bytes())
        return pending

    def test_use_once_never_persists(self):
        result=transfer.use_once(self.offer,self.fetch,lambda:True)
        self.assertEqual(result['status'],'use_once')
        self.assertEqual(result['content'],self.original)
        self.assertFalse(result['available_offline'])
        self.assertFalse(list(self.root.iterdir()))

    def test_lost_response_and_network_change(self):
        self.interrupted()
        self.assertEqual(self.save()['status'],'saved')
        self.assertEqual(self.offsets,[BLOCK,2*BLOCK])
        self.assertFalse(self.save()['available_offline'])
        self.assertEqual(self.offsets,[BLOCK,2*BLOCK])
        self.assertEqual((self.root/self.offer.digest).read_bytes(),self.original)

    def test_unauthorized_and_incompatible_resumes(self):
        for field in ("owner","recipient","authority","revision","source","stage_key"):
            with self.subTest(field=field):
                self.interrupted()
                self.allowed=False
                with self.assertRaises(Refused):
                    self.save()
                self.allowed=True
                if field=="stage_key":
                    self.key=os.urandom(32)
                    self.save()
                else:
                    self.save(replace(self.offer,**{field:"changed"}))
                self.assertEqual(self.offsets[0],0)
                for path in self.root.iterdir():
                    path.unlink()

    def test_disk_full_and_corrupt_part(self):
        pending=self.interrupted()
        old=pending.read_bytes()
        with patch.object(transfer.shutil,"disk_usage",return_value=SimpleNamespace(free=1)):
            with self.assertRaises(Unavailable):
                self.save()
        self.assertEqual(old,pending.read_bytes())
        pending.write_bytes(old[:-2]+b"xx")
        self.save()
        self.assertEqual(self.offsets[0],0)
        self.assertEqual(self.original,(self.root/self.offer.digest).read_bytes())

    def test_usb_removal_or_late_revoke(self):
        old=self.fetch
        detached=self.root/"removed"
        def remove(offset):
            block=old(offset)
            next(self.root.glob('*.part')).rename(detached)
            return block
        if os.name!='nt':
            self.fetch=remove
            with self.assertRaises(OSError):
                self.save()
            self.assertFalse((self.root/self.offer.digest).exists())
        def revoke(offset):
            self.allowed=False
            return old(offset)
        self.fetch=revoke
        with self.assertRaises(Refused):
            self.save()
        self.assertFalse((self.root/self.offer.digest).exists())

    def test_changed_source_and_retained_edits(self):
        self.save()
        self.source=b"x"+self.source[1:]
        next_revision=replace(self.offer,revision="edit2",digest=hashlib.sha256(self.source).hexdigest())
        self.interrupted_for_revision(next_revision)
        intended=self.source
        self.source=b"y"*len(intended)
        with self.assertRaises(Unavailable):
            self.save(next_revision)
        self.assertEqual((self.root/self.offer.digest).read_bytes(),self.original)
        self.source=intended
        self.save(next_revision)
        self.assertEqual((self.root/next_revision.digest).read_bytes(),intended)
        self.assertEqual((self.root/self.offer.digest).read_bytes(),self.original)

    def interrupted_for_revision(self,offer):
        self.stop_at=BLOCK
        with self.assertRaises(ConnectionError):
            self.save(offer)
        self.stop_at=None

    def test_workspace_real_resume(self):
        session={"session_token":"fixture-only"}
        sha=self.offer.digest
        asset={"asset_id":"b"*64,"record_key":"knowledge_items:42","name":"clip.wav","field":"file_path",
               "sha256":sha,"size_bytes":len(self.original)}
        document={"contract":sync.CONTRACT,"dataset":"knowledge","source":"cloud","files":[asset],
                  "records":[{"table":"knowledge_items","source_id":"42","data":{"title":"clip"}}]}
        def run():
            raw=json.dumps(document).encode()
            sync._download_assets(None,session,"knowledge",raw,hashlib.sha256(raw).hexdigest())
        def packet(client,session,body):
            return dict(body,sha256=sha,chunk=base64.b64encode(self.fetch(body["offset"])).decode(),
                        total_bytes=len(self.original))
        scope=dict(peer_id="alice",session_hash=hashlib.sha256(b"fixture-only").hexdigest())
        with patch.object(sync,"asset_dir",return_value=self.root), patch.object(sync,"_request",side_effect=packet), \
                patch.object(sync,"settings",return_value=scope), patch.object(sync,"_binding_active",return_value=True), \
                patch.object(sync,"_authority_hash",return_value="scope"), \
                patch.object(sync,"load_or_create_remote_identity",return_value={"device_id":"home"}):
            self.stop_at=BLOCK
            with self.assertRaises(ConnectionError):
                run()
            self.stop_at=None
            self.offsets.clear()
            run()
            self.assertEqual(self.offsets,[BLOCK,2*BLOCK])
            self.assertEqual((self.root/sha).read_bytes(),self.original)
            for reserved in ("a.vp3","backup.VP3B","a.vp3b.mp3","a.vp3b?x=2","private-r7/kit/reader"):
                self.assertTrue(private_media_path(reserved))
                asset["name"]=reserved
                with self.assertRaises(sync.WorkspaceSyncError):
                    run()


if __name__=="__main__":
    unittest.main(verbosity=2)
