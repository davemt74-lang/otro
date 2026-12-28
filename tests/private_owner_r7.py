"""Owner-only HTTP and old-restore checks. Credentials and filenames are synthetic."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
API = "/api/v1/control/private-storage"
HEADERS = {"X-VP3-Local":"storage-r7"}
POSE = json.dumps({"format":"vp3.poses.1","keys":[{"name":"A", "pose":[0,0,0,0,0,0,1]*53,
                                                    "smooth":True,"ms":700}]},indent=2)


def save():
    return dict(action="save",kind="pose",record="pose1",operation="importA",prior=0,profile="person_a",
                permission=1,generation=1,level="local",data={"rig":"human_53","pose":"A","original":POSE})


def packaged(client, launch):
    def send(body):
        return client.post(API,headers=HEADERS,json=body).raise_for_status().json()
    if launch==1:
        assert send({"action":"initialize","level":"local"})["sequence"]==0
        assert send(save())["status"]=="saved_locally"
    result=send(save())
    assert result["revision"]==1 and result["sequence"]==1
    assert send(dict(action="read",record="pose1",profile="person_a"))["data"]["original"]==POSE
    assert send(save()|dict(operation="two",level="protected"))["status"]=="pending"
    assert send({"action":"status"})["sequence"]==1
    print(f"PASS packaged private store launch {launch}, one local revision, no silent downgrade")


async def verify():
    with tempfile.TemporaryDirectory(prefix="r7owner-") as tmp:
        home=Path(tmp).resolve()
        root=home/"data"
        os.environ.update(HOME=str(home),USERPROFILE=str(home),LOCALAPPDATA=str(home),
                          HOMESERVER_DATA_DIR=str(root))
        from app.database import initialize_database
        from app.services import backups
        from app.services.restore_runtime import apply_pending_restore_for_startup
        initialize_database()
        from app.runtime import app
        from app.security import OWNER_CONTROL_TOKEN
        from app.config import settings

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app,client=("127.0.0.1",8111)),
                                     base_url="http://127.0.0.1:4377",trust_env=False) as client:
            async def send(body,status=200,headers=None):
                reply=await client.post(API,headers=HEADERS|(headers or {}),json=body)
                assert reply.status_code==status,(status,reply.status_code,reply.text[:80])
                if status!=200:
                    assert "denied-private-data" not in reply.text
                return reply.json()
            status={"action":"status"}
            await send(status,401)
            (await client.post("/__owner/session",headers={"X-HomeServer-Owner":OWNER_CONTROL_TOKEN})).raise_for_status()
            await send(status,403,{"origin":"https://vp3.me"})
            await send(status,403,{"sec-fetch-site":"cross-site"})
            assert (await send(status))["level"]=="unconfigured"
            assert not (root/"private-r7").exists()
            await send(dict(action="initialize",level="protected"),409)
            await send(dict(action="initialize",level="local"))
            await send(dict(action="initialize",level="local"),409)
            original_key=(root/"security"/"private-storage-r7.key").read_bytes()
            await send(save()|dict(level="maximum"),202)
            assert (await send(status))["sequence"]==0
            receipt=await send(save())
            assert receipt["status"]=="saved_locally" and receipt==await send(save())
            await send(save()|dict(prior=1,operation="switch",data=save()["data"]|{"rig":"different"}),409)
            invalid=POSE.replace('"format":','"format":"ignored","format":')
            await send(save()|dict(prior=1,operation="invalid",data=save()["data"]|{"original":invalid}),409)
            await send(save()|{"data":save()["data"]|{"sample":"denied-private-data"}},409)
            await send(save()|dict(profile="other"),409)
            await send(save()|dict(generation=0),409)
            await send(save()|dict(operation="next"),409)
            await send(dict(action="read",record="pose1",profile="other"),409)
            fit=save()|dict(kind="fit",record="fit1",operation="fit",data={"fit":"f","mapping":"m","asset":"a","accepted":True})
            await send(fit)
            backup=backups.create_backup("old-copy")
            edited=POSE.replace('"A"', '"B"')
            new_receipt=await send(save()|dict(prior=1,operation="edit",data=save()["data"]|{"original":edited}))
            assert new_receipt["subject"]==receipt["subject"] and new_receipt["revision"]==2
            await send(fit|dict(prior=1,operation="remove",action="delete",data={}))
            with Path(backup["path"]).open("rb") as stream:
                backups.stage_restore(stream,backup["name"])
            assert apply_pending_restore_for_startup()["status"]=="applied"
            await send(dict(action="read",record="fit1",profile="person_a"),409)
            read=await send(dict(action="read",record="pose1",profile="person_a"))
            assert read["data"]["original"]==edited and read["receipt"]==new_receipt
            assert (await send(status))["sequence"]==4
            file=root/"security"/"private-storage-r7.key"
            assert file.read_bytes()==original_key
            file.rename(home/"withheld")
            await send(status,503)
            await send(dict(action="initialize",level="local"),409)
            assert not file.exists()
            (home/"withheld").rename(file)
            assert (await send(status))["sequence"]==4
    print("PASS owner scope, original poses, older restore, profile deletion, missing key and protected hold")


if __name__=="__main__":
    asyncio.run(verify())
