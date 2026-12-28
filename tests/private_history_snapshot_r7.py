"""One immutable revision across source SQL, governed clips, app data and private receipts."""
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
import io
import json
import os
import secrets
import shutil
import sys
import tempfile
import time
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def wav():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as sound:
        sound.setnchannels(1)
        sound.setsampwidth(2)
        sound.setframerate(16000)
        sound.writeframes(b"\x11\x00" * 48000)
    return buffer.getvalue()


def stamp(epoch: int):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def run(work):
    source, destination, control, replica = [work / n for n in ("source", "copies", "control", "member")]
    for p in (source, destination, control, replica):
        p.mkdir()
    os.environ.update(HOMESERVER_DATA_DIR=str(source), HOME=str(work), USERPROFILE=str(work))
    from app.database import initialize_database, db
    from app.services import knowledge, pairing
    from app.services.private_store import PrivateStore
    from app.services.private_history import PrivateHistory, HistoryError
    from app.services import private_history_snapshot as adapter
    from app.services.restore_io import writer_lease
    from app.services.backups import BackupError

    now = int(time.time())
    end = now + 86400
    rid = "a" * 32
    audio = wav()
    digest = sha256(audio).hexdigest()
    recording = source / "recordings" / f"{rid}.wav"
    recording.parent.mkdir()
    recording.write_bytes(audio)
    (recording.parent / "unfinished.pending.mp4").write_bytes(b"never-saved")
    app = source / "app-data" / "calendar" / "files" / "report.txt"
    app.parent.mkdir(parents=True)
    app.write_bytes(b"reviewed-document")
    (app.parent / "session.txt").write_bytes(b"never-saved")
    app_name = "calendar/files/report.txt"
    initialize_database()
    paired = pairing.create_pairing_request("vp3", "Disposable", ["memory.read"])
    pairing.approve_pairing_request(paired["request_id"])
    knowledge.ingest_document("test.txt","text/plain",b"approved-document")
    with db() as conn:
        conn.execute("INSERT INTO agent_memory(memory_key,content,metadata_json) VALUES ('sample','approved record',?)",
                     ('{"token":"never-saved"}',))
        conn.execute("INSERT INTO contacts(display_name,email) VALUES('Sample','approved@example.test')")
        conn.execute("""INSERT INTO homeserver_apps(app_id,app_key,name,app_class,source_type,lifecycle_state,
                        installed_version) VALUES ('calendar','calendar','Calendar','user','zip','installed','1.0')""")
        conn.execute("""INSERT INTO governed_recordings(recording_id,media_type,duration_seconds,size_bytes,
                      sha256,created_at,delete_after,transcript) VALUES(?,?,?,?,?,?,?,'never-saved')""",
                     (rid,"audio",3,len(audio),digest,stamp(now-6*86400),stamp(end)))
    ledger = PrivateStore(control,"owner",secrets.token_bytes(32))
    ledger.initialize([replica])
    ledger.save(operation="op1",record="message",kind="turn",actor="owner",generation=1,profile="main",
                permission=1,prior=0,data={"text":"approved-turn"},files={"attachment":b"approved-attachment"})
    approvals = {app_name:sha256(app.read_bytes()).hexdigest()}

    def project():
        return adapter.offline_projection("owner",now=now,ledger=ledger,approved_recordings={rid:digest},
                                          approved_app_files=approvals)

    def blocked(call):
        try:
            call()
        except (HistoryError, BackupError, OSError):
            return
        raise AssertionError("Inconsistent snapshot admitted")

    with writer_lease(serving=True):
        blocked(project)
    files, head, expiry = project()
    payload = b"".join(files.values())
    assert paired["claim_token"].encode() not in payload and b"never-saved" not in payload
    assert all(value in payload for value in (b"approved record",b"approved@example.test",b"approved-document",
                                              b"approved-turn",b"approved-attachment",app.read_bytes(),audio))
    assert json.loads(files["records/local_recording_inventory.json"])["record"]["incomplete_tails"] == 1
    prefix = "local_clip_" + rid
    segment = f"files/{prefix}/segment.bin"
    assert expiry[segment] == end
    history = PrivateHistory(destination,"owner",{1:secrets.token_bytes(32)}, rehearsal=True)
    first = history.capture(files,head,source=source,key_version=1,now=now,covered_at=now,expires_at=expiry)
    active = history.recover(first,latest=first,now=end-1)
    assert files == active
    with wave.open(io.BytesIO(active[segment])) as clip:
        assert len(clip.readframes(48000)) == 96000
    expired = history.recover(first,latest=first,now=end)
    assert segment not in expired and f"records/{prefix}.json" not in expired
    assert files["records/message.json"] == expired["records/message.json"]
    print("PASS day-six audio reopens through the last frame, expired clip and index absent on day seven")

    verify = adapter._Projection.verify
    def mutate(snapshot):
        app.write_bytes(b"replaced")
        verify(snapshot)
    with patch.object(adapter._Projection,"verify",mutate):
        blocked(project)
    app.write_bytes(b"reviewed-document")
    def remove(snapshot):
        recording.unlink()
        verify(snapshot)
    with patch.object(adapter._Projection,"verify",remove):
        blocked(project)
    recording.write_bytes(audio[:-1]+b"x")
    blocked(project)
    recording.write_bytes(audio)
    blocked(lambda: adapter._validate_clip("video",audio,3))
    blocked(lambda: adapter._validate_clip("audio",audio[:-4],3))
    blocked(lambda: adapter.offline_projection("owner",now=now,
            approved_app_files={"calendar/files/session.txt":sha256(b"never-saved").hexdigest()}))
    print("PASS interrupted attachment capture, renamed media, missing frames, digest mismatch and unsafe app path refused")
    with db() as conn:
        conn.execute("DELETE FROM governed_recordings WHERE recording_id=?",(rid,))
    ledger.save(operation="op2",record="message",kind="turn",actor="owner",generation=1,profile="main",
                permission=1,prior=1,data={},delete=True)
    current, head, expiry = project()
    latest = history.capture(current,head,source=source,key_version=1,now=now+1,
                             covered_at=now+1,expires_at=expiry)
    assert pairing.authenticate(paired["claim_token"])
    shutil.rmtree(source)
    shutil.rmtree(control)
    shutil.rmtree(replica)
    restored = history.recover(first,latest=latest,now=now+2)
    assert segment not in restored and "records/message.json" not in restored
    assert not any(name.startswith("files/message/") for name in restored)
    assert app_name.encode() not in b"".join(restored.values())
    assert b"approved-document" in restored.values() and b"reviewed-document" in restored.values()
    print("PASS source removed, complete contacts, knowledge and app projection, newer withdrawals preserved")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="r7-offline-") as directory:
        run(Path(directory).resolve())
