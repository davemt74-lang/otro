"""Pinned, CPU-only GNM installs. No pip, PATH lookup, setup hooks or remote scripts."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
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


def _copy(stream, target, size, check):
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with target.open("xb") as out:
        while size:
            check()
            blob = stream.read(min(MIB,size))
            require(blob, "incomplete_download")
            size -= len(blob)
            digest.update(blob)
            out.write(blob)
        require(not stream.read(1), "oversize")
        out.flush()
        os.fsync(out.fileno())
    return digest.hexdigest()


def _fetch(row, dest, check):
    req = urllib.request.Request(_url(row["origin"]), headers={"Accept-Encoding":"identity"})
    with urllib.request.build_opener(_Redirect()).open(req,timeout=30) as response:
        _url(response.geturl())
        require(response.status == 200, "download_failed")
        return _copy(response, dest, row["bytes"], check)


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


def _sha(path):
    storage._safe(path, directory=False)
    with path.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()


def fingerprint(root, check):
    storage._safe(root,directory=True)
    tree = {}
    for base, dirs, files in os.walk(root, onerror=lambda exc: (_ for _ in ()).throw(exc)):
        check()
        for name in dirs:
            storage._safe(Path(base)/name, directory=True)
        for name in files:
            f = Path(base)/name
            tree[f.relative_to(root).as_posix()] = _sha(f)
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
        require(_fetch(row,path,check)==row["sha256"], "wrong_checksum")
        _unpack(path,root,row,check)
        path.unlink(missing_ok=True)
        done += row["bytes"]
        progress(done)
    restore_io.sync_dir(root)
    return fingerprint(root,check)


def run(root, pack, task, payload, check):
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
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
        env = {k:os.environ[k] for k in ("SYSTEMROOT","WINDIR") if k in os.environ}
        env.update(USERPROFILE=tmp, HOME=tmp, LOCALAPPDATA=tmp, TEMP=tmp, TMP=tmp, APPDATA=tmp,
                   PATH=str(binary.parent), OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1",
                   MKL_NUM_THREADS="1", HF_HUB_OFFLINE="1", CUDA_VISIBLE_DEVICES="-1")
        deadline = time.monotonic() + _TIMEOUT
        with subprocess.Popen([str(binary),"-I","-B","-S",str(program)], cwd=tmp, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)) as process:
            # On Windows communicate() writes stdin synchronously. A worker
            # stalled before reading a photo must still be interruptible.
            reply=[]
            def exchange():
                try:
                    reply.append(process.communicate(request)[0])
                except (OSError,ValueError):
                    pass
            thread=threading.Thread(target=exchange,daemon=True,name="gnm-local-io")
            thread.start()
            try:
                while thread.is_alive():
                    check()
                    require(time.monotonic()<deadline,"worker_timeout")
                    thread.join(.25)
                require(reply and len(reply[0])<=MIB,"offline_sample_failed")
                raw=reply[0]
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
                thread.join(5)
    result = json.loads(raw)
    require(result.get("ok") is True and result.get("pack")==pack and result.get("task")==task
            and type(result.get("result")) is dict, "offline_sample_failed")
    return result["result"]
