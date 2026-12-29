"""Exercise the real bounded installer on a disposable Windows CI runner."""
from gnm_r7 import dispatch,request,wait,jobs,packs
import os
import time

if __name__=="__main__":
    assert os.name=="nt" and os.environ.get("GITHUB_ACTIONS")=="true"
    for pack in ("avatar","expression"):
        plan=packs.descriptor(pack)
        assert plan["supported"]
        print(pack,"pinned download",plan["download"],"installed",plan["installed"],flush=True)
        r=request(pack,"install")
        start=time.monotonic()
        assert dispatch(r)["state"]=="accepted"
        result=wait(900)
        assert result["state"]=="completed",result
        assert dispatch(r)["state"]=="completed"
        print(pack,"verified",result["bytes"],"bytes",round(time.monotonic()-start,2),"s",flush=True)
        p=request(pack,"preview",pose="bend")
        dispatch(p)
        v=wait(180)
        assert v["state"]=="completed",v
        view=jobs.decide("view",p["id"])
        assert len(view["points"])>100 and len(view["edges"])>100
        print("PASS offline Windows CPU",pack,len(view["points"]),len(view["edges"]),flush=True)
        dispatch(request(pack,"remove"))
        assert wait(120)["state"]=="completed"
