"""Synthetic local evidence only. No provider, device or existing owner store."""
from concurrent.futures import ThreadPoolExecutor
import importlib
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def verify():
    with tempfile.TemporaryDirectory(prefix="r7-alerts-") as tmp:
        home = Path(tmp).resolve()
        root = home / "data"
        root.mkdir(mode=0o700)
        os.environ.update(HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home),
                          HOMESERVER_DATA_DIR=str(root))
        from app.private_storage_api import _local
        from app.services import private_incidents as alerts
        from app.services import private_store as storage
        owner = ("owner_display", "owner_account")
        phone = ("private_phone", "owner_account")
        assert not alerts.observe("backup", "attention", revision=1)
        assert alerts.pending_for(*owner) == [] and not (root / "private-r7").exists()
        store = _local(True)
        before = store.status()
        with storage._open(store.control) as db:
            witness = store._state(db)
            authority = [witness[k] for k in ("vault", "generation", "permission")]
        assert not alerts.observe("backup", "attention", revision=100,
                                  expected_authority=[authority[0], 2, 1])
        for source, state, revision in [("heartbeat", "degraded", 2), ("storage", "face-detail", 2),
                                        ("backup", "degraded", 2), ("backup", "verified", True)]:
            try:
                alerts.observe(source, state, revision=revision)
                raise AssertionError("invalid observation accepted")
            except storage.Refused:
                pass
        assert not alerts.observe("backup", "verified", revision=2)
        assert not alerts.observe("backup", "attention", revision=1)
        assert alerts.pending_for(*owner) == [] and alerts.owner_history() == []
        assert alerts.observe("backup", "attention", revision=3, expected_authority=authority)
        with ThreadPoolExecutor(max_workers=6) as pool:
            retries = list(pool.map(lambda _: alerts.pending_for(*owner), range(12)))
        assert all(result == retries[0] for result in retries)
        warning = retries[0][0]
        secondary = alerts.pending_for(*phone)[0]
        assert set(warning) == {"incident", "delivery", "state", "revision"}
        assert warning["incident"] == secondary["incident"] and warning["delivery"] != secondary["delivery"]
        assert warning["revision"] == 1 and warning["state"] == "attention"
        assert not alerts.acknowledge(*owner, secondary["delivery"])
        assert not alerts.acknowledge(phone[0], "new_account", secondary["delivery"])
        assert not alerts.acknowledge(*owner, "bad-id")
        importlib.reload(alerts)
        assert not alerts.observe("backup", "attention", revision=6)
        assert not alerts.observe("backup", "verified", revision=5)
        assert alerts.pending_for(*owner) == [warning]
        assert alerts.acknowledge(*owner, warning["delivery"])
        assert alerts.acknowledge(*owner, warning["delivery"])
        assert alerts.pending_for(*owner) == [] and alerts.pending_for(*phone) == [secondary]
        # A failed durable write cannot become a delivered or settled transition.
        original = storage.PrivateStore._put

        def fail_after_write(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("injected transaction abort")

        with patch.object(storage.PrivateStore, "_put", fail_after_write):
            try:
                alerts.observe("backup", "verified", revision=7)
                raise AssertionError("write fault ignored")
            except OSError:
                pass
        assert alerts.pending_for(*phone) == [secondary]
        assert alerts.observe("backup", "verified", revision=7)
        assert not alerts.acknowledge(*phone, secondary["delivery"])
        ids = set()
        for endpoint in (owner, phone):
            recovery, = alerts.pending_for(*endpoint)
            assert recovery["incident"] == warning["incident"] and recovery["state"] == "verified"
            assert recovery["revision"] == 2 and recovery["delivery"] not in ids
            ids.add(recovery["delivery"])
            assert alerts.acknowledge(*endpoint, recovery["delivery"])
        assert not alerts.observe("backup", "attention", revision=6)
        assert not alerts.observe("backup", "verified", revision=8)
        assert alerts.pending_for(*owner) == alerts.pending_for(*phone) == []
        first, second = alerts.owner_history()
        assert sorted(v["ack"] for v in first["deliveries"].values()) == [False, True]
        assert sorted(v["ack"] for v in second["deliveries"].values()) == [True, True]
        assert [row["revision"] for row in (first, second)] == [1, 2]
        print("PASS one incident, ordered transitions and per-device retries, rollback and recovery")
        assert alerts.observe("backup", "attention", revision=9)
        assert alerts.pending_for(*owner)[0]["incident"] != warning["incident"]
        for n, state in enumerate(("degraded", "repairing", "verified"), 1):
            assert alerts.observe("storage", state, revision=n)
        current = alerts.pending_for(*phone)
        assert len(current) == 2 and any(r["revision"] == 3 and r["state"] == "verified" for r in current)
        for n in range(4, 86):
            assert alerts.observe("storage", "degraded" if n % 2 == 0 else "verified", revision=n)
        assert len(alerts.owner_history()) == 34
        assert not alerts.observe("storage", "degraded", revision=2)
        assert store.status() == before
        raw = storage._database(store.control).read_bytes()
        for marker in [*phone, warning["delivery"], warning["incident"], "attention", "verified"]:
            assert marker.encode() not in raw
        with storage._open(store.control, write=True) as db:
            db.execute("UPDATE sealed SET ciphertext=zeroblob(128) WHERE slot=?", (alerts._SLOT,))
        try:
            alerts.pending_for(*phone)
            raise AssertionError("corrupt evidence overwritten")
        except storage.Unavailable:
            pass
        assert store.status() == before
        print("PASS bounded encrypted local evidence, stale replay rejection, no change to private saves")


if __name__ == "__main__":
    verify()
