from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


with tempfile.TemporaryDirectory(prefix="homeserver-backup-security-") as data_dir:
    os.environ["HOMESERVER_DATA_DIR"] = data_dir

    from app.database import initialize_database  # noqa: E402
    from app.runtime import app  # noqa: E402
    from app.security import OWNER_CONTROL_TOKEN  # noqa: E402
    from app.services import backups  # noqa: E402
    from app.services.pairing import DEFAULT_PERMISSIONS  # noqa: E402

    initialize_database()
    assert all("backup" not in permission for permission in DEFAULT_PERMISSIONS)

    with TestClient(app) as client:
        pairing = client.post(
            "/api/v1/pairing/request",
            json={"app_key": "backup-boundary", "app_name": "Backup Boundary", "permissions": ["agent.chat"]},
        ).json()
        assert client.post("/__owner/session", headers={"X-HomeServer-Owner": OWNER_CONTROL_TOKEN}).status_code == 200
        assert client.post("/api/v1/pairing/approve", json={"code": pairing["code"]}).status_code == 200
        token = pairing["claim_token"]
        client.cookies.clear()
        assert client.get(
            "/api/v1/control/backups",
            headers={"Authorization": f"Bearer {token}"},
        ).status_code == 401

    # The manifest and digest are valid for each candidate. Verification must
    # still reject a renamed private package on a backup restored from disk.
    asset = backups.settings.knowledge_files_dir / "ordinary.wav"
    asset.parent.mkdir(parents=True, exist_ok=True)
    asset.write_bytes(b"RIFF0123")
    backup = backups.create_backup("security-test")
    original = Path(backup["path"]).read_bytes()

    for value in (b"VP3M0123", b"VP3B0123", b"VP3U0123", b"\x84\x65trust0"):
        output = io.BytesIO()
        member = "knowledge/files/ordinary.wav"
        with zipfile.ZipFile(io.BytesIO(original)) as source, zipfile.ZipFile(output,"w") as target:
            manifest = json.loads(source.read("manifest.json"))
            entry = next(item for item in manifest["files"] if item["path"] == member)
            entry["sha256"] = hashlib.sha256(value).hexdigest()
            replacements = {"manifest.json": json.dumps(manifest).encode(), member: value}
            for name in source.namelist():
                target.writestr(name, replacements.get(name,source.read(name)))
        asset.write_bytes(value)
        for attempt in (lambda: backups.create_backup("security-test"),
                        lambda: backups.stage_restore(io.BytesIO(output.getvalue()), "restore.zip")):
            try:
                attempt()
                raise AssertionError("Reserved file accepted")
            except backups.BackupError as exc:
                assert "reserved private file" in str(exc), str(exc)
        assert Path(backup["path"]).read_bytes() == original
        assert asset.read_bytes() == value and not backups.settings.pending_restore_dir.exists()
    asset.write_bytes(b"RIFF0123")

    # Legacy snapshots may contain a purchase receipt even with no attachment.
    from app.database import db
    raw = json.dumps({"records":[{"data":{"metadata":{"unit":"demo","receipt":"a"*64}}}]})
    with db() as connection:
        connection.execute("INSERT INTO workspace_sync_snapshots(peer_id,dataset,revision,body_json,record_count,synced_at) VALUES(?,?,?,?,?,?)",
                           ("local", "knowledge", hashlib.sha256(raw.encode()).hexdigest(), raw, 1, "2026-12-29"))
    try:
        backups.create_backup("security-test")
        raise AssertionError("Private workspace snapshot archived")
    except backups.BackupError as exc:
        assert "reserved private workspace data" in str(exc), str(exc)
    with db() as connection:
        connection.execute("DELETE FROM workspace_sync_snapshots WHERE peer_id='local'")

    def archive_with_extra(name: str) -> bytes:
        output = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(original), "r") as source, zipfile.ZipFile(output, "w") as target:
            for info in source.infolist():
                target.writestr(info.filename, source.read(info.filename))
            target.writestr(name, b"malicious")
        return output.getvalue()

    unsafe_names = [
        "../outside.txt",
        "knowledge/files/NUL.txt",
        "DATABASE/HOMESERVER.DB",
        "knowledge/files/stream:payload.txt",
        "knowledge/files/trailing. ",
    ]
    for unsafe in unsafe_names:
        try:
            backups.stage_restore(io.BytesIO(archive_with_extra(unsafe)), "unsafe.zip")
            raise AssertionError(f"Unsafe backup path was accepted: {unsafe}")
        except backups.BackupError:
            pass
        assert not backups.settings.pending_restore_dir.exists()

print("HomeServer backup security test passed")
