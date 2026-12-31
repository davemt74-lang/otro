"""H1 local disk evidence. No provisioning, secret reads or activation decisions.

Use Windows Storage associations, not drive letters, disk numbers or partition
GUIDs as evidence of the physical media behind a mount. Even a healthy mirror
cannot establish the durability of a particular write.
"""
from __future__ import annotations

import re
from collections import Counter
from pathlib import PureWindowsPath


# Keep the query static. Neither data paths nor CLI arguments enter PowerShell.
# Unknown driver, controller, enclosure or cache details remain unknown. A
# denied storage query never triggers elevation or a fallback to disk numbers.
WINDOWS_QUERY = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$parts = @(Get-Partition)
$volumes = @(Get-Volume)
$physical = @(Get-PhysicalDisk | ForEach-Object {
    $advanced = $null
    try { $advanced = Get-StorageAdvancedProperty -PhysicalDisk $_ -ErrorAction Stop } catch {}
    [PSCustomObject]@{
        UniqueId=$_.UniqueId; Serial=$_.SerialNumber; Model=$_.Model; Firmware=$_.FirmwareVersion
        Size=$_.Size; Bus=[string]$_.BusType; Status=[string]$_.HealthStatus
        Operational=@($_.OperationalStatus | ForEach-Object { [string]$_ })
        Location=$_.PhysicalLocation; Enclosure=$_.EnclosureNumber; Slot=$_.SlotNumber
        PowerProtected=$advanced.IsPowerProtected; WriteCache=$advanced.IsDeviceCacheEnabled; CanPool=$_.CanPool
    }
})
$spaces = @{}
foreach ($v in Get-VirtualDisk) {
    $members = @(Get-PhysicalDisk -VirtualDisk $v | ForEach-Object { $_.UniqueId })
    foreach ($mapped in Get-Disk -VirtualDisk $v) {
        $index = [string]$mapped.Number
        if ($spaces.ContainsKey($index)) { throw 'Ambiguous disk association' }
        $spaces[$index] = [PSCustomObject]@{
            Members=$members; Resiliency=$v.ResiliencySettingName; Copies=$v.NumberOfDataCopies
            Status=[string]$v.HealthStatus; UniqueId=$v.UniqueId
        }
    }
}
$hardware = @(Get-CimInstance Win32_DiskDrive -ErrorAction SilentlyContinue)
$drivers = @(Get-CimInstance Win32_PnPSignedDriver -Filter "DeviceClass='DISKDRIVE' OR DeviceClass='SCSIADAPTER' OR DeviceClass='HDC'" -ErrorAction SilentlyContinue)
$rows = @(foreach ($d in Get-Disk) {
    $device = @($hardware | Where-Object { $_.Index -eq $d.Number })
    $controllers = @()
    if ($device.Count -eq 1) {
        $controllers = @(foreach ($class in 'Win32_SCSIController','Win32_IDEController') {
            Get-CimAssociatedInstance -InputObject $device[0] -ResultClassName $class -ErrorAction SilentlyContinue |
                ForEach-Object { $_.PNPDeviceID }
        })
    }
    $ids = $controllers + @($device | ForEach-Object { $_.PNPDeviceID })
    $versions = @($drivers | Where-Object { $ids -contains $_.DeviceID } |
        Select-Object DeviceID,DriverName,DriverVersion,DriverProviderName)
    $mounted = @(foreach ($p in ($parts | Where-Object { $_.DiskNumber -eq $d.Number })) {
        $paths = @($p.AccessPaths)
        $volume = @($volumes | Where-Object { $paths -contains $_.Path })
        [PSCustomObject]@{
            Number=$p.PartitionNumber; Paths=$paths; ReadOnly=$p.IsReadOnly; Offline=$p.IsOffline
            Volumes=@($volume | ForEach-Object {
                [PSCustomObject]@{Id=$_.Path; Status=[string]$_.HealthStatus; Size=$_.Size; Free=$_.SizeRemaining}
            })
        }
    })
    [PSCustomObject]@{
        Number=$d.Number; UniqueId=$d.UniqueId; Serial=$d.SerialNumber; Bus=[string]$d.BusType
        Boot=$d.IsBoot; System=$d.IsSystem; Size=$d.Size; Status=[string]$d.HealthStatus
        Offline=$d.IsOffline; ReadOnly=$d.IsReadOnly; Controllers=$controllers; Drivers=$versions
        Partitions=$mounted; Paths=@($mounted | ForEach-Object { $_.Paths })
        Space=$spaces[[string]$d.Number]
    }
})
ConvertTo-Json -Compress -Depth 8 -InputObject @{Disks=$rows; Physical=$physical}
"""


def volume_root(value: str) -> str:
    """Accept only a local volume letter. Never request a path to a secret."""
    if not re.fullmatch(r"[A-Za-z]:[\\/]?", value):
        raise ValueError("Specify a Windows drive letter such as E:")
    return value[0].upper() + ":\\"


def _identity(value: object) -> str:
    if not isinstance(value, str):
        return ""
    normalized = re.sub(r"[^a-z0-9]", "", value.casefold())
    if normalized in {"na", "none", "unknown", "defaultstring", "unavailable", "tobefilledbyoem"}:
        return ""
    return "" if re.fullmatch(r"0+|f+", normalized) else normalized


def _mount(disks: list[dict], location: str | None) -> tuple[dict, dict]:
    """Choose the longest exact mount prefix, including folder mounts."""
    path = PureWindowsPath(location or "")
    if not re.fullmatch(r"[a-zA-Z]:", path.drive) or not path.is_absolute() or ".." in path.parts:
        raise ValueError("unmapped_volume")
    matches = []
    for disk in disks:
        for part in disk["Partitions"]:
            for root in part["Paths"]:
                if not root:
                    continue
                mount = PureWindowsPath(root)
                if mount.is_absolute() and path.is_relative_to(mount):
                    matches.append((len(mount.parts), disk, part))
    depth = max((row[0] for row in matches), default=0)
    mounted = [(d, p) for length, d, p in matches if length == depth]
    if len(mounted) != 1:
        raise ValueError("ambiguous_mount" if mounted else "unmapped_volume")
    return mounted[0]


def _physical_problems(drive: dict, ids: Counter, serials: Counter) -> list[str]:
    problems = []
    uid, serial = _identity(drive["UniqueId"]), _identity(drive["Serial"])
    if not uid or not serial or ids[uid] != 1 or serials[serial] != 1:
        problems.append("ambiguous_physical_identity")
    if drive["Bus"] == "USB":
        problems.append("usb_enclosure_requires_review")
    elif drive["Bus"] not in {"SATA", "ATA", "SAS", "NVMe"}:
        problems.append("unverified_bus")
    if drive["Status"] != "Healthy" or drive["Operational"] != ["OK"]:
        problems.append("unhealthy_member")
    if type(drive["Size"]) is not int or drive["Size"] <= 0:
        problems.append("unknown_capacity")
    return problems


def assess_storage(topology: dict | None, data_dir: str | None, *, backup_volume: str | None = None,
                   recovery_volumes: tuple[str, ...] = ()) -> dict:
    """Describe a proposed layout only. A proposal can never authorize failover.

    An owner may identify the volume of each recovery kit. Those declarations
    establish at most its placement. Only a later clean recovery can prove it.
    """
    report = {
        "protection": "unprotected", "qualified": False, "automatic_failover": False,
        "zero_loss_verified": False, "placement_candidate": False, "blockers": [],
        "outstanding": ["encrypted_versioned_backup", "independent_restore", "owner_key_rehearsal",
                        "controller_and_power_dependencies", "write_durability", "replacement_path",
                        "physical_failure_trials"],
    }
    if not topology:
        report["blockers"] = ["disk_inventory_unavailable"]
        return report
    try:
        disks, physical = topology["Disks"], topology["Physical"]
        ids = Counter(_identity(row["UniqueId"]) for row in physical)
        serials = Counter(_identity(row["Serial"]) for row in physical)
        by_id = {_identity(row["UniqueId"]): row for row in physical}
        issues = report["blockers"]

        def members(disk: dict) -> list[str]:
            space = disk["Space"]
            if disk["Bus"] in {"Spaces", "Storage Spaces"}:
                return [_identity(uid) for uid in space["Members"]] if space else []
            return [_identity(disk["UniqueId"])] if space is None else []

        # A repeated volume ID across partition records can represent a
        # spanned volume. Never infer its full extent from one mount point.
        volumes_by_id = Counter(_identity(v["Id"]) for d in disks for p in d["Partitions"] for v in p["Volumes"])
        disk_numbers = [d["Number"] for d in disks]
        if (len(set(disk_numbers)) != len(disks)
                or any(type(n) is not int or n < 0 for n in disk_numbers)):
            issues.append("ambiguous_disk_map")
        system = [d for d in disks if d["Boot"] is True or d["System"] is True]
        boot = {uid for d in system for uid in members(d)}
        if (not any(d["Boot"] is True for d in system) or not any(d["System"] is True for d in system)
                or any(type(d[k]) is not bool for d in disks for k in ("Boot", "System"))
                or any(not members(d) for d in system)
                or any(not uid or ids[uid] != 1 or _physical_problems(by_id[uid], ids, serials) for uid in boot)
                or any(d["Space"] or d["Bus"] != by_id[members(d)[0]]["Bus"]
                       or _identity(d["Serial"]) != _identity(by_id[members(d)[0]]["Serial"]) for d in system)):
            issues.append("unknown_boot_dependencies")
        report["boot_members"] = sorted(boot)
        in_use = boot | {uid for d in disks if d["Space"] or d["Partitions"] for uid in members(d)}
        report["poolable_candidates"] = [
            row["UniqueId"] for row in physical
            if not issues and row["CanPool"] is True and _identity(row["UniqueId"]) not in in_use
            and not _physical_problems(row, ids, serials)
        ]
        report["two_poolable_data_drives"] = len(report["poolable_candidates"]) >= 2

        def inspect(role: str, location: str | None) -> set[str]:
            try:
                disk, part = _mount(disks, location)
            except ValueError as error:
                issues.append(f"{role}_{error}")
                return set()
            found = members(disk)
            if not found or any(not uid or ids[uid] != 1 for uid in found) or len(set(found)) != len(found):
                issues.append(f"{role}_ambiguous_physical_identity")
                return set()
            if (disk["Status"] != "Healthy" or disk["Offline"] is not False or part["Offline"] is not False
                    or disk["ReadOnly"] is not False or part["ReadOnly"] is not False):
                issues.append(f"{role}_disk_unavailable")
            volumes = part["Volumes"]
            volume = volumes[0] if len(volumes) == 1 else {}
            free, size = volume.get("Free"), volume.get("Size")
            volume_id = _identity(volume.get("Id"))
            if (volume.get("Status") != "Healthy" or not volume_id or volumes_by_id[volume_id] != 1
                    or type(free) is not int
                    or type(size) is not int or not 0 < free <= size):
                issues.append(f"{role}_volume_unavailable")
            space = disk["Space"]
            if space is not None:
                if (space["Status"] != "Healthy" or space["Resiliency"] != "Mirror"
                        or type(space["Copies"]) is not int or not 2 <= space["Copies"] <= len(found)):
                    issues.append(f"{role}_mirror_unverified")
                if boot.intersection(found):
                    issues.append(f"{role}_mirror_uses_boot_disk")
            else:
                drive = by_id[found[0]]
                if (drive["Bus"] != disk["Bus"] or _identity(drive["Serial"]) != _identity(disk["Serial"])
                        or drive["Size"] != disk["Size"]):
                    issues.append(f"{role}_device_mismatch")
            for uid in found:
                issues.extend(f"{role}_{reason}" for reason in _physical_problems(by_id[uid], ids, serials))
            report[role] = {"members": sorted(found), "volume_id": volume.get("Id"),
                            "free_bytes": free, "mirror_reported": space is not None}
            return set(found)

        data = inspect("data", data_dir)
        # The built-in archive is below the data root. It is never counted
        # as an independent backup, even when redirected or on a mirror.
        if not backup_volume:
            issues.append("independent_backup_missing")
        backup = inspect("backup", volume_root(backup_volume)) if backup_volume else set()
        if data & backup:
            issues.append("backup_shares_data_disk")
        if backup & boot:
            issues.append("backup_uses_system_disk")
        copies = [inspect(f"owner_kit_{i}", volume_root(root)) for i, root in enumerate(recovery_volumes)]
        if not copies:
            issues.append("owner_kit_location_unknown")
        elif not any(copy and copy.isdisjoint(data | boot | backup) for copy in copies):
            issues.append("owner_kit_requires_separate_storage")
        report["blockers"] = sorted(set(issues))
        report["placement_candidate"] = not issues
    except (KeyError, TypeError, AttributeError, ValueError, IndexError):
        report["blockers"] = ["incomplete_disk_inventory"]
    return report
