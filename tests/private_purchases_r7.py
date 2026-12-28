"""Opaque synthetic inputs only. Never read protected music or an existing installation."""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
import secrets
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sandbox = tempfile.TemporaryDirectory(prefix="h2-purchase-")
root = Path(sandbox.name).resolve()
os.environ["HOMESERVER_DATA_DIR"] = str(root / "home")
from app.services import private_purchases as purchases
from app.services.private_purchases import PurchaseArchive, PurchaseError, PurchaseRef, companions_digest
from app.services.private_media_policy import private_media_path

OPAQUE = b"synthetic-purchase-opaque-byte-marker" + secrets.token_bytes(4096)
COMPANIONS = {"inventory": b"private-title-123", "trust_record": b"signed-evidence-marker",
              "playlist": b"owner-private-list", "authorized_history": b"owner-private-row"}
REF = PurchaseRef("self", 31, sha256(OPAQUE).hexdigest(), sha256(b"reader").hexdigest(),
                  companions_digest(COMPANIONS))


class SyntheticReader:
    def __init__(self):
        self.current = REF
        self.opens = 0

    def current_approval(self, owner, digest, action):
        return self.current if owner == REF.owner and digest == REF.original_sha256 else None

    def accepts(self, ref, original, companions):
        return ref == REF and original == OPAQUE and companions == COMPANIONS

    def open_offline(self, ref, original):
        assert ref == REF and original == OPAQUE
        self.opens += 1
        return True


