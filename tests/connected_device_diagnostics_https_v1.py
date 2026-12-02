"""Actual USB parser -> verified HTTPS -> canonical PHP/database acceptance.

CI checks out the exact Cloud commit recorded in cloud-source.json. Run with
VP3_CLOUD_SOURCE pointing at that checkout and PHP_BINARY set to PHP + PDO SQLite.
No hardware or live site is contacted; only disposable loopback test services.
"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
cloud_root = Path(os.environ["VP3_CLOUD_SOURCE"]).resolve()
manifest = json.loads((ROOT / "tools/connected-devices/cloud-source.json").read_text())
for name in manifest["files"]:
    assert (ROOT / name).read_bytes() == (cloud_root / name).read_bytes(), "Vendored Cloud file differs: " + name
if os.environ.get("CI"):
    pin = manifest["cloud_source_commit"]
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cloud_root, text=True).strip() == pin, "Cloud checkout differs from reviewed source"
sys.path.insert(0, str(ROOT / "tools/connected-devices"))
from diagnostics_v1 import AudioReader, ScreenReader, DiagnosticsBridge
from serial_simulator_v1 import SerialSimulator

spec = importlib.util.spec_from_file_location("cloud_https_acceptance", cloud_root / "tests/hardware_device_client_v1.py")
acceptance = importlib.util.module_from_spec(spec)
spec.loader.exec_module(acceptance)


class BridgeHTTPS(acceptance.ConnectedDeviceAcceptance):
    def test_physical_gateway_parser_reports_reconnect_and_revocation(self):
        client = self.physical_client()
        serials = []

        def source():
            serial = SerialSimulator("audio-starter-v1")
            serials.append(serial)
            # Test double on the actual local USB path, retaining physical
            # gateway kind. This is software evidence, never bench acceptance.
            return AudioReader("COM8", transport_factory=lambda _: serial, timeout=.2)
        bridge = DiagnosticsBridge(client, source)
        self.addCleanup(bridge.stop)
        bridge.connect()
        row = next(r for r in self.owner("list")["devices"] if r["id"] == client._grant["device_id"])
        self.assertEqual(row["report_source"], "usb_driver")
        self.assertEqual(row["board_link"], "connected")
        self.assertFalse(row["physical_verified"])
        serials[0].fault = "dac"
        acceptance.TLSRelay.fault = ("event", "discard")
        bridge.tick()
        row = next(r for r in self.owner("list")["devices"] if r["id"] == row["id"])
        self.assertEqual(next(p for p in row["components"] if p["id"] == "speaker")["state"], "error")
        self.owner("test", id=row["id"], request_id=acceptance.module._id(), agent_id=0, conversation_id=42)
        serials[0].disconnected = True
        bridge.tick()
        row = next(r for r in self.owner("list")["devices"] if r["id"] == row["id"])
        self.assertEqual(row["board_link"], "disconnected")
        self.assertEqual(row["connection_test"]["state"], "acknowledged")
        self.assertFalse(any(p["state"] == "ready" for p in row["components"]))
        old_session = client._session["session_id"]
        bridge.reconnect()
        self.assertNotEqual(client._session["session_id"], old_session)
        self.assertTrue(serials[0].closed)
        row = next(r for r in self.owner("list")["devices"] if r["id"] == row["id"])
        self.assertFalse(row["connection_test"]["current_session"])
        self.owner("revoke", id=row["id"], expected_revision=row["revision"])
        before = len(serials[1].requests)
        with self.assertRaises(acceptance.DeviceError):
            bridge.tick()
        self.assertIsNone(bridge.latest)
        self.assertTrue(serials[1].closed)
        self.assertEqual(len(serials[1].requests), before)
        self.assertTrue(all(set(s.requests) <= {"hello", "status"} for s in serials))

    def test_screen_simulator_uses_real_parser_and_real_cloud_withdrawal(self):
        client = self.paired("screen-camera-starter-v1")
        serial = SerialSimulator("screen-camera-starter-v1")
        serial.fault = "display"
        bridge = DiagnosticsBridge(client, lambda: ScreenReader("COM9",
            transport_factory=lambda *_a, **_k: serial, simulated=True, timeout=.2))
        self.addCleanup(bridge.stop)
        bridge.connect()
        row = next(r for r in self.owner("list")["devices"] if r["id"] == client._grant["device_id"])
        self.assertEqual(row["kind"], "simulated")
        self.assertEqual(row["report_source"], "simulation")
        self.assertEqual(next(p for p in row["components"] if p["id"] == "display")["state"], "unavailable")
        policy = row["permissions"]
        policy["device.state.report"] = False
        self.owner("permissions", id=row["id"], expected_revision=row["revision"], permissions=policy)
        with self.assertRaises(acceptance.DeviceError):
            bridge.tick()
        self.assertIsNone(bridge.latest)
        self.assertTrue(serial.closed)
        self.assertEqual(serial.requests, ["HELLO", "STATUS"])

    def test_screen_physical_gateway_preserves_driver_and_power_unknown_states(self):
        client = self.physical_client("screen-camera-starter-v1")
        serial = SerialSimulator("screen-camera-starter-v1")
        serial.fault = "camera"
        bridge = DiagnosticsBridge(client, lambda: ScreenReader("COM9",
            transport_factory=lambda *_a, **_k: serial, timeout=.2))
        self.addCleanup(bridge.stop)
        bridge.connect()
        row = next(r for r in self.owner("list")["devices"] if r["id"] == client._grant["device_id"])
        self.assertEqual(row["report_source"], "usb_driver")
        self.assertEqual(row["board_link"], "connected")
        components = {p["id"]: p for p in row["components"]}
        self.assertEqual(components["camera"]["state"], "unavailable")
        self.assertEqual(components["touch"]["state"], "ready")
        self.assertEqual(components["power"]["state"], "unknown")
        self.assertFalse(row["physical_verified"])
        self.owner("revoke", id=row["id"], expected_revision=row["revision"])


if __name__ == "__main__":
    suite = unittest.TestSuite(BridgeHTTPS(name) for name in (
        "test_physical_gateway_parser_reports_reconnect_and_revocation",
        "test_screen_simulator_uses_real_parser_and_real_cloud_withdrawal",
        "test_screen_physical_gateway_preserves_driver_and_power_unknown_states"))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful())
