"""Interrupt real store renames in a child process. Observer reads stores independently."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
FAULT = 71
LOCKED = 72


def seed(data: Path):
    os.environ["HOMESERVER_DATA_DIR"] = str(data)
    from app.database import initialize_database, db
    from app.services import backups, homeserver_app_prebuilt as prebuilt, homeserver_app_resources as resources
    initialize_database()
    prebuilt.install("vp3.notes")
    resources.write_file("vp3.notes", "demo/state.txt", b"restored")
    files = data / "knowledge" / "files"
    files.mkdir(parents=True, exist_ok=True)
    (files / "proof.txt").write_bytes(b"restored")
    with db() as conn:
        conn.execute("INSERT INTO agent_memory(content) VALUES ('restored')")
    backup = backups.create_backup()
    with Path(backup["path"]).open("rb") as stream:
        backups.stage_restore(stream)
    resources.write_file("vp3.notes", "demo/state.txt", b"original")
    (files / "proof.txt").write_bytes(b"original")
    with db() as conn:
        conn.execute("UPDATE agent_memory SET content='original'")


def child(point: str):
    from app.services import backups, restore_runtime as runtime

    def boundary(label):
        if point == "reverse" and label == "before:commit":
            raise OSError("simulated verification refusal")
        if point == "reverse" and label == "rollback:homeserver.db":
            raise OSError("simulated reversal refusal")
        if point == label:
            # No context-manager cleanup, exception handlers or atexit callbacks.
            os._exit(FAULT)

    runtime._boundary = boundary
    if point in ("report-io", "quarantine-io"):
        target = backups if point == "report-io" else runtime
        attribute = "_write_restore_result" if point == "report-io" else "_record_latest_quarantine"
        with patch.object(target, attribute, side_effect=OSError("disk full")):
            result = runtime.apply_pending_restore_for_startup()
        assert result["status"] == "applied" and result["report_pending"]
        return
    try:
        runtime.apply_pending_restore_for_startup()
        runtime.guard_normal_start()
    except backups.BackupError:
        if point not in ("restart", "reverse"):
            raise
        try:
            runtime.guard_normal_start()
        except backups.BackupError:
            sys.exit(LOCKED)
        raise AssertionError("Startup could bypass recovery")


def observe(path: Path, expected: str):
    dbpath = path / "homeserver.db"
    with closing(sqlite3.connect(dbpath.as_uri() + "?immutable=1", uri=True)) as db:
        assert db.execute("SELECT content FROM agent_memory").fetchall() == [(expected,)]
        assert db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        entries = db.execute("SELECT count(*) FROM activity_log WHERE action='backup.restored'").fetchone()
        assert entries == (int(expected == "restored"),)
    assert (path / "knowledge/files/proof.txt").read_text() == expected
    assert [p.read_text() for p in (path / "app-data").rglob("state.txt")] == [expected]


def rehearse(root: Path, seed_path: Path, case):
    i, (kind, point, outcome) = case
    with tempfile.TemporaryDirectory(dir=root, prefix=f"case-{i}-") as tmp:
        data = Path(tmp) / "data"
        shutil.copytree(seed_path, data)
        raw = {name: b"damaged-" + name.encode() for name in ("homeserver.db", "homeserver.db-wal",
                                                            "homeserver.db-shm", "homeserver.db-journal")}
        if kind != "healthy":
            assert not (data / "homeserver.db").exists()
            if kind == "damaged":
                for name, content in raw.items():
                    (data / name).write_bytes(content)

        def run(event, expected):
            result = subprocess.run([sys.executable, "-B", __file__, "child", event],
                                    cwd=ROOT, env={**os.environ, "HOMESERVER_DATA_DIR": str(data)}, timeout=90)
            assert result.returncode == expected, (kind, point, event, result.returncode)

        run(point, LOCKED if point == "reverse" else 0 if point.endswith("-io") else FAULT)
        record = data / "restore/active-restore.json"
        if point == "reverse":
            assert record.exists()
            op, = (data / "restore").glob("operation-*")
            assert (op / "old/homeserver.db").exists() and (op / "new/homeserver.db").exists()
        for _ in range(2):
            run("restart", LOCKED if outcome == "locked" else 0)
            if outcome == "locked":
                if kind == "damaged":
                    assert all((data / k).read_bytes() == v for k, v in raw.items())
                else:
                    assert not (data / "homeserver.db").exists()
                continue
            if kind == "healthy":
                observe(data, outcome)
                if outcome == "restored":
                    assert any((p / "old/homeserver.db").is_file() for p in (data / "restore").glob("operation-*"))
            else:
                with closing(sqlite3.connect((data / "homeserver.db").as_uri() + "?immutable=1", uri=True)) as db:
                    assert db.execute("SELECT content FROM agent_memory").fetchall() == [("restored",)]
                if kind == "damaged":
                    q = json.loads((data / "restore/unreadable-live-latest.json").read_text())
                    assert all((Path(q["path"]) / k).read_bytes() == v for k, v in raw.items())
            assert not record.exists()
            assert not (data / "restore/pending").exists()
            status = json.loads((data / "restore/restore-result.json").read_text())
            if outcome == "restored":
                assert status == json.loads((data / "restore/last-commit.json").read_text())
                assert not status["independent_verified"]
            else:
                assert status["status"] == "failed"
        return kind, point, outcome


def main(root: Path):
    os.environ.update(HOME=str(root), USERPROFILE=str(root), LOCALAPPDATA=str(root / "local"))
    source = root / "normal"
    seed(source)
    # Use an approved no-app archive for a replacement with no local registration.
    from app.database import db
    from app.services import backups
    with db() as conn:
        conn.execute("UPDATE agent_memory SET content='restored'")
        conn.execute("UPDATE backup_policy SET include_app_data=0 WHERE singleton_id=1")
    safe = backups.create_backup()
    replacement = root / "replacement"
    staged = source / "restore/pending"
    (replacement / "restore").mkdir(parents=True)
    shutil.move(staged, replacement / "existing")
    with Path(safe["path"]).open("rb") as stream:
        assert not backups.stage_restore(stream)["app_data"]["included"]
    shutil.move(staged, replacement / "restore/pending")
    shutil.move(replacement / "existing", staged)
    with db() as conn:
        conn.execute("UPDATE agent_memory SET content='original'")
        conn.execute("UPDATE backup_policy SET include_app_data=1 WHERE singleton_id=1")
    cases = []
    for store in ("knowledge/files", "app-data", "homeserver.db"):
        for phase in ("old", "new"):
            for when in ("before", "after"):
                cases.append(("healthy", f"{when}:{phase}:{store}", "original"))
    for point in ("before:verification", "after:verification", "before:commit", "reverse"):
        cases.append(("healthy", point, "original"))
    for point in ("after:commit", "before:cleanup", "after:cleanup", "before:report", "after:report", "report-io"):
        cases.append(("healthy", point, "restored"))
    for name in ("homeserver.db-wal", "homeserver.db-shm", "homeserver.db-journal", "homeserver.db"):
        for when in ("before", "after"):
            cases.append(("damaged", f"{when}:old:{name}", "locked"))
    for kind in ("damaged", "empty"):
        cases.extend([(kind, "before:commit", "locked"), (kind, "after:commit", "restored")])
    cases.extend([("damaged", "quarantine-io", "restored"), ("healthy", "copy:app-data", "restored"),
                  ("damaged", "before:directory", "restored")])
    with ThreadPoolExecutor(max_workers=3) as pool:
        def one(case):
            return rehearse(root, source if case[1][0] == "healthy" else replacement, case)
        for result in pool.map(one, enumerate(cases)):
            print("PASS", *result, flush=True)
    print(f"PASS {len(cases)} interruption cases, {2 * len(cases)} fresh restarts")


if __name__ == "__main__":
    if sys.argv[1:2] == ["child"]:
        child(sys.argv[2])
    else:
        with tempfile.TemporaryDirectory(prefix="hs7-") as folder:
            main(Path(folder).resolve())
