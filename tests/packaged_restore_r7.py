"""Start a supplied private test build twice on a new, disposable profile."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def verify(binary: Path, home: Path) -> None:
    data = home / "data"
    os.environ.update(HOMESERVER_DATA_DIR=str(data), USERPROFILE=str(home), LOCALAPPDATA=str(home),
                      HOME=str(home), NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
    fixture = ROOT / "tests" / "packaged_restore.py"
    subprocess.run([sys.executable, fixture, "setup"], check=True, cwd=ROOT, timeout=90)
    from desktop.inventory import OFFLINE_DISK_TIMEOUT_SECONDS
    inventory = home / "report.json"
    subprocess.run([binary, "--inventory", "--output", inventory], check=True,
                   timeout=OFFLINE_DISK_TIMEOUT_SECONDS + 40)
    report = json.loads(inventory.read_text(encoding="utf-8"))
    with binary.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    assert report["packaged"] and report["decision"] == "select" and not report["blockers"]
    assert report["package_sha256"] == digest and Path(report["data_dir"]) == data
    print("Rehearsal package", digest, "SQLite", report["sqlite"]["version"], flush=True)

    if os.name == "nt" and os.environ.get("GITHUB_ACTIONS") == "true":
        disks, devices = report["windows_disks"], report["windows_physical_disks"]
        assert disks and devices and not report["storage"]["qualified"], "No packaged Windows provider evidence"
        print(f"Packaged Windows inventory {len(disks)} logical and {len(devices)} physical entries", flush=True)

    from app.security import OWNER_CONTROL_TOKEN

    decision = None
    for launch in (1, 2):
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", 4377)) == 0:
                raise RuntimeError("A server is already listening on the test port.")
        start = time.monotonic()
        with subprocess.Popen([str(binary), "--headless"], cwd=ROOT) as server:
            try:
                with httpx.Client(base_url="http://127.0.0.1:4377", trust_env=False, timeout=8) as client:
                    while time.monotonic() - start < 90:
                        if server.poll() is not None:
                            raise RuntimeError(f"Unexpected packaged process exit {server.returncode}")
                        try:
                            health = client.get("/api/v1/health").json()
                            break
                        except httpx.TransportError:
                            time.sleep(0.25)
                    else:
                        raise TimeoutError("Packaged HomeServer startup timeout")
                    assert health.get("ok") and not health.get("recovery"), health.get("reason")
                    assert health.get("build_id") == digest, "Unexpected process on test port"
                    client.post("/__owner/session", headers={"X-HomeServer-Owner": OWNER_CONTROL_TOKEN}).raise_for_status()
                    restored = client.get("/api/v1/control/backups").raise_for_status().json()["last_restore"]
                    assert restored["status"] == "applied" and restored["operation_id"]
                    if decision is None:
                        decision = restored["operation_id"]
                    assert decision == restored["operation_id"]
                    print(f"Launch {launch} verified restore in {time.monotonic() - start:.2f}s", flush=True)
                    from private_owner_r7 import packaged
                    packaged(client,launch)
                    client.post("/api/v1/control/system/shutdown").raise_for_status()
                    assert server.wait(timeout=60) == 0
            finally:
                if server.poll() is None:
                    server.terminate()
        subprocess.run([sys.executable, fixture, "verify"], check=True, cwd=ROOT, timeout=60)
    print("PASS one restore decision, two packaged launches, independent record checks")
    from supervision_r7 import check_crash
    check_crash([str(binary)], data, digest, OWNER_CONTROL_TOKEN)
    subprocess.run([sys.executable, fixture, "verify"], check=True, cwd=ROOT, timeout=60)
    assert json.loads((data / "restore" / "last-commit.json").read_text(encoding="utf-8"))["operation_id"] == decision


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Pass the path to the test HomeServer executable.")
    with tempfile.TemporaryDirectory(prefix="hs7-pack-") as tmp:
        verify(Path(sys.argv[1]).resolve(strict=True), Path(tmp).resolve())
