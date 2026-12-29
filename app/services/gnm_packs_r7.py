"""Pinned, CPU-only GNM installs. No pip, PATH lookup, setup hooks or remote scripts."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import queue
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import threading
import urllib.parse
import urllib.request
import zipfile

from . import component_packages as cp, private_store as storage, restore_io
from .workload_r7 import MIB
from scripts.check_vision_dependencies import catalog, CATALOG

VERSION = "3.0.0 / v4.0"
# Expanded byte counts measured from the original, SHA-pinned Windows archives.
_SIZES = dict(zip(
    "absl-py etils immutabledict jaxtyping numpy typeguard typing-extensions wadler-lindig importlib-resources ai-edge-litert flatbuffers protobuf ml-dtypes backports-strenum tqdm colorama opencv-python scipy pillow".split(),
    [482899,432042,12244,185045,47303687,61387,182767,60602,103956,53554386,
     99856,1750973,1830915,20196,233672,77669,132560085,107992270,14884777], strict=True))
_OPTIONS = {
    "avatar": (9, ("gnm_body","gnm_head","gnm_openxr_head")),
    "expression": (16, ("gnm_head","gnm_openxr_head","gnm_head_pca_to_openxr")),
    "likeness": (19, ("gnm_head","glr_head_large","gmr_head")),
}
_HOSTS = ("github.com","codeload.github.com","release-assets.githubusercontent.com",
          "objects.githubusercontent.com","files.pythonhosted.org","huggingface.co")
_SOURCE_SHA = "42b7f149c191358ca7953a3942091f83320c54cc85c29f465bae8da7a242b5ea"
_TIMEOUT = 180
# The large synthetic test loads two independent CPU models. Only completed,
# ordered stages buy additional time, and never beyond the absolute limit.
_LIKENESS_LIMIT = 600
_STEPS = ("fixture","detector","face","left","right","top","bottom","landmarks","regressor","identity")


class Blocked(ValueError):
    pass


def require(value, code="manifest_mismatch"):
    if not value:
        raise Blocked(code)


def descriptor(pack):
    data = catalog()
    groups = data["groups"]
    if pack == "refine":
        return dict(pack=pack, version=VERSION, supported=False, reason="jax_not_qualified")
    require(pack in _OPTIONS, "unknown_pack")
    count, models = _OPTIONS[pack]
    source = "https://codeload.github.com/google/GNM/zip/" + data["source_revision"]
    rows = [dict(groups["python"][0], kind="runtime", expanded=64461921),
            dict(kind="source", path="google.zip", origin=source, bytes=52939162,
                 expanded=1824607, sha256=_SOURCE_SHA)]
    by_path = {x["path"]:x for g in ("base","lite","predict") for x in groups[g]}
    # The complete lock has many notebook/server dependencies unnecessary in
    # this isolated -S process. No unreviewed transitive resolver is used.
    from scripts.check_vision_dependencies import _load
    lock = _load("windows-cpu.lock.json")
    for key, n in list(_SIZES.items())[:count]:
        row = by_path[lock[key]["path"]]
        rows.append(dict(row, kind="wheel", expanded=n))
    for key in models:
        rows.extend(dict(row, kind="model", expanded=row["bytes"]) for row in groups[key])
    require(all(x["sha256"] and x["bytes"] and x["expanded"] for x in rows))
    received = sum(x["bytes"] for x in rows)
    installed = sum(x["expanded"] for x in rows)
    revision = hashlib.sha256(storage._json(rows)).hexdigest()
    working = 512*MIB if pack == "likeness" else 128*MIB
    # Previous active and rollback generations remain in place. Free space
    # already excludes their bytes. Include a fresh copy and metadata margin.
    return dict(pack=pack, version=VERSION, revision=revision, rows=rows,
                supported=cp._native_windows_x64(), download=received, installed=installed,
                disk=received+installed+working+128*MIB, memory=(4096 if pack=="likeness" else 1024)*MIB,
                reason=None if cp._native_windows_x64() else "windows_x64_required")


def _url(url):
    p = urllib.parse.urlsplit(url)
    require(p.scheme == "https" and not p.username and not p.password and p.port in (None,443)
            and p.hostname and (p.hostname in _HOSTS or p.hostname.endswith(".xethub.hf.co")
                               or p.hostname.endswith(".hf.co")), "untrusted_source")
    return url


class _Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, _url(newurl))


def _copy(stream, target, size, check, received=None):
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    full_size = size
    with target.open("xb") as out:
        while size:
            check()
            blob = stream.read(min(MIB,size))
            require(blob, "incomplete_download")
            size -= len(blob)
            digest.update(blob)
            out.write(blob)
            if received:
                received(full_size-size)
        require(not stream.read(1), "oversize")
        out.flush()
        os.fsync(out.fileno())
    return digest.hexdigest()


def _fetch(row, dest, check, received):
    req = urllib.request.Request(_url(row["origin"]), headers={"Accept-Encoding":"identity"})
    with urllib.request.build_opener(_Redirect()).open(req,timeout=30) as response:
        _url(response.geturl())
        require(response.status == 200, "download_failed")
        return _copy(response, dest, row["bytes"], check, received)


def _unpack(path, folder, item, check):
    kind = item["kind"]
    if kind == "model":
        dest = folder / cp.safe_path(item["path"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        restore_io.move(path,dest)
        return
    names, remaining = set(), item["expanded"]

    def extract(name, length, stream):
        nonlocal remaining
        rel = cp.safe_path(name)
        require(rel.casefold() not in names and 0 <= length <= remaining and len(names)<25000, "archive_conflict")
        names.add(rel.casefold())
        remaining -= length
        with stream:
            _copy(stream, folder / rel, length, check)

    if kind == "runtime":
        with tarfile.open(path,"r:gz") as z:
            for info in z:
                if info.isdir():
                    continue
                require(info.isfile() and info.name.startswith("python/"),"runtime_entry")
                extract(info.name, info.size, z.extractfile(info))
        require("python/python.exe" in names and "python/license.txt" in names)
    else:
        with zipfile.ZipFile(path) as z:
            for part in z.infolist():
                if part.is_dir():
                    continue
                require(not stat.S_ISLNK(part.external_attr >> 16), "linked_archive")
                rel = cp.safe_path(part.filename)
                if kind == "source":
                    rel = rel.split("/",1)[1]
                    if rel != "LICENSE" and not (rel.startswith("gnm/") and rel.endswith(".py")
                                                 and not rel.endswith("_test.py")):
                        continue
                    rel = "source/" + rel
                else:
                    rel = "lib/" + rel
                extract(rel, part.file_size, z.open(part))
        require(any("license" in s for s in names),"missing_notice")
        if kind == "source":
            require(_sha(folder/"source/LICENSE") == catalog()["groups"]["gnm"][1]["sha256"])
    require(remaining==0, "archive_size")


def _sha(path, check=None):
    storage._safe(path, directory=False)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(MIB):
            if check:
                check()
            digest.update(chunk)
    return digest.hexdigest()


def fingerprint(root, check):
    storage._safe(root,directory=True)
    tree = {}
    for base, dirs, files in os.walk(root, onerror=lambda exc: (_ for _ in ()).throw(exc)):
        check()
        for name in dirs:
            storage._safe(Path(base)/name, directory=True)
        for name in files:
            f = Path(base)/name
            tree[f.relative_to(root).as_posix()] = _sha(f,check)
    require(tree and len(tree) <= 30000)
    return hashlib.sha256(storage._json(tree)).hexdigest()


def stage(root, plan, check, progress):
    require(plan["supported"],"windows_x64_required")
    storage._safe(root, directory=True)
    require(not any(root.iterdir()),"staging_occupied")
    done = 0
    for i,row in enumerate(plan["rows"]):
        check()
        path = root/f"download-{i}"
        received=lambda n: progress(done,received=done+n)
        require(_fetch(row,path,check,received)==row["sha256"], "wrong_checksum")
        _unpack(path,root,row,check)
        path.unlink(missing_ok=True)
        done += row["bytes"]
        progress(done)
    restore_io.sync_dir(root)
    progress(done,phase="inspecting")
    return fingerprint(root,check)


def _exchange(process, request, steps, events):
    # On Windows even writing stdin can block. Keep all pipe operations on
    # this interruptible worker thread. Never buffer arbitrary process output.
    result = None
    try:
        process.stdin.write(request)
        process.stdin.close()
        for index in range(len(steps)+1):
            line = process.stdout.readline(MIB+1)
            if not line or len(line)>MIB:
                return
            if line.startswith(b"@"):
                if index>=len(steps) or line.rstrip(b"\r\n")!=b"@"+steps[index].encode():
                    return
                events.put(index+1)
                continue
            if process.stdout.read(1):
                return
            process.wait()
            # Errors may stop at any step. A success needs every checkpoint.
            if process.returncode or index==len(steps):
                result = line
            break
    except (OSError, ValueError):
        pass
    finally:
        events.put(result)


def _monitor(events, steps, start, check, progress):
    hard_stop = start + (_LIKENESS_LIMIT if steps else _TIMEOUT)
    deadline = start + _TIMEOUT
    while True:
        check()
        remaining = deadline-time.monotonic()
        require(remaining>0,"worker_timeout")
        try:
            event = events.get(timeout=min(.25,remaining))
        except queue.Empty:
            continue
        now = time.monotonic()
        require(now<deadline,"worker_timeout")
        if type(event) is int:
            deadline = min(hard_stop,now+_TIMEOUT)
            if progress:
                progress(event,len(steps))
        else:
            require(event,"offline_sample_failed")
            return event


def _remove_workspace(path, identity):
    # Windows can briefly retain a sharing lock on a terminated process's
    # working directory. Retry only that private directory, never its parent.
    delays = (.025, .05, .1, .2, .4, .8, 1.0)
    for attempt in range(len(delays)+1):
        try:
            require(storage._safe(path, directory=True) == identity, "workspace_changed")
            shutil.rmtree(path)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == len(delays):
                raise Blocked("workspace_cleanup_failed") from exc
            time.sleep(delays[attempt])


@contextmanager
def _workspace(parent):
    path = Path(tempfile.mkdtemp(dir=parent))
    identity = storage._safe(path, directory=True)
    try:
        yield str(path)
    finally:
        _remove_workspace(path, identity)


def run(root, pack, task, payload, check, progress=None):
    """Run exactly the shipped worker. Never accept a script, command or path from the client."""
    require(task in {"verify","fit","preview"} and pack in _OPTIONS)
    request = json.dumps(dict(root=str(root),pack=pack,task=task,payload=payload),
                         allow_nan=False,separators=(",",":")).encode()
    require(len(request)<=6*MIB)
    binary = root/"python/python.exe"
    storage._safe(binary,directory=False)
    program = CATALOG/"gnm_worker.py"
    storage._safe(program,directory=False)
    check()
    with _workspace(root.parent) as tmp:
        env = {k:os.environ[k] for k in ("SYSTEMROOT","WINDIR") if k in os.environ}
        env.update(USERPROFILE=tmp, HOME=tmp, LOCALAPPDATA=tmp, TEMP=tmp, TMP=tmp, APPDATA=tmp,
                   PATH=str(binary.parent), OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1",
                   MKL_NUM_THREADS="1", HF_HUB_OFFLINE="1", CUDA_VISIBLE_DEVICES="-1")
        steps = _STEPS if pack=="likeness" and task=="verify" else ()
        command = [str(binary),"-I","-B","-S",str(program)]
        if steps:
            command.append("--install-progress")
        start = time.monotonic()
        with subprocess.Popen(command, cwd=tmp, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)) as process:
            events = queue.Queue(maxsize=len(steps)+1)
            thread=threading.Thread(target=_exchange,args=(process,request,steps,events),
                                    daemon=True,name="gnm-local-io")
            try:
                thread.start()
                raw=_monitor(events,steps,start,check,progress)
                check()
                if process.returncode and task=="verify":
                    import re
                    try:
                        info=json.loads(raw)
                        step=int(info["step"])
                        category=info["category"]
                        if 0<step<10000 and re.fullmatch("[A-Za-z]{1,40}", category):
                            raise Blocked(f"cpu_check_{step}_{category}")
                    except (KeyError, TypeError, json.JSONDecodeError):
                        pass
                    raise Blocked(f"offline_worker_exit_{process.returncode}")
                require(process.returncode==0,"offline_sample_failed")
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
                if thread.ident is not None:
                    thread.join(5)
                    require(not thread.is_alive(), "worker_stop_failed")
    result = json.loads(raw)
    require(result.get("ok") is True and result.get("pack")==pack and result.get("task")==task
            and type(result.get("result")) is dict, "offline_sample_failed")
    if steps:
        sample=result["result"]
        require(sample.get("cpu") is True and sample.get("synthetic") is True and
                sample.get("landmarks")==729 and sample.get("identity")==253,"offline_sample_failed")
    return result["result"]
