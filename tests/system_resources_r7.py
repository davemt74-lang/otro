"""Read-only Windows counters, exercised on synthetic hosts without opening a drive."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path, PureWindowsPath
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.services import system_resources_r7 as resources

EMPTY = dict(available_bytes=None, commit_free_bytes=None, cpu_percent=None, disk_free_bytes=None)
DATA = PureWindowsPath(r"D:\local owner\private")


class NativePlatform(unittest.TestCase):
    def test_host_counters_on_a_disposable_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(resources, "settings", SimpleNamespace(data_dir=root)):
                report = resources.sample()
                if os.name == "nt":
                    self.assertIsInstance(report["available_bytes"], int)
                    self.assertIsInstance(report["commit_free_bytes"], int)
                    # A redirected Windows profile legitimately has no disk reading.
                    if report["disk_free_bytes"] is not None:
                        self.assertGreaterEqual(report["disk_free_bytes"], 0)
                    resources.settings.data_dir = root / "missing"
                    self.assertIsNone(resources.sample()["disk_free_bytes"])
                else:
                    self.assertEqual(report, EMPTY)
            self.assertEqual(list(root.iterdir()), [])


class Counters:
    group_count = 1
    times = (100, 200, 30)
    pages = (4096, 900, 450, 1100, 100)
    drive_type = 3
    space = (1234567, 987654321)

    def __init__(self):
        self.checked = []
        self.free_calls = 0

    def K32GetPerformanceInfo(self, info, size):
        row = info._obj
        assert size == row.size == (104 if ctypes.sizeof(ctypes.c_size_t) == 8 else 56)
        row.page_size, row.physical, row.available, row.limit, row.committed = self.pages
        return True

    def GetActiveProcessorGroupCount(self):
        return self.group_count

    def GetSystemTimes(self, idle, system, user):
        idle._obj.value, system._obj.value, user._obj.value = self.times
        return True

    def GetDriveTypeW(self, root):
        assert root == DATA.anchor
        return self.drive_type

    def GetFileAttributesW(self, path):
        self.checked.append(path)
        return 0x10

    def GetDiskFreeSpaceExW(self, path, available, total, unused):
        assert path == str(DATA) and unused is None
        self.free_calls += 1
        available._obj.value, total._obj.value = self.space
        return True


class ResourceTest(unittest.TestCase):
    def setUp(self):
        self.kernel = Counters()
        self.now = 15.0
        for mock in (patch.object(resources, "_kernel", return_value=self.kernel),
                     patch.object(resources, "settings", SimpleNamespace(data_dir=DATA)),
                     patch.object(resources, "_previous", None),
                     patch.object(resources, "time", SimpleNamespace(monotonic=lambda: self.now))):
            mock.start()
            self.addCleanup(mock.stop)

    def test_capacity_and_redaction(self):
        with (patch("subprocess.Popen", side_effect=AssertionError("shell")),
              patch("builtins.open", side_effect=AssertionError("file access"))):
            result = resources.sample()
        self.assertEqual(json.loads(json.dumps(result)), {
            "available_bytes": 450 * 4096, "commit_free_bytes": 1000 * 4096,
            "cpu_percent": None, "disk_free_bytes": 1234567,
        })
        self.assertEqual(self.kernel.checked, [str(p) for p in (*reversed(DATA.parents), DATA)])

    def test_empty_and_invalid_are_distinct(self):
        self.kernel.pages = (4096, 500, 0, 490, 490)
        self.kernel.space = (0, 200)
        self.assertEqual(resources.sample(), dict(available_bytes=0, commit_free_bytes=0,
                                                 cpu_percent=None, disk_free_bytes=0))
        self.kernel.pages = (4096, 500, 501, 490, 491)
        self.kernel.space = (201, 200)
        self.assertEqual(resources.sample(), EMPTY)
        self.kernel.pages = (4096, 900, 450, 490, 491)
        self.assertEqual(resources.sample(), EMPTY | {"available_bytes": 450 * 4096})
        for bad in (0, 12345, 2**40):
            self.kernel.pages = (bad, 900, 450, 490, 491)
            self.assertEqual(resources.sample(), EMPTY)

    def test_cpu_uses_kernel_inclusive_of_idle(self):
        def tick(dt, times):
            self.now += dt
            self.kernel.times = times
            return resources.sample()["cpu_percent"]

        self.assertIsNone(tick(0, (100, 200, 30)))
        self.assertIsNone(tick(0.02, (100, 200, 31)))
        self.assertEqual(tick(2, (150, 280, 50)), 50)
        self.assertEqual(tick(2, (160, 290, 50)), 0)
        self.assertEqual(tick(2, (160, 290, 55)), 100)
        self.assertIsNone(tick(2, (160, 290, 55)))
        self.assertIsNone(tick(2, (165, 291, 70)))
        self.assertIsNone(tick(2, (10, 90, 1)))
        self.assertIsNone(tick(21, (20, 180, 5)))
        self.assertIsNone(tick(-1, (25, 200, 5)))
        self.kernel.group_count = 2
        self.assertIsNone(tick(1, (30, 250, 10)))
        self.kernel.group_count = 1
        self.assertIsNone(tick(1, (35, 300, 15)))

    def test_windows_failures_are_unknown(self):
        with patch.object(resources, "_kernel", side_effect=OSError("private path")):
            self.assertEqual(resources.sample(), EMPTY)
        with patch.object(resources, "_kernel", return_value=None):
            self.assertEqual(resources.sample(), EMPTY)
        with (patch.object(self.kernel, "GetSystemTimes", return_value=False),
              patch.object(self.kernel, "GetDiskFreeSpaceExW", side_effect=OSError("secret")),
              patch.object(self.kernel, "K32GetPerformanceInfo", return_value=False)):
            self.assertEqual(resources.sample(), EMPTY)

    def test_native_worker_failure_releases_slot(self):
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("out of threads")):
            self.assertIsNone(resources.sample()["disk_free_bytes"])
        self.assertEqual(resources.sample()["disk_free_bytes"], 1234567)

    def test_never_follow_nonlocal_or_missing_data_root(self):
        for path in (r"relative\foo", r"\\filehost\store", r"\\?\D:\test", r"D:\a\..\b"):
            resources.settings.data_dir = PureWindowsPath(path)
            self.assertIsNone(resources.sample()["disk_free_bytes"])
        resources.settings.data_dir = DATA
        self.kernel.drive_type = 4
        self.assertIsNone(resources.sample()["disk_free_bytes"])
        self.assertEqual(self.kernel.checked, [])
        self.kernel.drive_type = 3
        for attrs in (-1, 0xFFFFFFFF, 0x410, 0x80):
            with patch.object(self.kernel, "GetFileAttributesW", side_effect=[0x10, attrs]) as check:
                self.assertIsNone(resources.sample()["disk_free_bytes"])
                self.assertEqual(check.call_count, 2)
        self.assertEqual(self.kernel.free_calls, 0)

    def test_stalled_driver_does_not_hold_up_other_counters_or_spawn_a_queue(self):
        started, release = threading.Event(), threading.Event()

        def stuck(kernel):
            started.set()
            release.wait(2)
            return 111

        with patch.object(resources, "_disk_free", side_effect=stuck) as probe:
            try:
                self.assertIsNone(resources.sample()["disk_free_bytes"])
                self.assertTrue(started.wait(1))
                for _ in range(5):
                    report = resources.sample()
                    self.assertIsNone(report["disk_free_bytes"])
                    self.assertEqual(report["available_bytes"], 450 * 4096)
                self.assertEqual(probe.call_count, 1)
            finally:
                release.set()
                self.assertTrue(resources._disk_busy.acquire(timeout=1))
                resources._disk_busy.release()
        self.assertEqual(resources.sample()["disk_free_bytes"], 1234567)


if __name__ == "__main__":
    unittest.main(verbosity=2)
