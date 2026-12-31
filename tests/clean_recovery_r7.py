"""Reopen a disposable history with no live tree and no saved remote session."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.private_checkpoints import CheckpointJob
from app.services.private_recovery_r7 import measure_essentials
from app.services.private_store import PrivateStore


def read_only(history, kits):
    sample = json.load(sys.stdin)
    start = time.monotonic()
    job = CheckpointJob(history, kits, "local_owner", bytes.fromhex(sample["key"]),
                        rehearsal=sample["rehearsal"])
    result = measure_essentials(
        job, verify_owner=lambda owner: owner == "local_owner",
        authorized_view=lambda inv, digest: (
            digest == sample["expected"] and inv["withdrawn"] == ["removed"]
            and inv["permission"] == 2 and inv["sequence"] == 8 and inv["generation"] == 2),
        knowledge_check=lambda docs: docs["reference"] == {"value": "north-window"},
        target_seconds=900, elapsed_before=time.monotonic()-start)
    assert result["records"] == 6 and result["bytes"] > 64*1024**2
    assert result["within_target"] and not any(result[k] for k in
                                               ("activated", "write_access", "playback_verified"))
    print(json.dumps(result))


def trial(separate):
    locations = [None, "/dev/shm", Path.cwd()] if separate else [None]*3
    with ExitStack() as stack:
        live, history, kits = [Path(stack.enter_context(tempfile.TemporaryDirectory(dir=root))).resolve()
                               for root in locations]
        if separate:
            assert len({p.stat().st_dev for p in (live, history, kits)}) == 3
        for name in ("witness", "storage"):
            (live/name).mkdir()
        store = PrivateStore(live/"witness", "local_owner", secrets.token_bytes(32))
        store.initialize([live/"storage"])
        key = secrets.token_bytes(32)
        job = CheckpointJob(history, kits, "local_owner", key, rehearsal=not separate)

        def save(name, op, kind, body, **extras):
            options = dict(profile="owner", actor="local_owner", generation=1, permission=1, prior=0)
            reply = store.save(operation=op, record=name, kind=kind, data=body, **(options | extras))
            assert reply["status"] == "saved_locally"
        save("conversation", "op1", "turn", {"thread":"main", "turn":"one", "text":"test"})
        save("removed", "op2", "memory", {"content":"old"})
        job.checkpoint(store, source=live, initialize=True)
        save("removed", "op3", "memory", {}, prior=1, delete=True)
        save("reference", "op4", "knowledge", {"value":"north-window"})
        for i in range(4):
            save(f"project{i}", f"op{i+5}", "project", {"title":"test"},
                 files={"sample":os.urandom(16*1024**2)})
        store.fence(generation=1, revoke="revoked")
        job.checkpoint(store, source=live)
        _, expected, _ = store.snapshot(now=int(time.time()))
        # Only remove the private temp directory created in this test.
        shutil.rmtree(live)
        for i in range(4):
            start = time.monotonic()
            with tempfile.TemporaryDirectory() as new:
                env = dict(os.environ, HOME=new, USERPROFILE=new, LOCALAPPDATA=new, HOMESERVER_DATA_DIR=new)
                case = dict(expected=expected, rehearsal=not separate,
                            key=(key if i else secrets.token_bytes(32)).hex())
                run = subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()),
                                      "--read", str(history), str(kits)], cwd=new, env=env, timeout=100,
                                     input=json.dumps(case), text=True, capture_output=True)
                if i == 0:
                    assert run.returncode != 0 and not run.stdout, "wrong key accepted"
                    print("PASS other recovery key refused")
                    continue
                assert run.returncode == 0, run.stderr[-700:]
                record = json.loads(run.stdout)
                record.update(including_launch_ms=round((time.monotonic()-start)*1000))
                assert record["including_launch_ms"] <= 900000
                print("PASS fresh process", json.dumps(record), flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--read"]:
        read_only(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        trial(sys.argv[1:] == ["--separate-volumes"])