class Quarantine(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.source = self.base / "private-title-123.Vp3"
        self.source.write_bytes(OPAQUE)
        self.reader = SyntheticReader()
        self.key = secrets.token_bytes(32)
        self.unlock = secrets.token_bytes(32)
        self.archive = self.fresh("first", self.key)

    def fresh(self, name, key):
        target = self.base / name
        (target / "private-r7").mkdir(parents=True)
        with patch.object(purchases, "settings", replace(purchases.settings, data_dir=target)):
            return PurchaseArchive(REF.owner, key, reader=self.reader)

    def preserve(self):
        self.archive.preserve(REF, self.source, companions=COMPANIONS)

    def test_separate_kit_and_new_key(self):
        self.preserve()
        self.archive.open_offline(REF)
        kit = self.archive.export_kit(REF, unlock=self.unlock)
        path, = self.archive.root.iterdir()
        for fragment in [*COMPANIONS.values(), self.key, self.unlock, OPAQUE]:
            self.assertNotIn(fragment, kit)
            self.assertNotIn(fragment, path.read_bytes())
            self.assertNotIn(fragment, path.name.encode())
        self.assertEqual(self.source.read_bytes(), OPAQUE)
        restored = self.fresh("clean", secrets.token_bytes(32))
        restored.restore_kit(REF, kit, unlock=self.unlock)
        self.assertEqual(self.reader.opens, 1)
        self.assertIsNone(restored.open_offline(REF))
        self.assertEqual(self.reader.opens, 2)
        self.assertEqual(len(list(restored.root.iterdir())), 1)

    def test_no_reader_unapproved_input_low_capacity_and_replacement(self):
        unavailable = PurchaseArchive(REF.owner, self.key)
        self.assertRaises(PurchaseError, unavailable.preserve, REF, self.source, companions=COMPANIONS)
        wrong = PurchaseArchive("other", self.key, reader=self.reader)
        self.assertRaises(PurchaseError, wrong.preserve, REF, self.source, companions=COMPANIONS)
        self.assertRaises(PurchaseError, self.archive.preserve, REF, self.source,
                          companions=COMPANIONS | {"unlock": self.unlock})
        self.assertRaises(PurchaseError, self.archive.preserve, REF, self.source, companions={"inventory": b"x"})
        with patch.object(purchases.shutil, "disk_usage") as disk:
            disk.return_value.free = 512
            self.assertRaises(PurchaseError, self.preserve)
        copy = self.base / "bad.vp3"
        copy.write_bytes(OPAQUE[:-1])
        self.assertRaises(PurchaseError, self.archive.preserve, REF, copy, companions=COMPANIONS)
        self.preserve()
        path, = self.archive.root.iterdir()
        path.write_bytes(path.read_bytes()[:-1])
        damaged = path.read_bytes()
        self.assertRaises(PurchaseError, self.archive.open_offline, REF)
        self.assertRaises(PurchaseError, self.preserve)
        self.assertEqual(path.read_bytes(), damaged)
        self.assertEqual(self.source.read_bytes(), OPAQUE)
        self.assertEqual(self.reader.opens, 0)

    def test_interrupted_publication_retains_source_and_retry(self):
        with patch.object(purchases.os, "link", side_effect=OSError("no space")):
            self.assertRaises(PurchaseError, self.preserve)
        self.assertEqual(self.source.read_bytes(), OPAQUE)
        self.assertFalse(list(self.archive.root.glob("*.sealed")))
        self.assertRaises(PurchaseError, self.archive.open_offline, REF)
        self.preserve()
        self.archive.open_offline(REF)
        self.assertEqual(self.reader.opens, 1)
        self.assertTrue(all(OPAQUE not in f.read_bytes() for f in self.archive.root.iterdir()))

    def test_revocation_and_kit_substitution(self):
        self.preserve()
        self.assertRaises(PurchaseError, self.archive.export_kit, REF, unlock=self.key)
        kit = self.archive.export_kit(REF, unlock=self.unlock)
        restored = self.fresh("fresh", secrets.token_bytes(32))
        self.assertRaises(PurchaseError, restored.restore_kit, REF, kit, unlock=secrets.token_bytes(32))
        self.assertRaises(PurchaseError, restored.restore_kit, REF, kit[:-1], unlock=self.unlock)
        for approval in [None, replace(REF, generation=32), replace(REF, reader_sha256="b"*64)]:
            self.reader.current = approval
            self.assertRaises(PurchaseError, self.archive.open_offline, REF)
            self.assertRaises(PurchaseError, self.archive.export_kit, REF, unlock=self.unlock)
            self.assertRaises(PurchaseError, restored.restore_kit, REF, kit, unlock=self.unlock)
            if approval:
                self.assertRaises(PurchaseError, restored.restore_kit, approval, kit, unlock=self.unlock)
        self.assertFalse(restored.root.exists())
        self.reader.current = REF
        with patch.object(self.reader, "current_approval", side_effect=[REF, None]):
            self.assertRaises(PurchaseError, self.archive.open_offline, REF)
        with patch.object(self.reader, "open_offline", side_effect=RuntimeError("private-title-123")):
            with self.assertRaises(PurchaseError) as err:
                self.archive.open_offline(REF)
            self.assertNotIn("private-title", str(err.exception))
        self.assertEqual(self.reader.opens, 0)

    def test_no_generic_media_or_brain_inputs(self):
        from app.runtime import app
        from app.security import OWNER_CONTROL_TOKEN
        from app.services import homeserver_media_library as library, homeserver_music_server as music
        from app.services import homeserver_media_server as media, homeserver_media_processor as processor
        from app.services import knowledge_sources, knowledge
        from app.services.tasks import scheduler

        self.preserve()
        self.archive.open_offline(REF)
        (self.archive.root / "private-cover.jpg").write_bytes(b"synthetic-private-cover")
        (self.base / "private-title-123.vp3.MP3").write_bytes(b"synthetic")
        (self.base / "alias.mp3").hardlink_to(self.source)
        (self.base / "private-title-123.vp3.md").write_bytes(b"synthetic")
        self.assertEqual(knowledge_sources._discover_files(self.base, True, []), [])
        self.assertRaises(knowledge.KnowledgeImportError, knowledge.ingest_document,
                          "private-title-123.vp3.txt", "text/plain", OPAQUE)
        self.assertTrue(private_media_path("folder\\private-r7\\purchases\\cover.jpg"))
        self.assertTrue(private_media_path("S.VP3:track.wav"))
        self.assertTrue(private_media_path("S.vp3. "))
        self.assertFalse(private_media_path("My VP3 Studio/recording.mp3"))
        with TestClient(app) as client:
            scheduler.stop()
            self.assertEqual(client.post("/__owner/session",headers={"X-HomeServer-Owner":OWNER_CONTROL_TOKEN}).status_code,200)
            for key in ("vp3.media-server", "vp3.media-library", "vp3.music-server"):
                response = client.post(f"/api/v1/control/homeserver-apps/catalog/prebuilt/{key}/install")
                self.assertEqual(response.status_code,200,response.text)
            grant = client.put("/api/v1/control/homeserver-apps/vp3.media-server/permissions",
                               json={"permission":"files.read","allowed":True})
            self.assertEqual(grant.status_code, 200)
            self.assertRaises(media.MediaServerError, media.add_root, str(self.archive.root))
            rid = media.add_root(str(self.base))["root"]["root_id"]
            self.assertEqual(media.scan()["library_count"], 0)
            self.assertIsNone(media.media_id_for_path(self.source))
            # A historical index from outside this guard is also untrusted.
            with closing(media._connect()) as db:
                db.execute("""INSERT INTO media_items(media_id,root_id,relative_path,file_name,title,
                    media_type,mime_type,extension,size_bytes,mtime_ns,scan_generation)
                    VALUES('old',?,?,?,'private-title-123','audio','audio/mpeg','.mp3',1,1,1)""",
                    (rid,self.source.name,self.source.name))
                db.commit()
            self.assertEqual(media.library()["count"], 0)
            self.assertEqual(media.audio_source_records(), [])
            self.assertEqual(music.sync()["tracks"], 0)
            self.assertEqual(music.tracks()["tracks"], [])
            self.assertNotIn("private-title", str(library.brain_context()))
            self.assertNotIn("private-title", str(library.agent_brief()))
            for fn in (media.item, media.resolve_stream, media.stream_ticket):
                self.assertRaises(media.MediaServerError, fn, "old")
            self.assertRaises(media.MediaServerError, media.update_playback, "old", 10)
            for operation in ("transcode", "waveform", "preview", "extract_audio", "transcribe"):
                self.assertRaises(media.MediaServerError, processor.enqueue, "old", operation)
            self.assertEqual(media.status()["recently_played"], [])
            for action in ("transcribe", "transcribe-diarized"):
                response = client.post("/api/v1/control/voice/" + action,
                                       files={"file": (self.source.name, OPAQUE, "audio/wav")})
                self.assertEqual(response.status_code, 415, response.text)
                self.assertNotIn("private-title", response.text)
            self.assertEqual(media.scan()["library_count"], 0)
            with closing(media._connect()) as db:
                self.assertIsNotNone(db.execute("SELECT 1 FROM media_items WHERE media_id='old'").fetchone())
            (self.base / "creator.mp3").write_bytes(b"unrelated-synthetic-creator")
            self.assertEqual(media.scan()["library_count"], 1)
            self.assertEqual(music.sync()["tracks"], 1)
            self.archive.open_offline(REF)
            self.assertEqual(self.reader.opens, 2)
            self.assertEqual(self.source.read_bytes(), OPAQUE)
            self.assertEqual(sorted(x.suffix for x in self.archive.root.iterdir()), [".jpg",".sealed"])


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        sandbox.cleanup()
