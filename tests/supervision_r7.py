"""Kill a disposable worker, then verify an owner-confirmed write through two independent reads."""
from contextlib import closing
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
LANDMARK = "R7-supervised-acknowledged"


def check_crash(command: list[str], data: Path, build: str, owner: str) -> None:
    from desktop.supervision import BUSY
    with socket.socket() as sock:
        if sock.connect_ex(("127.0.0.1", 4377)) == 0:
            raise RuntimeError("The disposable test port is already in use.")

    def read(name: str) -> dict:
        try:
            return json.loads((data / "runtime" / name).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def ready(previous: str):
        deadline = time.monotonic() + 70
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise AssertionError(("supervisor exited", process.returncode, read("supervision.json")))
            # A polling reader must not hold either Windows receipt open
            # across MoveFileEx. The worker publishes both before listening
            # and closes its listener before recording a requested exit.
            try:
                health = client.get("/api/v1/health").raise_for_status().json()
                assert health["ok"] and not health.get("recovery") and health["build_id"] == build
                writer = read("supervised-writer.json")
                if writer.get("attempt") and writer["attempt"] != previous:
                    report = read("supervision.json")
                    assert writer["attempt"] == report["attempt"] and report["state"] == "starting"
                    client.post("/__owner/session", headers={"X-HomeServer-Owner": owner}).raise_for_status()
                    return writer
            except httpx.TransportError:
                pass
            time.sleep(0.15)
        raise TimeoutError("No verified worker")

    original = (data / "security" / "owner-bootstrap.dat").read_bytes()
    with subprocess.Popen([*command, "--supervise"], cwd=ROOT) as process, \
            httpx.Client(base_url="http://127.0.0.1:4377", trust_env=False, timeout=8) as client:
        try:
            initial = ready("")
            for arg in ("--supervise", "--background"):
                code = subprocess.run([*command, arg], cwd=ROOT, timeout=60).returncode
                assert code == BUSY, ("duplicate launch", arg, code, "expected", BUSY,
                                      "same writer", read("supervised-writer.json")==initial)
                assert process.poll() is None and read("supervised-writer.json")==initial
                print("PASS duplicate",arg,"returned busy and preserved the active writer",flush=True)
            assert read("supervised-writer.json") == initial
            saved = client.post("/api/v1/control/memory",
                                json={"memory_key": "r7-supervise", "content": LANDMARK,
                                      "importance": 0.99}).raise_for_status().json()
            assert saved["created"] and saved["id"]
            assert initial["writer_pid"] not in (process.pid, os.getpid())
            start = time.monotonic()
            os.kill(initial["writer_pid"], 9 if os.name == "nt" else signal.SIGKILL)
            current = ready(initial["attempt"])
            records = client.get("/api/v1/control/memory").raise_for_status().json()["items"]
            assert [row["content"] for row in records if row["memory_key"] == "r7-supervise"] == [LANDMARK]
            elapsed = time.monotonic() - start
            assert current["writer_pid"] != initial["writer_pid"] and current["owner_key"] == "available"
            assert read("supervision.json")["failures"] == 1
            with closing(sqlite3.connect((data / "homeserver.db").as_uri() + "?mode=ro", uri=True)) as db:
                assert db.execute("SELECT id, content FROM agent_memory WHERE memory_key='r7-supervise'").fetchall() == [
                    (saved["id"], LANDMARK)]
            assert (data / "security" / "owner-bootstrap.dat").read_bytes() == original
            print(f"PASS process kill to verified owner read {elapsed:.2f}s, exactly one confirmed record", flush=True)
            assert elapsed <= 30, "Process recovery target missed"
            client.post("/api/v1/control/system/restart").raise_for_status()
            restarted = ready(current["attempt"])
            assert read("supervision.json")["failures"] == 1
            client.post("/api/v1/control/system/shutdown").raise_for_status()
            assert process.wait(timeout=60) == 0 and read("supervision.json")["state"] == "stopped"
            stopped = read("supervised-writer.json")
            assert stopped["attempt"] == restarted["attempt"] and stopped["requested_exit"] == "shutdown"
        finally:
            if process.poll() is None:
                try:
                    client.post("/api/v1/control/system/shutdown")
                    process.wait(timeout=8)
                except (httpx.HTTPError, subprocess.TimeoutExpired):
                    process.terminate()


def run() -> None:
    with tempfile.TemporaryDirectory(prefix="hs-supervise-") as tmp:
        home = Path(tmp).resolve()
        data = home / "data"
        os.environ.update(HOME=str(home), LOCALAPPDATA=str(home), USERPROFILE=str(home),
                          HOMESERVER_DATA_DIR=str(data), NO_PROXY="127.0.0.1,localhost")
        from desktop import bootstrap, supervision as monitor
        from app.config import settings
        from app.database import initialize_database
        from app.services.runtime_build import runtime_build_id

        command = [sys.executable, "-B", str(ROOT / "desktop" / "launcher.py")]
        assert subprocess.run([*command, "--supervise"], timeout=30).returncode == monitor.BLOCKED
        assert not data.exists()
        state = bootstrap.prepare_data_directory()
        bootstrap.confirm_data_directory(state)
        initialize_database()
        from app.security import OWNER_CONTROL_TOKEN
        bootstrap.record_started(state)
        status = data / "runtime" / "supervision.json"
        assert subprocess.run([*command, "--supervised-worker", "--headless"], timeout=30).returncode == monitor.BLOCKED
        check_crash(command, data, runtime_build_id(), OWNER_CONTROL_TOKEN)

        # An unrelated process exit of zero with a previous worker's valid
        # stop receipt is still a crash. Sign-in during backoff must wait.
        def try_sign_in(delay):
            assert delay == 1
            assert subprocess.run([*command, "--background"], timeout=30).returncode == monitor.BUSY

        with patch.object(monitor, "_launch", side_effect=[0, monitor.BLOCKED]), \
                patch.object(monitor, "time", wraps=time) as clock:
            clock.sleep.side_effect = try_sign_in
            assert monitor.supervise() == monitor.BLOCKED
            clock.sleep.assert_called_once_with(1)
            assert json.loads(status.read_text())["failures"] == 1

        # A visible shortcut still opens the running worker rather than
        # launching a new writer or replacing the running version.
        from desktop import launcher
        with monitor.SingleInstance(data, supervisor=True), \
                patch.object(sys, "argv", ["HomeServer.exe"]), \
                patch.object(launcher, "_wait_until_listening", return_value={
                    "version": settings.version, "build_id": runtime_build_id()}), \
                patch.object(launcher, "_open") as opened, \
                patch.object(launcher, "_request_existing_shutdown") as stop:
            launcher.main()
            opened.assert_called_once()
            stop.assert_not_called()

        def repeated_restart(ticket):
            writer = data / "runtime" / "supervised-writer.json"
            writer.write_text(json.dumps({"attempt": ticket.partition(".")[0], "writer_pid": os.getpid()}))
            monitor.record_requested_exit(ticket, "restart")
            return monitor.RESTART

        with patch.object(monitor, "_launch", side_effect=repeated_restart) as start:
            assert monitor.supervise() == monitor.EXHAUSTED and start.call_count == monitor.REQUEST_LIMIT + 1
            result = json.loads(status.read_text())
            assert result["state"] == "stopped_after_restart_loop" and result["failures"] == 0
        print("PASS sign-in during backoff, shortcut, exit receipts and separate restart cap", flush=True)

        key = settings.owner_secret_path
        old = key.read_bytes()
        key.unlink()
        assert monitor.supervise() == monitor.LOCKED and not key.exists()
        assert "unlock" in json.loads(status.read_text())["reason"]
        key.write_bytes(b"!" * 41 if os.name == "nt" else bytes([255]) * 56)
        broken = key.read_bytes()
        assert monitor.supervise() == monitor.LOCKED
        assert key.read_bytes() == broken and list(key.parent.glob("owner-bootstrap*")) == [key]
        key.write_bytes(old)
        assert OWNER_CONTROL_TOKEN not in status.read_text()
        with patch.object(monitor, "_launch", return_value=9) as start, patch.object(monitor.time, "sleep"):
            assert monitor.supervise() == monitor.EXHAUSTED and start.call_count == 3
            tickets = [call.args[0] for call in start.call_args_list]
            assert len(set(tickets)) == 3
            try:
                monitor.check_attempt(state, tickets[0])
                raise AssertionError("Stale worker admitted")
            except monitor.InventoryError:
                pass

        def replace_store(_ticket):
            settings.db_path.rename(data / "previous.db")
            settings.db_path.write_bytes((data / "previous.db").read_bytes())
            return 9

        with patch.object(monitor, "_launch", side_effect=replace_store) as start, patch.object(monitor.time, "sleep"):
            assert monitor.supervise() == monitor.BLOCKED and start.call_count == 1
        settings.pending_restore_dir.mkdir(exist_ok=True, parents=True)
        with patch.object(monitor, "_launch") as start:
            assert monitor.supervise() == monitor.BLOCKED and not start.called
        print("PASS duplicate startup, shutdown, key loss, invalid key, retry cap, stale generation, pending restore")


if __name__ == "__main__":
    run()
