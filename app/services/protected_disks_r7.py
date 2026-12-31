"""Local disk evidence for R7. No provisioning, mount changes or remote configuration."""
from __future__ import annotations

import json
import os
from pathlib import Path

from . import private_store as storage


def _require(ok):
    if not ok:
        raise storage.Unavailable("independent_storage_unverified")


def _volume(path):
    """Check the actual volume at the path, even if the owner remaps drive letters."""
    _require(os.name == "nt")
    import ctypes
    kernel = ctypes.windll.kernel32
    mount = ctypes.create_unicode_buffer(32768)
    name = ctypes.create_unicode_buffer(256)
    _require(kernel.GetVolumePathNameW(str(path), mount, len(mount)))
    _require(kernel.GetDriveTypeW(mount.value) == 3)  # DRIVE_FIXED
    _require(kernel.GetVolumeNameForVolumeMountPointW(mount.value, name, len(name)))
    _require(name.value)
    return name.value.casefold()


def _inspect(topology, paths):
    """Use the inventory's exact physical mapping, including boot dependencies.

    Independent backup and recovery-kit placement remain separate release checks.
    A second path, partition, or even a reported mirror cannot count as two receipts.
    """
    from desktop.storage_qualification import assess_storage, _identity
    seen = set()
    result = []
    for i, path in enumerate(paths):
        report = assess_storage(topology, str(path))
        _require(not set(report["blockers"]) - {"independent_backup_missing", "owner_kit_location_unknown"})
        drive = report["data"]
        _require(not drive["mirror_reported"] and len(drive["members"]) == 1)
        uid = drive["members"][0]
        _require(uid not in seen and (not i or uid not in report["boot_members"]))
        seen.add(uid)
        disk, = [row for row in topology["Physical"] if _identity(row["UniqueId"]) == uid]
        # Unknown cache semantics must never qualify a member or its authority.
        _require(disk.get("PowerProtected") is True or disk.get("WriteCache") is False)
        volume = drive["volume_id"].casefold()
        _require(volume and _volume(path) == volume)
        identity = [uid, _identity(disk["Serial"]), disk["Size"], disk["Bus"], disk.get("Firmware")]
        result.append({"volume":volume, "device":storage._digest(storage._json(identity))})
    _require(len({p["volume"] for p in result}) == len(result))
    return result


def inspect(paths):
    from desktop.inventory import _windows_disks
    try:
        # A save cannot spend the offline inventory's two-minute budget.
        return _inspect(_windows_disks(timeout=7), paths)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, OSError) as exc:
        raise storage.Unavailable("disk_proof_unavailable") from exc


def bind(control, members):
    roots = [control, *members]
    _require(len(roots) == 3)
    locations = [storage._safe(p, directory=True) for p in roots]
    _require(len({location[0] for location in locations}) == 3)
    return inspect(roots)


def verify(control, state):
    paths = [Path(m["path"]) for m in state["members"]]
    _require(bind(control, paths) == [state["disk"], *(m["disk"] for m in state["members"])])


def check_mount(path, binding):
    _require(_volume(path) == binding["volume"])


def flush(member):
    root = Path(member["path"])
    path = storage._database(root)
    check_mount(root, member["disk"])
    _require(storage._safe(path, directory=False) == member["file_id"])
    # Only flush after the SQLite connection has committed and closed.
    with path.open("r+b", buffering=0) as stream:
        if os.name == "nt":
            # Compare the path resolved by Windows for this open handle.
            # An unresolvable or renamed handle is not a durable receipt.
            import ctypes
            import msvcrt
            name = ctypes.create_unicode_buffer(32768)
            handle = ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno()))
            size = ctypes.windll.kernel32.GetFinalPathNameByHandleW(handle, name, len(name), 0)
            _require(0 < size < len(name) and path.samefile(name.value))
        else:
            stat = os.fstat(stream.fileno())
            _require([stat.st_dev, stat.st_ino] == member["file_id"])
        os.fsync(stream.fileno())
    _require(storage._safe(path, directory=False) == member["file_id"])


def spare_binding(control, state, index, target):
    """The original failed drive need not be present. Never reuse it as the spare."""
    survivor = state["members"][1-index]
    authority, current, spare = bind(control, [Path(survivor["path"]), target])
    _require(authority == state["disk"] and current == survivor["disk"])
    _require(all(spare["device"] != m["disk"]["device"] for m in state["members"]))
    return spare


def verify_pair(first, second, key):
    """Offline evidence only. Never return content, unlock a writer or grant access."""
    store = storage.PrivateStore(first, "local_owner", key)
    views, ids = [], set()
    for path in (first, second):
        with storage._open(path) as db:
            raw = store._get(db, "committed-view")
            view = json.loads(raw)
            marker = json.loads(store._get(db, "member"))
            _require(view["owner"] == store.owner and view["rehearsal"] is False and
                     marker in [m["marker"] for m in view["members"]] and
                     marker["vault"] == view["vault"] and marker["id"] not in ids)
            ids.add(marker["id"])
            _require(json.loads(store._get(db, "cursor"))[:2] == [view["sequence"], view["head"]])
            for item in view["latest"].values():
                store._verified(db, item)
            views.append(raw)
    _require(views[0] == views[1])
    return dict(sequence=view["sequence"], head=view["head"], records=len(view["latest"]),
                activated=False, access_restored=False, zero_loss_certified=False)
