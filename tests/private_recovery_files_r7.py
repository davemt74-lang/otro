"""Synthetic claim privacy through transfer, indexing, backup and restore."""
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import sqlite3
import tempfile
from threading import RLock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def reject(error, action):
    try:
        action()
    except error:
        return
    raise AssertionError("Private material accepted")


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


with tempfile.TemporaryDirectory() as directory:
    # Windows TEMP can use a shortened user directory. Use the real owner
    # root as the other file-identity tests do. Aliases must remain ineligible.
    directory = str(Path(directory).resolve(strict=True))
    os.environ["HOMESERVER_DATA_DIR"] = directory
    from app.database import initialize_database, db
    from app.services import backups, knowledge, private_history_snapshot, workspace_sync
    from app.services import private_media_policy as privacy
    from app.services import verified_transfer_r7 as transfer
    from app.services.private_store import Refused

    initialize_database()
    # An older inventory can lack each optional name/type column. Keep the
    # integrity reference and screen any individual field as soon as it exists.
    legacy = sqlite3.connect(":memory:")
    try:
        tables = {"knowledge_items", "knowledge_documents"}
        legacy.executescript("""
            CREATE TABLE knowledge_items(id,content_hash,metadata_json);
            CREATE TABLE knowledge_documents(knowledge_item_id,stored_name,size_bytes);
            INSERT INTO knowledge_documents VALUES(1,'notes.txt',4);
        """)
        legacy.execute("INSERT INTO knowledge_items VALUES(1,?,'{}')", (digest(b"note"),))
        expected = {"notes.txt": (4,digest(b"note"))}
        assert backups._knowledge_references(legacy, tables) == expected
        for field, value in (("media_type", "application/vnd.vp3.retry"), ("original_name", "resume.vp3r")):
            legacy.execute(f"ALTER TABLE knowledge_documents ADD COLUMN {field} TEXT")
            legacy.execute(f"UPDATE knowledge_documents SET {field}=?", (value,))
            reject(backups.BackupError, lambda: backups._knowledge_references(legacy, tables))
            legacy.execute(f"UPDATE knowledge_documents SET {field}=NULL")
            assert backups._knowledge_references(legacy, tables) == expected
    finally:
        legacy.close()

    root = backups.settings.knowledge_files_dir
    root.mkdir(parents=True, exist_ok=True)
    unit = "a" * 32
    checksum = b"b" * 64
    reserved = (f"owner-{unit}-v1.txt", f"owner-{unit}-v33 (2).txt", f"owner-{unit}-v1 2.TXT.wav",
                "resume.vp3r", "resume%252Evp3r.txt", "resume (1).VP3R", "signed.vp3c", "security/music-history-r7/index",
                "recovery-secret 2.txt", "unit.vp3p", r"documents\music-history-r7\notes.txt")
    for name in reserved:
        assert privacy.private_media_path(name) and privacy.private_record({"original_name":name})
        reject(knowledge.KnowledgeImportError, lambda: knowledge.ingest_document(name, "text/plain", checksum))
    assert not privacy.private_record({"type":"vp3","receipt":checksum.decode()})
    assert not privacy.private_media_path("public.vp3bass.txt")
    for mime in ("application/vnd.vp3.receipt; charset=utf-8", "application/vnd.vp3.retry"):
        assert privacy.private_record({"metadata_json": json.dumps({"mimeType": mime})})
        reject(knowledge.KnowledgeImportError, lambda: knowledge.ingest_document("notes.txt", mime, checksum))
    assert privacy.private_record({"file_type":"vp3r"})
    assert privacy.private_record({"ownerRetry":checksum.decode()})
    assert privacy.private_record({"content_text":"VP3R/1:receipt:"+checksum.decode()})
    assert knowledge.extract_text("checksum.txt",checksum) == checksum.decode()

    # The same manifest must pass for an ordinary checksum and be refused
    # as a whole as soon as it describes a protected document.
    def mirror(name="notes.txt", **changes):
        path = "uploads/" + name
        data = dict(title="Notes", file_path=path, file_type="text")
        data.update(changes)
        payload = {
            "contract": workspace_sync.CONTRACT, "source":"cloud", "dataset":"knowledge", "projection_version":2,
            "records":[{"table":"knowledge_items","source_id":"1","data":data}],
            "files":[{"asset_id":digest(b"knowledge_items:1:file_path"), "name":name, "path":path,
                      "field":"file_path", "record_key":"knowledge_items:1", "sha256":digest(checksum), "size_bytes":64}],
        }
        raw = json.dumps(payload).encode()
        return workspace_sync._validate_snapshot(raw,"knowledge",digest(raw))

    assert len(mirror()["files"]) == 1
    for name in reserved:
        reject(workspace_sync.WorkspaceSyncError, lambda: mirror(name))
    reject(workspace_sync.WorkspaceSyncError, lambda: mirror(content_text="VP3R/1:receipt:"+checksum.decode()))
    reject(workspace_sync.WorkspaceSyncError, lambda: mirror(mime_type="application/vnd.vp3.retry"))

    # Real generated approval records can also be supplied as QA directories.
    materials = [b"VP3R/1:receipt:" + checksum, b"VP3R/1:retry:" + bytes(range(60)),
                 b"\xef\xbb\xbf VP3R/1:receipt:" + checksum, b"\x84\x65trust" + bytes(90),
                 b"\x84\x71recovery-incident" + bytes(90), b"\x84\x6erecovery-proof" + bytes(90)]
    for folder in sys.argv[1:]:
        materials.extend((Path(folder)/name).read_bytes() for name in ("proof","incident","snapshot.vp3t"))
    controls = (checksum,b"x"*60,b"x"*93)
    ordinary = root / "notes.txt"
    for blob in controls:
        ordinary.write_bytes(blob)
        assert ordinary.resolve(strict=True) == ordinary
        assert privacy.public_file(ordinary)
        assert privacy.public_index_item(root, ordinary.name)
        assert not privacy.public_index_item(root, str(ordinary))
        assert not privacy.public_index_item(root, "../files/notes.txt")
        if os.name == "nt":
            assert not privacy.public_index_item(root, ordinary.drive + ordinary.name)
            assert not privacy.public_index_item(root, str(ordinary)[2:])
    original = Path(backups.create_backup("privacy-control")["path"])
    valid = original.read_bytes()
    backups.stage_restore(io.BytesIO(valid))
    state = backups.settings.pending_restore_dir/backups.RESTORE_STATE_NAME
    previous = state.read_bytes()
    offer_dir = Path(directory)/"offers"
    offer_dir.mkdir()
    for data in materials:
        ordinary.write_bytes(data)
        assert not privacy.public_file(ordinary) and not privacy.public_index_item(root, ordinary.name)
        reject(knowledge.KnowledgeImportError, lambda: knowledge.ingest_document(ordinary.name, "text/plain", data))
        history = private_history_snapshot._Projection("owner", 0)
        reject(private_history_snapshot.HistoryError, lambda: history.member(ordinary,digest(data)))
        offer = transfer.Copy("owner", "pc", "notes.txt", "v2", "test", digest(data), len(data))
        reject(Refused, lambda: transfer.use_once(offer, lambda i: data, lambda: True))
        reject(Refused, lambda: transfer.save_copy(offer_dir, offer, lambda i: data, lambda: True,
                                                   RLock(), stage_key=bytes(32)))
        assert not (offer_dir/offer.digest).exists()
        # Valid archive checksums alone cannot authorize a private file. Test
        # both boundaries with an earlier, verified pending restore in place.
        reject(backups.BackupError, lambda: backups.create_backup("rejected"))
        member = "knowledge/files/notes.txt"
        updated = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(valid)) as source, zipfile.ZipFile(updated,"w") as out:
            manifest = json.loads(source.read("manifest.json"))
            entry = next(item for item in manifest["files"] if item["path"]==member)
            entry.update(size=len(data),sha256=digest(data))
            replacements = {"manifest.json": json.dumps(manifest).encode(), member: data}
            for name in source.namelist():
                out.writestr(name, replacements.get(name,source.read(name)))
        updated.seek(0)
        reject(backups.BackupError, lambda: backups.stage_restore(updated))
        assert state.read_bytes()==previous and original.read_bytes()==valid and ordinary.read_bytes()==data

    ordinary.write_bytes(checksum)
    with db() as connection:
        connection.execute("INSERT INTO knowledge_items(title,kind,content) VALUES('Imported note','note',?)",
                           ("VP3R/1:receipt:" + checksum.decode(),))
    reject(backups.BackupError, lambda: backups.create_backup("typed-text"))
    assert state.read_bytes()==previous and original.read_bytes()==valid
    print("PASS",len(materials),"renamed recovery artifacts, native ingestion, transfer, index and backup isolation")
