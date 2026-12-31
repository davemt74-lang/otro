"""R7 finding 04. All credentials and both installations are disposable."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def fingerprint(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def expect_stop(action) -> None:
    try:
        action()
    except BackupError:
        return
    raise AssertionError("Unsafe data was accepted")


with tempfile.TemporaryDirectory(prefix="r7-authority-") as folder:
    root = Path(folder)
    os.environ["HOMESERVER_DATA_DIR"] = folder

    from fastapi.testclient import TestClient
    from app.config import settings
    from app.database import db, initialize_database
    from app.main import app
    from app.services import pairing
    from app.services.backups import BackupError
    from app.services.restore_content import prepare_content, verify_app_authority

    live = settings.db_path
    assert live.parent == root
    initialize_database()
    # A disposable account is connected before either upgrade.
    old = pairing.create_pairing_request("vp3", "Disposable", ["memory.read", "files.read"])
    pairing.approve_pairing_request(old["request_id"])
    stale = old["claim_token"]
    pairing.create_pairing_request("unused", "Stale request", ["memory.read"])
    with db() as con:
        con.execute("UPDATE agents SET id=17, instructions='old instructions' WHERE is_primary=1")
        con.execute("INSERT INTO agent_memory(agent_id,memory_key,content) VALUES(17,'known','saved')")
        con.execute("INSERT INTO contacts(display_name) VALUES ('Owner contact')")
        con.execute("""INSERT INTO knowledge_items(title,content,metadata_json,source_path)
                       VALUES ('Owner knowledge','Saved material','{"external":{"app_key":"vp3"}}','external://vp3/doc')""")
        con.execute("INSERT INTO knowledge_collections(id,collection_key,name) VALUES(90,'test','Test')")
        con.execute("INSERT INTO knowledge_collection_items(knowledge_item_id,collection_id) VALUES(1,90)")
        con.execute("INSERT INTO app_knowledge_collection_scopes(paired_app_id,collection_id) VALUES(1,90)")
        con.execute("UPDATE workspace_sync_settings SET session_hash='OLD_SESSION',peer_id='stale'")
        con.execute("""INSERT INTO homeserver_members(member_id,username,display_name,password_hash,password_salt)
                       VALUES ('member','member','Member','STALE_PASSWORD','test')""")
        con.execute("INSERT INTO homeserver_member_sessions(session_hash,member_id,expires_at) VALUES('STALE_SESSION','member','2099')")
        con.execute("""INSERT INTO action_requests(id,action_key,source_app_key,actor_type,arguments_json,expires_at)
                       VALUES ('old','memory.write','app:vp3','app','{}','2099')""")
        con.execute("""INSERT INTO homeserver_apps(app_id,app_key,name,app_class,source_type,lifecycle_state,installed_version)
                       VALUES ('app_1','test.notes','Notes','user','zip','installed','1.2')""")
    staged = root / "staged.db"
    shutil.copyfile(live, staged)
    staged_before = fingerprint(staged)
    # All changes below occurred after capture. Current permissions must win.
    pairing.revoke_paired_app("vp3")
    current = pairing.create_pairing_request("vp3", "Current install", ["memory.read"])
    pairing.approve_pairing_request(current["request_id"])
    token = current["claim_token"]
    before = pairing.authenticate(token)
    assert before["permissions"] == ["memory.read"]
    with db() as con:
        con.execute("DELETE FROM pairing_requests")
        con.execute("DELETE FROM action_requests")
        con.execute("DELETE FROM app_knowledge_collection_scopes")
        con.execute("UPDATE homeserver_members SET status='disabled',password_hash='CURRENT_PASSWORD'")
        con.execute("UPDATE agents SET instructions='current instructions'")
        con.execute("UPDATE agent_memory SET content='after backup'")
        con.execute("UPDATE workspace_sync_settings SET session_hash='CURRENT_SESSION',peer_id='local'")

    def check_request(raw: str, expected: int) -> None:
        # Use the real request/permission path, without the application lifespan
        # or any background services and without an external network request.
        with closing(TestClient(app)) as client:
            response = client.get("/api/v1/memory", headers={"Authorization": "Bearer " + raw})
            assert response.status_code == expected
            if expected == 200:
                assert response.json()["items"][0]["content"] == "saved"

    for attempt in (1, 2):
        candidate = root / f"candidate-{attempt}.db"
        previous = fingerprint(live)
        report = prepare_content(staged, live, candidate)
        assert fingerprint(live) == previous and fingerprint(staged) == staged_before
        assert report["authority"] == "current" and report["member_sessions_invalidated"] == (1 if attempt == 1 else 0)
        assert "saved" not in json.dumps(report)
        assert not list(root.glob(f"{candidate.name}-*"))
        os.replace(candidate, live)
        initialize_database()
        assert pairing.authenticate(token) == before
        check_request(token, 200)
        check_request(stale, 401)
        with db() as con:
            for table in ("pairing_requests", "action_requests", "homeserver_member_sessions", "app_knowledge_collection_scopes"):
                assert con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
            assert con.execute("SELECT instructions FROM agents").fetchone()[0] == "current instructions"
            assert tuple(con.execute("SELECT status,password_hash FROM homeserver_members").fetchone()) == ("disabled","CURRENT_PASSWORD")
            assert con.execute("SELECT session_hash FROM workspace_sync_settings").fetchone()[0] == "CURRENT_SESSION"
            assert con.execute("SELECT COUNT(*) FROM knowledge_chunks_fts WHERE knowledge_chunks_fts MATCH 'material'").fetchone()[0] == 1
    print("PASS two upgrades retained the same request and denied stale authority")

    manifest = {"apps": [{"app_id": "app_1", "app_key": "test.notes", "installed_version": "1.2",
                          "data_schema_version": "1", "files": 1}],
                "files": [{"path": "app-data/app_1/files/data.txt"}]}
    verify_app_authority(live, {})
    verify_app_authority(live, manifest)
    app_root = root / "app-data"
    app_dir = app_root / "new_app" / "files"
    app_dir.mkdir(parents=True)
    v2 = dict(manifest, format_version=2, coverage={"app_data": True})
    verify_app_authority(live, v2, live_app_data=app_root)
    (app_dir / "confirmed.txt").write_text("new user save", encoding="utf-8")
    expect_stop(lambda: verify_app_authority(live, v2, live_app_data=app_root))
    verify_app_authority(live, {"format_version": 1}, live_app_data=app_root)
    assert (app_dir / "confirmed.txt").read_text(encoding="utf-8") == "new user save"
    for key in ("app_key", "installed_version", "data_schema_version", "app_id"):
        changed = {**manifest, "apps": [{**manifest["apps"][0], key: "unverified"}]}
        expect_stop(lambda: verify_app_authority(live, changed))
    expect_stop(lambda: verify_app_authority(live, {**manifest, "apps": []}))

    replacement = root / "replacement.db"
    report = prepare_content(staged, None, replacement)
    assert report["authority"] == "none"
    expect_stop(lambda: verify_app_authority(replacement, manifest))
    with closing(sqlite3.connect(replacement)) as con:
        for table in ("app_permissions", "paired_apps", "pairing_requests", "app_capability_scopes",
                      "app_knowledge_collection_scopes", "action_requests", "homeserver_members",
                      "homeserver_member_sessions", "homeserver_apps"):
            assert con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        assert con.execute("SELECT peer_id,session_hash FROM workspace_sync_settings").fetchone() == ("","")
        assert con.execute("SELECT display_name FROM contacts").fetchone()[0] == "Owner contact"
        assert con.execute("SELECT content,agent_id FROM agent_memory").fetchone() == ("saved",1)
        assert con.execute("SELECT metadata_json,source_path FROM knowledge_items").fetchone() == ("{}",None)
        assert con.execute("""SELECT collection_key FROM knowledge_collections c
                              JOIN knowledge_collection_items i ON c.id=i.collection_id""").fetchone()[0] == "test"
        assert not con.execute("PRAGMA foreign_key_check").fetchall()
    for sentinel in (b"STALE_PASSWORD", b"STALE_SESSION", b"OLD_SESSION", b"old instructions"):
        assert sentinel not in replacement.read_bytes()
    assert fingerprint(staged) == staged_before
    print("PASS replacement contained approved content only, local app authority checked")

    for i, sql in enumerate((
        "ALTER TABLE contacts ADD COLUMN permission TEXT",
        "CREATE TRIGGER unauthorized AFTER INSERT ON agent_memory BEGIN DELETE FROM paired_apps; END",
        "CREATE VIEW injected AS SELECT * FROM paired_apps",
    )):
        changed_db = root / f"unrecognized-{i}.db"
        shutil.copyfile(staged, changed_db)
        with closing(sqlite3.connect(changed_db)) as con:
            con.execute(sql)
            con.commit()
        before_hash = fingerprint(live)
        expect_stop(lambda: prepare_content(changed_db, live, root / f"blocked-{i}.db"))
        assert fingerprint(live) == before_hash

    expect_stop(lambda: prepare_content(staged, staged, root / "untrusted-current.db"))
    specialist = root / "specialist.db"
    shutil.copyfile(staged, specialist)
    with closing(sqlite3.connect(specialist)) as con:
        con.execute("INSERT INTO agents(id,name) VALUES(21,'Private specialist')")
        con.execute("UPDATE agent_memory SET agent_id=21")
        con.commit()
    expect_stop(lambda: prepare_content(specialist, None, root / "unverified-agent.db"))
    with closing(sqlite3.connect(specialist)) as con:
        con.execute("UPDATE agent_memory SET agent_id=17,expires_at='2001-01-01'")
        con.commit()
    expect_stop(lambda: prepare_content(specialist, None, root / "expired-memory.db"))
    mismatch = root / "conflicting-records.db"
    shutil.copyfile(staged, mismatch)
    with closing(sqlite3.connect(mismatch)) as con:
        con.execute("UPDATE contacts SET created_at='1900-01-01'")
        con.commit()
    expect_stop(lambda: prepare_content(mismatch, live, root / "conflicting-contact.db"))
    with db() as con:
        con.execute("INSERT INTO app_knowledge_collection_scopes(paired_app_id,collection_id) VALUES(1,1)")
    with closing(sqlite3.connect(mismatch)) as con:
        con.execute("DELETE FROM contacts")
        con.execute("INSERT INTO knowledge_items(title,content) VALUES('new','must not inherit shared scope')")
        con.commit()
    expect_stop(lambda: prepare_content(mismatch, live, root / "scope-collision.db"))
    with closing(sqlite3.connect(live)) as con:
        con.execute("UPDATE agent_memory SET content='uncheckpointed'")
        con.commit()
        assert Path(f"{live}-wal").stat().st_size > 0
        expect_stop(lambda: prepare_content(staged, live, root / "pending-log.db"))
        assert con.execute("SELECT content FROM agent_memory").fetchone()[0] == "uncheckpointed"
    with db() as con:
        con.execute("""INSERT INTO federated_record_links(authority_source,dataset,authority_key,canonical_id,
                       observed_source,tombstoned) VALUES ('homeserver','memory','agent_memory:1','sample','homeserver',1)""")
    previous = fingerprint(live)
    expect_stop(lambda: prepare_content(staged, live, root / "deleted.db"))
    expect_stop(lambda: prepare_content(staged, live, live))
    assert fingerprint(live) == previous and fingerprint(staged) == staged_before
    print("PASS unknown schema, pending journal, deletion conflicts and path reuse stopped before activation")
