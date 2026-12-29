"""Offline Studio 01 experiment. Only pinned code and synthetic data are eligible.

Each fit/export runs in a fresh, capability-free mount, user and PID namespace.
The child has a kernel socket deny rule. Missing isolation means unsupported.
"""
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "tools/unsplat"
METHODS = ("simple", "refine", "hints")
LIMITS = {"seconds": 60, "paused": 30, "addressMiB": 3072, "fileMiB": 8, "frames": 24}
DEFAULT_PINS = TOOLS / "pins.json"
PROTOCOL = "studio04.synthetic.v1"


class Halt(ValueError):
    pass


def check(value, code="invalid_candidate"):
    if not value:
        raise Halt(code)


def encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def read(path, limit):
    st = path.lstat()
    check(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and 0 < st.st_size <= limit, "invalid_input")
    with path.open("rb") as src:
        data = src.read(limit+1)
    check(len(data) == st.st_size, "changed_input")
    return data


def _unique(items):
    result = dict(items)
    check(len(result) == len(items), "duplicate_key")
    return result


def parse(data):
    value = json.loads(data, object_pairs_hook=_unique)
    encode(value)
    return value


def capture(source, posed):
    """Rebuild the allowed manifest. Never copy directories or name a trial in the guest."""
    check(type(posed) is bool and not source.is_symlink() and source.is_dir(), "invalid_capture")
    manifest = parse(read(source / "capture.json", 65536))
    check(set(manifest) == {"K", "width", "height", "reference", "frames"}, "invalid_manifest")
    check((manifest["width"], manifest["height"]) == (960, 720), "unknown_lens")
    ref = manifest["reference"]
    check(set(ref) == {"points", "rgb"} and len(ref["points"]) == len(ref["rgb"]) == 4, "bad_reference")
    for array in [manifest["K"], ref["points"], ref["rgb"]]:
        check(all(vector(p, 2000) for p in array), "invalid_calibration")
    check(len(manifest["K"]) == 3 and 3 <= len(manifest["frames"]) <= LIMITS["frames"], "bad_capture_size")
    records = {}
    for index, frame in enumerate(manifest["frames"]):
        name = f"{index:03d}.png"
        check(frame["image"] == name and set(frame) == {"image", "pose"}, "invalid_frame")
        if not posed:
            del frame["pose"]
        else:
            check(len(frame["pose"]) == 4 and all(vector(row, 100, n=4) for row in frame["pose"]), "bad_pose")
        raw = read(source / name, 3_000_000)
        # Only native truecolor, non-interlaced, metadata-free fixture frames.
        check(raw[:8] == b"\x89PNG\r\n\x1a\n" and raw[8:16] == b"\0\0\0\rIHDR"
              and raw[16:29] == struct.pack(">IIBBBBB", 960, 720, 8, 2, 0, 0, 0), "invalid_png")
        pos = 33
        while raw[pos+4:pos+8] == b"IDAT":
            pos += 12+int.from_bytes(raw[pos:pos+4], "big")
        check(pos > 33 and raw[pos:] == b"\0\0\0\0IEND\xaeB\x60\x82", "extra_png_data")
        records[name] = raw
    records["capture.json"] = encode(manifest)
    return records


def fingerprint(records):
    return digest(encode({k: digest(v) for k, v in records.items()}))


def scalar(x, limit):
    return type(x) in (int, float) and -limit <= x <= limit


def vector(v, limit, n=3):
    return type(v) is list and len(v) == n and all(scalar(x, limit) for x in v)


