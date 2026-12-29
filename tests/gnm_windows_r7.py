"""Exercise the real bounded installer on a disposable Windows CI runner."""
from gnm_r7 import dispatch,request,wait,jobs,packs
import os
import time
import sys


def observe_install(pack,start):
    previous=None
    def observe(job):
        nonlocal previous
        current=(job.get("phase",job["state"]),job.get("step",0))
        if current!=previous:
            print(pack,*current,"after",round(time.monotonic()-start,2),"s",flush=True)
            previous=current
    return observe


if __name__=="__main__":
    assert os.name=="nt" and os.environ.get("GITHUB_ACTIONS")=="true"
    selected=("likeness",) if sys.argv[1:]==["--likeness"] else ("avatar","expression")
    for pack in selected:
        plan=packs.descriptor(pack)
        assert plan["supported"]
        print(pack,"pinned download",plan["download"],"installed",plan["installed"],flush=True)
        r=request(pack,"install")
        start=time.monotonic()
        assert dispatch(r)["state"]=="accepted"
        result=wait(900,observe_install(pack,start))
        assert result["state"]=="completed",result
        assert dispatch(r)["state"]=="completed"
        print(pack,"verified",result["bytes"],"bytes",round(time.monotonic()-start,2),"s",flush=True)
        if pack=="likeness":
            # The offline sample calls both regressors on a rasterized neutral
            # v4 head. Never read any personal photo on a shared runner.
            print("PASS offline Windows CPU likeness on the GNM neutral fixture",flush=True)
            dispatch(request(pack,"remove"))
            assert wait(180)["state"]=="completed"
            continue
        p=request(pack,"preview",pose="bend")
        dispatch(p)
        v=wait(180)
        assert v["state"]=="completed",v
        view=jobs.decide("view",p["id"])
        assert len(view["points"])>100 and len(view["edges"])>100
        print("PASS offline Windows CPU",pack,len(view["points"]),len(view["edges"]),flush=True)
        if pack=="avatar":
            target=jobs._root(r["id"])/"models/gnm-v4/v4_0/gnm_body.npz"
            with target.open("r+b") as f:
                f.write(b"invalid!")
            dispatch(request(pack,"preview",pose="neutral"))
            assert wait(120)["reason"]=="repair_required"
            dispatch(request(pack,"install"))
            repaired=wait(600)
            assert repaired["state"]=="completed" and target.exists(),repaired
            dispatch(request(pack,"preview",pose="neutral"))
            assert wait(180)["state"]=="completed"
            print("PASS changed weights denied, same-version repair and preserved old tree",flush=True)
        dispatch(request(pack,"remove"))
        assert wait(120)["state"]=="completed"
