"""H1 disk inventory. Only the read-only probe touches a Windows provider."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from desktop import inventory  # noqa: E402
from desktop.storage_qualification import WINDOWS_QUERY, assess_storage, volume_root  # noqa: E402


def layout():
    rows = {"Disks": [], "Physical": []}
    for index, letter in enumerate("CDEF"):
        common = dict(UniqueId=f"SSD-{index}", Serial=f"DEV-{index}", Size=1000, Bus="NVMe", Status="Healthy")
        rows["Physical"].append(dict(common, CanPool=False, Operational=["OK"]))
        volume = dict(Id=f"volume{index}", Status="Healthy", Size=900, Free=600)
        part = dict(Paths=[volume_root(letter + ":")], Offline=False, ReadOnly=False, Volumes=[volume])
        rows["Disks"].append(dict(common, Number=index, Boot=index == 0, System=index == 0,
                                  ReadOnly=False, Offline=False, Space=None, Partitions=[part]))
    return rows


def mirror():
    rows = layout()
    drive = rows["Disks"][1]
    rows["Physical"].append(dict(rows["Physical"][1], UniqueId="SSD-4", Serial="DEV-4"))
    drive.update(Bus="Spaces", UniqueId="SPACE-01", Space={
        "Status": "Healthy", "Resiliency": "Mirror", "Copies": 2, "Members": ["SSD-1", "SSD-4"],
    })
    return rows


class StorageTests(unittest.TestCase):
    def survey(self, rows, data="D:/HomeServer/Data", backup="E:", keys=("F:",)):
        original = deepcopy(rows)
        result = assess_storage(rows, data, backup_volume=backup, recovery_volumes=keys)
        self.assertEqual(rows, original)
        self.assertEqual(result["protection"], "unprotected")
        for field in ("qualified", "automatic_failover", "zero_loss_verified"):
            self.assertIs(result[field], False)
        self.assertEqual(result["placement_candidate"], not result["blockers"])
        return result

    def test_independent_candidates_never_certify_durability(self):
        for rows in (layout(), mirror()):
            result = self.survey(rows)
            self.assertTrue(result["placement_candidate"], result["blockers"])
            self.assertEqual(result["data"]["free_bytes"], 600)
            self.assertIn("write_durability", result["outstanding"])
            self.assertIn("independent_restore", result["outstanding"])
            self.assertIn("owner_key_rehearsal", result["outstanding"])

    def test_unknown_or_partial_inventory(self):
        for data in (None, {}, {"Disks": None}, {"Disks": [], "Physical": []}):
            self.assertFalse(self.survey(data)["placement_candidate"])
        for path in ("", "D:relative", "Z:/missing", "//network/share/folder", "D:/abc/../file"):
            self.assertIn("data_unmapped_volume", self.survey(layout(), data=path)["blockers"])

    def test_single_laptop_and_local_archive(self):
        rows = layout()
        rows["Disks"], rows["Physical"] = rows["Disks"][:1], rows["Physical"][:1]
        result = self.survey(rows, data="C:/data", backup=None, keys=())
        self.assertEqual(result["blockers"], ["independent_backup_missing", "owner_kit_location_unknown"])
        self.assertFalse(result["poolable_candidates"])

    def test_distinct_partitions_and_drive_letters_are_not_independent(self):
        rows = layout()
        rows["Disks"][1]["Partitions"].extend(rows["Disks"].pop(2)["Partitions"])
        self.assertIn("backup_shares_data_disk", self.survey(rows)["blockers"])
        rows = layout()
        rows["Disks"][1]["Partitions"][0]["Paths"].append("e:/")
        self.assertIn("backup_ambiguous_mount", self.survey(rows)["blockers"])

    def test_nested_mount_has_path_boundaries(self):
        rows = layout()
        rows["Disks"][2]["Partitions"][0]["Paths"].append("D:/store")
        self.assertIn("backup_shares_data_disk", self.survey(rows, data="d:/Store/data")["blockers"])
        self.assertTrue(self.survey(rows, data="D:/storehouse/data")["placement_candidate"])

    def test_kit_on_only_the_live_boot_or_backup_device(self):
        for keys in (("C:",), ("D:",), ("E:",), ("D:", "D:"), ("C:", "D:", "E:")):
            self.assertIn("owner_kit_requires_separate_storage", self.survey(layout(), keys=keys)["blockers"])
        self.assertTrue(self.survey(layout(), keys=("D:", "F:"))["placement_candidate"])
        self.assertIn("owner_kit_0_unmapped_volume", self.survey(layout(), keys=("Z:",))["blockers"])

    def test_unknown_or_reused_identity_and_unhealthy_bus(self):
        for changes in ({"Serial": " DEV 1 "}, {"UniqueId": "ssd_1"}, {"UniqueId": "0000-0000"},
                        {"Serial": None}, {"UniqueId": "Unknown"}, {"Bus": "USB"}, {"Bus": "RAID"},
                        {"Bus": "Virtual"}, {"Status": "Warning"}, {"Operational": ["Lost Communication"]},
                        {"Size": 0}):
            with self.subTest(changes=changes):
                rows = layout()
                rows["Physical"][2].update(changes)
                self.assertFalse(self.survey(rows)["placement_candidate"])

    def test_boot_dependencies_and_separate_pool_candidates(self):
        rows = layout()
        for i in (4, 5):
            rows["Physical"].append(dict(rows["Physical"][0], CanPool=True, UniqueId=f"SSD-{i}", Serial=f"DEV-{i}"))
        rows["Physical"][0]["CanPool"] = True
        rows["Physical"][1]["CanPool"] = True
        result = self.survey(rows)
        self.assertEqual(result["poolable_candidates"], ["SSD-4", "SSD-5"])
        self.assertTrue(result["two_poolable_data_drives"])
        rows["Disks"][0]["Boot"] = False
        result = self.survey(rows)
        self.assertIn("unknown_boot_dependencies", result["blockers"])
        self.assertEqual(result["poolable_candidates"], [])

    def test_conflicting_volume_or_boot_evidence(self):
        rows = layout()
        rows["Disks"][2]["Partitions"][0]["Volumes"][0]["Id"] = "volume1"
        self.assertIn("data_volume_unavailable", self.survey(rows)["blockers"])
        for changes in ({"Number": 1}, {"Bus": "Virtual"}, {"Serial": None}, {"Boot": None}):
            rows = layout()
            rows["Disks"][0].update(changes)
            self.assertFalse(self.survey(rows)["placement_candidate"])

    def test_degraded_mirrors_and_shared_members(self):
        for changes in ({"Copies": 1}, {"Resiliency": "Simple"}, {"Status": "Degraded"},
                        {"Members": ["SSD-1"]}, {"Members": ["SSD-1", "ssd 1"]},
                        {"Members": ["SSD-1", "SSD-0"]}, {"Members": ["SSD-1", "SSD-2"]},
                        {"Members": ["SSD-1", "missing"]}, {"Members": []}):
            with self.subTest(changes=changes):
                rows = mirror()
                rows["Disks"][1]["Space"].update(changes)
                self.assertFalse(self.survey(rows)["placement_candidate"])

    def test_device_and_volume_ambiguity(self):
        for section, changes in (("disk", {"Offline": True}), ("disk", {"ReadOnly": True}),
                                 ("disk", {"Serial": "new-device"}), ("partition", {"Volumes": []}),
                                 ("partition", {"Offline": True}), ("volume", {"Free": 0}),
                                 ("volume", {"Free": -1}), ("volume", {"Status": "Warning"})):
            rows = layout()
            disk = rows["Disks"][1]
            part = disk["Partitions"][0]
            {"disk": disk, "partition": part, "volume": part["Volumes"][0]}[section].update(changes)
            self.assertFalse(self.survey(rows)["placement_candidate"])

    def test_only_volume_letters_and_read_only_provider_calls(self):
        self.assertEqual(volume_root("e:/"), "E:\\")
        for bad in ("E", "E:/private", "//share/data", "F:; command", "E:/../", "device.dat"):
            self.assertRaises(ValueError, volume_root, bad)
        commands = set(re.findall(r"\b[A-Za-z]+-[A-Za-z]+", WINDOWS_QUERY))
        self.assertEqual(commands, {
            "Get-PhysicalDisk", "Get-Disk", "Get-VirtualDisk", "Get-Partition", "Get-Volume",
            "Get-CimInstance", "Get-CimAssociatedInstance", "Select-Object", "ConvertTo-Json",
            "Where-Object", "ForEach-Object", "Get-StorageAdvancedProperty",
        })

    def test_qualification_is_offline_only_and_never_reads_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            data = home / ".homeserver"
            security = data / "security"
            security.mkdir(parents=True)
            secret = security / "owner-bootstrap.dat"
            secret.write_text("synthetic-secret")
            kwargs = dict(platform_name="nt", home=home, local_app_data=home, environ={})
            with patch.object(inventory, "_windows_disks", return_value=None) as scan:
                fast = inventory.inspect_installation(details=False, **kwargs)
                scan.assert_not_called()
                with patch.object(Path, "open", side_effect=AssertionError("unexpected file access")):
                    report = inventory.inspect_installation(details=True, **kwargs)
                scan.assert_called_once()
            self.assertEqual(report["decision"], fast["decision"])
            self.assertEqual(report["decision"], "select")
            self.assertNotIn("synthetic-secret", json.dumps(report))
            self.assertEqual(report["storage"]["blockers"], ["disk_inventory_unavailable"])
            self.assertEqual(secret.read_text(), "synthetic-secret")

    def test_offline_timeout_never_confirms_storage(self):
        # An unavailable probe may delay only an explicit report. Never infer
        # protection or fall back to drive letters when the provider stalls.
        self.assertLessEqual(inventory.OFFLINE_DISK_TIMEOUT_SECONDS, 120)
        if os.name == "nt":
            timeout = inventory.subprocess.TimeoutExpired("inventory", inventory.OFFLINE_DISK_TIMEOUT_SECONDS)
            with patch.object(inventory.subprocess, "run", side_effect=timeout) as query:
                self.assertIsNone(inventory._windows_disks())
                self.assertEqual(query.call_args.kwargs["timeout"], inventory.OFFLINE_DISK_TIMEOUT_SECONDS)
        self.assertFalse(assess_storage(None, None)["qualified"])

    def test_platform_probe(self):
        if os.name == "nt":
            result = inventory._windows_disks()
            if os.environ.get("GITHUB_ACTIONS") == "true":
                self.assertTrue(result and result["Disks"] and result["Physical"], "No provider evidence")
            if result:
                print(f"Windows evidence: {len(result['Disks'])} logical and {len(result['Physical'])} physical entries")
            self.assertFalse(assess_storage(result, None)["qualified"])
        else:
            with patch.object(inventory.subprocess, "run", side_effect=AssertionError("unexpected shell call")):
                self.assertIsNone(inventory._windows_disks())


if __name__ == "__main__":
    unittest.main(verbosity=2)