def geometry(answer, count):
    """Allow only supported geometry, evidence and explicit unknowns. No app IDs or physics."""
    check(type(answer) is dict and {"poses", "objects", "shell", "unknown"} <= set(answer)
          <= {"poses", "objects", "shell", "unknown", "shellCenter"})
    check(type(answer["poses"]) is list and len(answer["poses"]) == count)
    for pose in answer["poses"]:
        check(pose is None or (len(pose) == 4 and all(vector(row, 100, 4) for row in pose)))
    shell = answer["shell"]
    check(type(shell) is list and len(shell) == 3 and all(
        x is None or scalar(x, 30) and x > 0 for x in shell))
    center = answer.get("shellCenter")
    check(center is None or vector(center, 30))
    fields = {"size", "center", "yaw"}
    boxes = []
    if vector(shell, 30) and vector(center, 30):
        check(shell[0]*shell[2] <= 300, "oversize_shell")
        for i, names in enumerate((("wallWest", "wallEast"), ("floor", "ceiling"), ("wallNorth", "wallSouth"))):
            for sign, name in zip((-1, 1), names):
                xyz, dims = list(center), list(shell)
                xyz[i] += sign*dims[i]/2
                dims[i] = .005  # Display surface only, never measured wall thickness.
                boxes.append(dict(id=name, center=xyz, size=dims, yaw=0))
    ids = set()
    check(type(answer["objects"]) is list and len(answer["objects"]) <= 32)
    for obj in answer["objects"]:
        check(type(obj) is dict and set(obj)-fields in ({"views", "id"}, {"views", "id", "parts"}))
        key = obj["id"]
        check(key in ("desk", "chair", "coffeeTable", "monitorLeft", "monitorRight",
                      "bookcase", "sofa", "floorPlant", "drawers", "lamp", "deskPlant", "keyboard")
              and key not in ids, "unrecognized_object")
        ids.add(key)
        views = obj["views"]
        check(type(views) is list and len(set(views)) == len(views) >= 2 and
              all(type(i) is int and 0 <= i < count and answer["poses"][i] is not None for i in views))
        parts = obj.get("parts", [obj])
        check(type(parts) is list and 0 < len(parts) <= 48)
        for part in [obj, *parts]:
            check(part is obj or set(part) == fields)
            check(vector(part["size"], 30) and min(part["size"]) > 0 and
                  vector(part["center"], 30) and scalar(part["yaw"], 360))
        boxes.extend(dict(id=key, **{k: part[k] for k in fields}) for part in parts)
    check(isinstance(answer["unknown"], list) and len(answer["unknown"]) <= 64
          and all(isinstance(x, str) and x.isprintable() and len(x) <= 100 and x not in ids
                  for x in answer["unknown"]))
    check(len(boxes) <= 256)
    return boxes


def _filter(dst):
    """Use the system libseccomp ABI. No shell, external processes or network helpers."""
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    ctx = ctypes.c_void_p(lib.seccomp_init(0x7fff0000))
    check(ctx.value, "no_filter")
    try:
        for name in ("socket", "socketpair", "connect", "bind", "listen", "accept", "accept4",
                     "ptrace", "mount", "setns", "unshare", "io_uring_setup", "process_vm_readv",
                     "process_vm_writev", "open_by_handle_at"):
            nr = lib.seccomp_syscall_resolve_name(name.encode())
            check(nr >= 0 and lib.seccomp_rule_add(ctx, 0x50000 | errno.EPERM, nr, 0) == 0, "no_filter")
        check(lib.seccomp_export_bpf(ctx, dst.fileno()) == 0, "no_filter")
        dst.seek(0)
    finally:
        lib.seccomp_release(ctx)


def _trusted(path, pins):
    name = str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)
    with path.open("rb") as fh:
        check(hashlib.file_digest(fh, "sha256").hexdigest() == pins.get(name), "unreviewed_runtime")


