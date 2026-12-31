"""Owner gateway through foreground watch and recovery history, in temporary directories.

Pass --volumes with three independent scratch locations to exercise the
normal volume and missed-window incident checks. This does not qualify drives.
"""
from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
from pathlib import Path
import secrets
import sys
import tempfile
from threading import Event
import time

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
URL = "http://127.0.0.1:4377"
API = "/api/v1/control/protection-r7"
HEADERS = {"X-VP3-Local":"protection-r7", "Origin":URL}


async def verify(roots):
    with ExitStack() as stack:
        def temp(base):
            return Path(stack.enter_context(tempfile.TemporaryDirectory(dir=base, prefix="r7-owner-"))).resolve()

        home, history, kits = [temp(base) for base in (roots or [None] * 3)]
        source = home / "local"
        source.mkdir()
        os.environ.update(HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home),
                          HOMESERVER_DATA_DIR=str(source))
        from app.runtime import app
        from app.security import OWNER_CONTROL_TOKEN
        from app.private_storage_api import _local
        from app.services.private_checkpoints import CheckpointJob
        from app.services.protection_r7 import OwnerWatch
        from app.services import private_incidents

        store = _local(initialize=True)
        store.save(operation="op1", record="r1", kind="turn", profile="private-profile",
                   actor="local_owner", generation=1, permission=1, prior=0,
                   data={"turn":"r1","text":"secret-marker"}, files={"a":b"file-marker"})
        job = CheckpointJob(history, kits, "local_owner", secrets.token_bytes(32), rehearsal=not roots)
        job.checkpoint(store, source=source, initialize=True, clock=lambda: int(time.time())-400)
        worker = OwnerWatch(job, store, source=source)
        expected = store.snapshot(now=int(time.time()))[0]
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1",3123))
        status = {"action":"status"}
        async with httpx.AsyncClient(transport=transport, base_url=URL, trust_env=False) as client:
            async def send(body, code=200):
                response = await client.post(API, headers=HEADERS, json=body)
                assert response.status_code == code, response.status_code
                for token in ("secret-marker","file-marker","local_owner",str(source),str(history),str(kits)):
                    assert token not in response.text
                return response.json()

            await send(status,401)
            (await client.post("/__owner/session",headers={"X-HomeServer-Owner":OWNER_CONTROL_TOKEN})).raise_for_status()
            assert (await send(status))["worker"] == "unavailable"
            done = Event()
            stop = Event()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(worker.watch, stop=stop, report=lambda _:done.set())
                try:
                    assert done.wait(15)
                    states = [e["state"] for e in private_incidents.owner_history()]
                    assert states == (["attention","verified"] if roots else [])
                    for action in ("verify","preview","backup"):
                        view = await send(status)
                        assert view["worker"] == "ready" and view["state"] == "unprotected"
                        ticket = view["ticket"]
                        done.clear()
                        command = {"action":action, "ticket":ticket}
                        await send(command,202)
                        await send(command,409)
                        assert done.wait(15)
                        checked = await send(status)
                        assert checked["completed"] == ticket and not checked["zero_loss_certified"]
                        if action == "preview":
                            assert checked["preview"]["unchanged"] == 1
                finally:
                    stop.set()
                    future.result(timeout=10)
            closed = await send(status)
            assert closed["worker"] == "unavailable" and closed["ticket"] is None
        assert expected == store.snapshot(now=int(time.time()))[0] == job.review(now=int(time.time()))
        print("PASS local owner session, real watch loop, isolated recovery, ticket replay, no activation, shutdown")
        if roots:
            print("PASS three scratch volumes, interrupted coverage and verified recovery incident")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--volumes", nargs=3, type=Path, metavar=("STORE","HISTORY","KIT"))
    asyncio.run(verify(parser.parse_args().volumes))
