"""Two fresh launcher processes preserve access. An unresolved restore blocks all normal jobs."""
from contextlib import closing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def restarted_process():
    # Seeded by the parent test. No server, broker or background jobs are started.
    from desktop import bootstrap, launcher
    state = bootstrap.prepare_data_directory(allow_new=False)
    launcher.BOOTSTRAP_STATE = state
    bootstrap.confirm_data_directory(state)
    app, restricted, reason = launcher._select_runtime_app()
    assert not restricted, reason
    with closing(TestClient(app)) as client:
        headers = {"Authorization": "Bearer " + sys.stdin.readline().strip()}
        response = client.get("/api/v1/memory", headers=headers)
        assert response.status_code == 200
        assert response.json()["items"][0]["content"] == "confirmed"
    assert launcher.settings.bootstrap_state_path.is_file()


def test_startup():
    with tempfile.TemporaryDirectory(prefix="homeserver-launch-guard-") as directory:
        root = Path(directory).resolve()
        data = root / "data"
        data.mkdir()
        os.environ.update(HOME=str(root), USERPROFILE=str(root), LOCALAPPDATA=str(root / "local"),
                          HOMESERVER_DATA_DIR=str(data))
        from desktop import launcher
        from app import database

        assert not list(data.iterdir()), "Import prepared private state"
        for failure in (launcher.backups.BackupError("synthetic-secret"), PermissionError("synthetic-secret")):
            with patch.object(launcher, "apply_pending_restore_for_startup", side_effect=failure) as decision, \
                    patch.object(database, "initialize_database") as initialize:
                app, restricted, reason = launcher._select_runtime_app()
                assert restricted and "restore safety check" in reason and "synthetic-secret" not in reason
                decision.assert_called_once()
                initialize.assert_not_called()
                with TestClient(app) as client:
                    response = client.get("/api/v1/health").json()
                    assert response["recovery"] and not response["ok"]
                    assert client.get("/api/v1/control/system").status_code == 404
                runtime = launcher.RuntimeController(app, recovery_mode=True)
                runtime.start_watchdog()
                runtime.start_remote_bridge()
                assert runtime.remote_bridge is None and runtime._watchdog_thread is None
                assert "app.main" not in sys.modules
                assert not launcher.settings.db_path.exists()
                assert not launcher.settings.bootstrap_state_path.exists()

        # This disposable test account pre-dates both restarts. Keep credentials
        # in process memory and the temporary data directory, never in argv.
        from app.services import pairing
        database.initialize_database()
        with database.db() as connection:
            connection.execute("INSERT INTO agent_memory(memory_key,content) VALUES ('synthetic','confirmed')")
        request = pairing.create_pairing_request("vp3", "Disposable", ["memory.read"])
        pairing.approve_pairing_request(request["request_id"])
        token = request["claim_token"]
        original = pairing.authenticate(token)
        secret = launcher.settings.owner_secret_path.read_bytes()
        for _ in range(2):
            subprocess.run([sys.executable, "-B", __file__, "restart"], cwd=ROOT, text=True,
                           input=token, check=True, timeout=60)
            current = pairing.authenticate(token)
            assert current["id"] == original["id"] and current["permissions"] == original["permissions"]
            assert launcher.settings.owner_secret_path.read_bytes() == secret

    print("Two blocked launches had no schema writes, jobs or bridge. Two restarts kept the saved connection.")


if __name__ == "__main__":
    if sys.argv[1:] == ["restart"]:
        restarted_process()
    else:
        test_startup()
