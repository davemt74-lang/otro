"""Read-only gateway regressions using real bench parsers and byte transports."""
import copy
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools/connected-devices"))
from client_v1 import DeviceError
from diagnostics_v1 import AudioReader, ScreenReader, DiagnosticsBridge, BoardUnavailable, audio
from serial_simulator_v1 import SerialSimulator


class Cloud:
    def __init__(self):
        self.allowed = True
        self.events = []
        self.opens = self.polls = self.policies = 0
        self.fail_event = False

    def require_reporting(self):
        self.policies += 1
        if not self.allowed:
            raise DeviceError("PERMISSION_DENIED")

    def event(self, kind, payload):
        if self.fail_event:
            raise DeviceError("OUTCOME_UNKNOWN")
        self.events.append((kind, copy.deepcopy(payload)))

    def open(self):
        self.opens += 1

    def poll_acknowledgements(self):
        self.polls += 1


class Diagnostics(unittest.TestCase):
    profiles = ("audio-starter-v1", "screen-camera-starter-v1")

    def setup_bridge(self, profile, *, simulated=False):
        cloud = Cloud()
        transports = []
        sources = []

        def factory():
            serial = SerialSimulator(profile)
            transports.append(serial)
            cls = AudioReader if profile == self.profiles[0] else ScreenReader
            source = cls("COM7", transport_factory=lambda *_a, **_k: serial,
                         simulated=simulated, timeout=.2)
            sources.append(source)
            return source
        bridge = DiagnosticsBridge(cloud, factory)
        self.addCleanup(bridge.stop)
        return bridge, cloud, transports, sources

    def test_both_actual_parsers_project_only_driver_readiness(self):
        for profile in self.profiles:
            with self.subTest(profile=profile):
                bridge, cloud, transports, _ = self.setup_bridge(profile)
                bridge.connect()
                self.assertEqual(bridge.latest["source"], "usb_driver")
                self.assertEqual(bridge.latest["board_link"], "connected")
                self.assertEqual(bridge.latest["components"]["power"], {"state": "unknown"})
                self.assertTrue(all("measurements" not in p for p in bridge.latest["components"].values()))
                self.assertEqual(bridge.latest["components"]["speaker"]["state"], "ready")
                self.assertGreaterEqual(cloud.policies, 3)
                bridge.stop()
                self.assertTrue(transports[0].closed)
                self.assertEqual([v.lower() for v in transports[0].requests], ["hello", "status"])

    def test_driver_fault_and_recovery_are_live_reports(self):
        for profile, flag in zip(self.profiles, ("dac", "audio")):
            with self.subTest(profile=profile):
                bridge, _, transports, _ = self.setup_bridge(profile)
                bridge.connect()
                transports[0].fault = flag
                self.assertIn(bridge.tick()["components"]["speaker"]["state"], ("error", "unavailable"))
                transports[0].fault = None
                self.assertEqual(bridge.tick()["components"]["speaker"]["state"], "ready")

    def test_disconnect_clears_components_without_reopening_or_mutating(self):
        for profile in self.profiles:
            with self.subTest(profile=profile):
                missing, _, missing_transports, _ = self.setup_bridge(profile)
                original = missing.factory

                def absent_port():
                    raise OSError("port is absent")

                def absent_source():
                    source = original()
                    if isinstance(source, AudioReader):
                        source.factory = lambda *_a, **_k: absent_port()
                    else:
                        source.bench.factory = lambda *_a, **_k: absent_port()
                    return source
                missing.factory = absent_source
                missing.connect()
                self.assertEqual(missing.latest["board_link"], "disconnected")
                self.assertEqual(missing_transports[0].requests, [])
                bridge, _, transports, _ = self.setup_bridge(profile)
                bridge.connect()
                transports[0].disconnected = True
                report = bridge.tick()
                self.assertEqual(report["board_link"], "disconnected")
                self.assertEqual(report["components"]["controller"]["state"], "unavailable")
                self.assertFalse(any(p["state"] == "ready" for p in report["components"].values()))
                before = transports[0].requests.copy()
                bridge.tick()
                self.assertEqual(transports[0].requests, before)
                self.assertEqual(len(transports), 1)

    def test_reboot_fences_both_board_sessions(self):
        for profile in self.profiles:
            with self.subTest(profile=profile):
                bridge, _, transports, _ = self.setup_bridge(profile)
                bridge.connect()
                transports[0].boot = "e" * 32
                self.assertEqual(bridge.tick()["board_link"], "disconnected")
                self.assertTrue(transports[0].closed)
                self.assertEqual([r.lower() for r in transports[0].requests].count("hello"), 1)

    def test_audio_identity_change_is_not_the_same_purchased_kit(self):
        bridge, _, transports, _ = self.setup_bridge(self.profiles[0])
        bridge.connect()
        transports[0].identity = "audio-" + "f" * 32
        self.assertEqual(bridge.tick()["board_link"], "disconnected")

    def test_explicit_reconnect_opens_fresh_cloud_and_local_sessions(self):
        for profile in self.profiles:
            with self.subTest(profile=profile):
                bridge, cloud, transports, _ = self.setup_bridge(profile)
                bridge.connect()
                bridge.reconnect()
                self.assertTrue(transports[0].closed)
                self.assertEqual(cloud.opens, 1)
                self.assertEqual(len(transports), 2)
                self.assertEqual(bridge.latest["board_link"], "connected")

    def test_simulation_never_claims_a_physical_usb_link(self):
        for profile in self.profiles:
            with self.subTest(profile=profile):
                bridge, _, _, _ = self.setup_bridge(profile, simulated=True)
                bridge.connect()
                self.assertEqual(bridge.latest["source"], "simulation")
                self.assertEqual(bridge.latest["board_link"], "unverified")

    def test_denied_policy_prevents_even_port_creation(self):
        bridge, cloud, transports, _ = self.setup_bridge(self.profiles[0])
        cloud.allowed = False
        with self.assertRaises(DeviceError):
            bridge.connect()
        self.assertEqual(transports, [])
        self.assertIsNone(bridge.latest)

    def test_withdrawal_during_status_blocks_publication_and_closes(self):
        for profile in self.profiles:
            with self.subTest(profile=profile):
                bridge, cloud, transports, sources = self.setup_bridge(profile)
                bridge.connect()
                original = sources[0].read

                def read():
                    value = original()
                    cloud.allowed = False
                    return value
                sources[0].read = read
                before = len(cloud.events)
                with self.assertRaises(DeviceError):
                    bridge.tick()
                self.assertEqual(len(cloud.events), before)
                self.assertIsNone(bridge.latest)
                self.assertTrue(transports[0].closed)

    def test_unknown_cloud_receipt_stops_and_clears(self):
        bridge, cloud, transports, _ = self.setup_bridge(self.profiles[0])
        bridge.connect()
        cloud.fail_event = True
        with self.assertRaises(DeviceError):
            bridge.tick()
        self.assertIsNone(bridge.latest)
        self.assertTrue(transports[0].closed)

    def test_stop_before_connect_cannot_open_a_port(self):
        bridge, _, transports, _ = self.setup_bridge(self.profiles[0])
        bridge.stop()
        with self.assertRaises(DeviceError):
            bridge.connect()
        self.assertEqual(transports, [])

    def test_stop_during_handshake_closes_late_port_without_status(self):
        bridge, cloud, transports, sources = self.setup_bridge(self.profiles[0])
        factory = bridge.factory

        def factory_stop():
            source = factory()
            original = source.open

            def opening():
                original()
                bridge.stop()
            source.open = opening
            return source
        bridge.factory = factory_stop
        with self.assertRaises(DeviceError):
            bridge.connect()
        self.assertEqual(transports[0].requests, ["hello"])
        self.assertTrue(transports[0].closed)
        self.assertEqual(cloud.events, [])

    def test_remote_ports_rejected_without_opening(self):
        for cls in (AudioReader, ScreenReader):
            for port in ("socket://host:23", "rfc2217://host", "COM0", "../device"):
                with self.subTest(reader=cls.__name__, port=port), self.assertRaises((ValueError, audio.BenchError)):
                    cls(port)

    def test_invalid_status_does_not_keep_a_previous_green_report(self):
        for profile in self.profiles:
            with self.subTest(profile=profile):
                bridge, _, transports, _ = self.setup_bridge(profile)
                bridge.connect()
                original = transports[0].write

                def invalid(data):
                    result = original(data)
                    transports[0].buffer = bytearray(b'{"invalid":true}\n')
                    return result
                transports[0].write = invalid
                self.assertEqual(bridge.tick()["board_link"], "disconnected")

    def test_stop_while_cloud_receipt_is_in_flight_never_restores_local_readings(self):
        bridge, cloud, transports, _ = self.setup_bridge(self.profiles[0])
        bridge.connect()
        cloud.poll_acknowledgements = bridge.stop
        with self.assertRaises(DeviceError):
            bridge.tick()
        self.assertIsNone(bridge.latest)
        self.assertTrue(transports[0].closed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