def _guest(stage, work, fd):
    check(sys.platform == "linux" and sys.version_info[:2] == (3, 12), "unsupported_host")
    pins = parse(read(DEFAULT_PINS, 4096))["files"]
    bwrap = Path("/usr/bin/bwrap")
    _trusted(bwrap, pins)
    bound = {p: p for p in ("/usr/lib", "/usr/lib64", "/etc/ld.so.cache")}
    args = [str(bwrap), "--unshare-user", "--unshare-ipc", "--unshare-pid", "--as-pid-1",
            "--uid", "65534", "--gid", "65534", "--cap-drop", "ALL", "--die-with-parent",
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--bind", str(work/"out"), "/output",
            "--chdir", "/tmp", "--seccomp", str(fd)]
    if stage in METHODS:
        runner, solver = TOOLS/"fit_worker.py", ROOT/"app/services/studio04_fit.py"
        for p in (runner, solver):
            _trusted(p, pins)
        base = Path(sys.base_prefix)
        deps = Path(sys.prefix)/"lib/python3.12/site-packages"
        for lib in ("cv2", "numpy", "numpy.libs", "opencv_python_headless.libs"):
            bound["/packages/"+lib] = str(deps/lib)
        bound.update({"/runtime": str(base), "/run.py": str(runner), "/solver.py": str(solver),
                      "/input": str(work/"in")})
        entry = ["/runtime/bin/python3.12", "-I", "-S", "-B", "/run.py", stage]
    else:
        check(stage == "blender", "unsupported_operation")
        executable = Path("/usr/bin/blender")
        for p in (executable, TOOLS/"build_scene.py", TOOLS/"export_edit_scene.py"):
            _trusted(p, pins)
            bound[str(p) if p == executable else "/"+p.name] = str(p)
        bound.update({"/etc/alternatives": "/etc/alternatives", "/usr/share/blender": "/usr/share/blender", "/boxes.json": str(work/"in/boxes.json")})
        entry = [str(executable), "--background", "--factory-startup", "-t", "1", "--offline-mode",
                 "--disable-autoexec", "--python-exit-code", "31", "--python", "/build_scene.py"]
    for target, original in bound.items():
        check(Path(original).exists(), "runtime_unavailable")
        args.extend(["--ro-bind", original, target])
    return ["/usr/bin/prlimit", "--cpu=60", "--core=0", "--as=3221225472", "--fsize=8388608",
            "--nofile=256", "--", *args, "--", *entry]


def restricted(stage, files, *, available=lambda: True, busy=lambda: False,
               progress=lambda state: None):
    """The caller holds a local slot, never a request or dispatch lock. No retained spool."""
    check(stage in (*METHODS, "blender"), "unsupported_operation")
    check(available() is True, "revoked")
    with tempfile.TemporaryDirectory(prefix="studio04-") as name, tempfile.TemporaryFile() as fd:
        work = Path(name)
        (work/"in").mkdir()
        (work/"out").mkdir()
        for key, value in files.items():
            check(re.fullmatch(r"capture\.json|\d{3}\.png" if stage != "blender" else r"boxes\.json", key))
            (work/"in"/key).write_bytes(value)
        _filter(fd)
        args = _guest(stage, work, fd.fileno())
        process = None
        start, paused, stop = time.monotonic(), 0, None
        env = dict(PATH="/usr/bin", HOME="/tmp", TMPDIR="/tmp", LC_ALL="C.UTF-8", OPENBLAS_NUM_THREADS="1",
                   OMP_NUM_THREADS="1", OPENCV_IO_ENABLE_OPENEXR="0", OPENCV_OPENCL_RUNTIME="disabled")
        try:
            while True:
                now = time.monotonic()
                check(available() is True, "revoked")
                wait = busy()
                if wait and stop is None:
                    if process:
                        os.killpg(process.pid, signal.SIGSTOP)
                    stop = now
                    progress("paused")
                elif not wait and stop is not None:
                    paused += now-stop
                    stop = None
                    if process:
                        os.killpg(process.pid, signal.SIGCONT)
                    progress("resumed")
                check(paused+(now-stop if stop is not None else 0) < LIMITS["paused"], "preempted")
                check(now-start-paused < LIMITS["seconds"] or stop is not None, "deadline")
                if not wait and process is None:
                    with (work/"diagnostic").open("wb") as trace:
                        process = subprocess.Popen(args, pass_fds=(fd.fileno(),), env=env, cwd=work,
                            stdin=subprocess.DEVNULL, stdout=trace, stderr=trace, start_new_session=True)
                    progress("running")
                if process and process.poll() is not None and not wait:
                    check(process.returncode == 0, "local_worker_unavailable")
                    break
                time.sleep(.025)
        finally:
            if process and process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
        check(available() is True, "revoked")
        expected = {"edit.glb", "shapes.json"} if stage == "blender" else {"answer.json"}
        check({p.name for p in (work/"out").iterdir()} == expected, "incomplete_output")
        return {p: read(work/"out"/p, 8*1024**2 if p.endswith(".glb") else 131072) for p in expected}
