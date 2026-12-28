"""R7 04. Exercise real startup in fresh processes, using disposable data only."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def restart() -> None:
    from app.config import settings
    from app.services.restore_runtime import apply_pending_restore_for_startup

    args = json.loads(sys.stdin.readline())
    result = apply_pending_restore_for_startup()
    if args["apply"]:
        assert result and result["status"] == "applied"
    assert not settings.pending_restore_dir.exists()
    assert settings.db_path.is_file()
    # Inspect before even importing the ordinary server.
    with closing(sqlite3.connect(settings.db_path)) as db:
        assert db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("SELECT content FROM agent_memory").fetchall() == [("known record",)]
        assert db.execute("SELECT COUNT(*) FROM pairing_requests").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM homeserver_member_sessions").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM action_requests").fetchone() == (0,)
        stored, = db.execute("SELECT stored_name FROM knowledge_documents").fetchone()
        assert (settings.knowledge_files_dir / stored).read_bytes() == b"retained file"
        if args["same_pc"]:
            assert db.execute("SELECT permission FROM app_permissions WHERE allowed=1").fetchall() == [("memory.read",)]
        else:
            for table in ("paired_apps", "app_permissions", "app_capability_scopes", "homeserver_members"):
                assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
            assert not settings.owner_secret_path.exists()
    from fastapi.testclient import TestClient
    from app.main import app

    with closing(TestClient(app)) as client:
        for token, expected in ((args["stale"], 401), (args["current"], 200 if args["same_pc"] else 401)):
            reply = client.get("/api/v1/memory", headers={"Authorization": "Bearer " + token})
            assert reply.status_code == expected
            if expected == 200:
                assert reply.json()["items"][0]["content"] == "known record"


def stage_replacement() -> None:
    from app.config import settings
    from app.services.backups import stage_restore

    assert not settings.db_path.exists()
    if sys.argv[2] == "damaged":
        settings.db_path.write_bytes(b"unreadable synthetic fixture")
    with Path(sys.argv[3]).open("rb") as source:
        stage_restore(source)


def run(root: Path) -> None:
    original = root / "original"
    original.mkdir()
    os.environ.update(HOMESERVER_DATA_DIR=str(original), HOME=str(root), USERPROFILE=str(root),
                      LOCALAPPDATA=str(root / "local"))
    from app.config import settings
    from app.database import db, initialize_database
    from app.services import backups, knowledge, pairing
    from app.services.owner_secret import load_or_create_owner_secret

    assert settings.db_path.parent == original
    initialize_database()
    original_secret = load_or_create_owner_secret()
    old = pairing.create_pairing_request("test_app", "Old test app", ["memory.read", "files.read"])
    pairing.approve_pairing_request(old["request_id"])
    pairing.create_pairing_request("pending", "Archived request", ["memory.read"])
    with db() as con:
        con.execute("INSERT INTO agent_memory(content) VALUES('known record')")
        con.execute("""INSERT INTO homeserver_members(member_id,username,display_name,password_hash,password_salt)
                       VALUES ('test','member','Test','fixture','synthetic')""")
        con.execute("INSERT INTO homeserver_member_sessions(session_hash,member_id,expires_at) VALUES('test','test','2099')")
        con.execute("""INSERT INTO action_requests(id,action_key,source_app_key,actor_type,arguments_json,expires_at)
                       VALUES ('old','memory.write','app:test_app','app','{}','2099')""")
    knowledge.ingest_document("document.txt", "text/plain", b"retained file")
    archive = Path(backups.create_backup("manual")["path"])

    pairing.revoke_paired_app("test_app")
    current = pairing.create_pairing_request("test_app", "Current test app", ["memory.read"])
    pairing.approve_pairing_request(current["request_id"])
    with db() as con:
        con.execute("DELETE FROM pairing_requests")
        con.execute("DELETE FROM homeserver_members")
        con.execute("DELETE FROM action_requests")
    access = pairing.authenticate(current["claim_token"])

    def exercise(data: Path) -> None:
        for first in (True, False):
            # Pass throwaway credentials through stdin. Never include them in logs or argv.
            payload = dict(stale=old["claim_token"], current=current["claim_token"],
                           same_pc=data == original, apply=first)
            subprocess.run([sys.executable, "-B", __file__, "restart"], cwd=ROOT, check=True,
                           input=json.dumps(payload), text=True, timeout=60,
                           env={**os.environ, "HOMESERVER_DATA_DIR": str(data)})

    for _ in range(2):
        with db() as con:
            con.execute("UPDATE agent_memory SET content='after backup'")
        with archive.open("rb") as source:
            backups.stage_restore(source)
        exercise(original)
        assert pairing.authenticate(current["claim_token"]) == access
        assert load_or_create_owner_secret() == original_secret

    for case in ("empty", "damaged"):
        data = root / case
        data.mkdir()
        subprocess.run([sys.executable, "-B", __file__, "stage", case, str(archive)], cwd=ROOT, check=True,
                       timeout=60, env={**os.environ, "HOMESERVER_DATA_DIR": str(data)})
        exercise(data)

    print("PASS 4 staged restores, 8 process starts, 16 HTTP checks. Local identity stayed local.")


if __name__ == "__main__":
    if sys.argv[1:] == ["restart"]:
        restart()
    elif sys.argv[1:2] == ["stage"]:
        stage_replacement()
    else:
        with tempfile.TemporaryDirectory(prefix="r7-restore-startup-") as directory:
            run(Path(directory).resolve())
