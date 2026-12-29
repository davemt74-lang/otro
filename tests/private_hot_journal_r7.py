"""Real SQLite process crashes in disposable live stores and read-only copies."""
import hashlib
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.services import private_store as storage

# Force dirty pages to reach the database before exiting without COMMIT,
# ROLLBACK, connection close or any Python cleanup. SQLite owns the journal.
CRASH = """
import os, sys
from pathlib import Path
from app.services import private_store as storage
with storage._open(Path(sys.argv[1]), write=True) as db:
    db.execute("PRAGMA cache_size=2")
    db.execute("PRAGMA cache_spill=ON")
    changed = db.execute("UPDATE sealed SET ciphertext=zeroblob(4096) WHERE slot=?", (sys.argv[2],))
    assert changed.rowcount == 1
    db.execute("INSERT INTO sealed VALUES ('uncommitted',zeroblob(4194304))")
    os._exit(91)
"""


def inventory(folder):
    return {p.name: (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).digest())
            for p in folder.iterdir()}


class HotJournal(unittest.TestCase):
    def crash_and_reopen(self, level, witness):
        with tempfile.TemporaryDirectory(prefix="hs-r7-crash-") as tmp:
            root = Path(tmp).resolve()
            control = root / "control"
            members = [root / f"member{i}" for i in range(storage.LEVELS[level])]
            for directory in [control,*members]:
                directory.mkdir()
            key = bytes(range(32))
            original = storage.PrivateStore(control, "owner", key)
            original.initialize(members, level=level, rehearsal=level=="protected")
            request = dict(operation="first", record="message", kind="turn", profile="me",
                           actor="owner", generation=1, permission=1, prior=0,
                           data={"turn":"t1","text":"durable"}, files={"image":b"fixture"})
            expected = "saved_locally" if level=="local" else "rehearsal_verified"
            receipt = original.save(**request)
            self.assertEqual(receipt["status"], expected)
            anchor = original.recovery_anchor()
            damaged = control if witness else members[0]
            database = storage._database(damaged)
            before = database.stat().st_size
            target = "witness" if witness else "value/first"
            child = subprocess.run([sys.executable,"-B","-c",CRASH,str(damaged),target],
                                   cwd=ROOT, timeout=30, capture_output=True)
            self.assertEqual(child.returncode, 91, child.stderr)
            self.assertGreater(database.stat().st_size, before)
            journal = database.with_name(database.name+"-journal")
            self.assertGreater(journal.stat().st_size, 512)

            # Identical bytes in a detached recovery copy must neither
            # trigger rollback nor be treated as a verified restore point.
            offline = root / "offline"
            shutil.copytree(damaged, offline)
            snapshot = inventory(offline)
            live = storage.PrivateStore(control, "owner", key)
            with self.assertRaises((sqlite3.Error, storage.Unavailable)):
                with storage._open(offline) as db:
                    db.execute("SELECT slot FROM sealed").fetchall()
            if not witness:
                with self.assertRaises((sqlite3.Error, storage.Unavailable)):
                    live.recover_member(offline, anchor, trusted_sha256=storage._digest(anchor), now=1)
            self.assertEqual(inventory(offline), snapshot)

            # The first caller can be a client retry, the local status
            # panel or a read of the previous confirmation.
            if level=="local":
                if witness:
                    self.assertEqual(live.save(**request), receipt)
                else:
                    self.assertTrue(live.status()["write_available"])
            value, saved = live.read("message", "me", now=1)
            self.assertEqual(value["data"], request["data"])
            self.assertEqual(value["files"], {"image":"Zml4dHVyZQ=="})
            self.assertEqual(saved, receipt)
            self.assertTrue(live.status()["write_available"])
            self.assertFalse(journal.exists())
            self.assertEqual(live.save(**request), receipt)
            self.assertEqual(live.status()["sequence"], 1)
            next_request = request | dict(operation="second", prior=1, data={"turn":"t1","text":"next"})
            self.assertEqual(live.save(**next_request)["status"], expected)
            self.assertEqual(live.status()["sequence"], 2)
            with storage._open(damaged) as db:
                self.assertIsNone(db.execute("SELECT 1 FROM sealed WHERE slot='uncommitted'").fetchone())
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(inventory(offline), snapshot)

    def test_local_witness(self):
        self.crash_and_reopen("local", True)

    def test_local_member(self):
        self.crash_and_reopen("local", False)

    def test_rehearsal_witness(self):
        self.crash_and_reopen("protected", True)

    def test_rehearsal_member(self):
        self.crash_and_reopen("protected", False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
