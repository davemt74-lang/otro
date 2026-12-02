"""Native distribution and failure boundaries of the exact Cloud client."""
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("kit_client", ROOT / "tools/connected-devices/client_v1.py")
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)


class NativeKitClient(unittest.TestCase):
    def test_vendored_files_match_reviewed_cloud_source(self):
        manifest = json.loads((ROOT / "tools/connected-devices/cloud-source.json").read_text())
        self.assertEqual(manifest["cloud_repository"], "davemt74-lang/software")
        self.assertRegex(manifest["cloud_source_commit"], r"^[a-f0-9]{40}$")
        for path, digest in manifest["files"].items():
            self.assertEqual(hashlib.sha256((ROOT / path).read_bytes()).hexdigest(), digest, path)
        contract = json.loads((ROOT / "contracts/connected-devices/v1.json").read_text())
        self.assertEqual(contract["protocol"], client.PROTOCOL)
        self.assertEqual(contract["max_control_bytes"], client.MAX_BYTES)
        self.assertEqual(set(contract["permissions"]), {"device.connect", "device.state.report",
            "announcement.receive", "announcement.acknowledge"})

    def test_endpoint_rejects_cleartext_credentials_query_and_fragment(self):
        for url in ["http://vp3.example/api/device-link-v1.php",
                    "https://a:b@vp3.example/api/device-link-v1.php",
                    "https://vp3.example/api/device-link-v1.php?token=secret",
                    "https://vp3.example/api/device-link-v1.php#secret",
                    "https://vp3.example/another-api.php"]:
            with self.assertRaises(client.DeviceError):
                client.DeviceClient(url)

    def test_git_windows_line_endings_preserve_canonical_file_digests(self):
        manifest = json.loads((ROOT / "tools/connected-devices/cloud-source.json").read_text())
        with tempfile.TemporaryDirectory(prefix="vp3-kit-checkout-") as temporary:
            base = Path(temporary)
            checkout = base / "checkout"
            checkout.mkdir()
            environment = dict(os.environ, GIT_INDEX_FILE=str(base / "index"))
            subprocess.run(["git", "read-tree", "HEAD"], cwd=ROOT, env=environment, check=True, capture_output=True)
            subprocess.run(["git", "-c", "core.autocrlf=true", "checkout-index",
                "--prefix=" + checkout.as_posix() + "/", "--", *manifest["files"]],
                cwd=ROOT, env=environment, check=True, capture_output=True)
            for path, digest in manifest["files"].items():
                self.assertEqual(hashlib.sha256((checkout / path).read_bytes()).hexdigest(), digest, path)

    def test_uncertain_safe_request_retries_exact_bytes_without_logging_secret(self):
        requests = []

        class Connection:
            calls = 0

            def __init__(self, *_args, **_kwargs):
                pass

            def request(self, method, path, body, headers):
                requests.append((method, path, body, headers.copy()))

            def getresponse(self):
                type(self).calls += 1
                if self.calls == 1:
                    raise http.client.RemoteDisconnected()
                return type("Response", (), {"status": 200, "read": lambda _, limit: b'{"ok":true}'})()

            def close(self):
                pass

        device = client.DeviceClient("https://vp3.example/api/device-link-v1.php")
        device._grant = {"credential": "vp3kit_private_bearer"}
        with patch.object(client.http.client, "HTTPSConnection", Connection):
            device._post("event", {"message": {"message_id": "stable-message-1234", "sequence": 1}}, attempts=3)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0], requests[1])
        self.assertNotIn("private_bearer", repr(device))

    def test_ambiguous_ack_never_advances_sequence(self):
        device = client.DeviceClient("https://vp3.example/api/device-link-v1.php")
        device._grant = {"device_id": "device-1234567890", "installation_id": "installation-1234", "policy_revision": 1}
        device._session = {"session_id": "session-123456789"}
        device._epoch, device._mono = time.time(), time.monotonic()
        with patch.object(device, "_post", return_value={"ok": True, "sequence": 1, "message_id": "wrong-message-id"}):
            with self.assertRaises(client.DeviceError) as error:
                device.event("device.heartbeat", {})
        self.assertEqual(error.exception.code, "OUTCOME_UNKNOWN")
        self.assertEqual(device._sequence, 1)

    def test_close_forgets_secrets_even_when_disconnect_is_unconfirmed(self):
        device = client.DeviceClient("https://vp3.example/api/device-link-v1.php")
        device._grant, device._session, device._verifier = {"credential": "secret"}, {"session_token": "secret"}, "secret"
        with patch.object(device, "event", side_effect=client.DeviceError("OUTCOME_UNKNOWN")):
            with self.assertRaises(client.DeviceError):
                device.close()
        self.assertEqual(device._grant, {})
        self.assertEqual(device._session, {})
        self.assertIsNone(device._verifier)

    def test_structured_response_duplicates_and_nonfinite_values_rejected(self):
        with self.assertRaises(client.DeviceError):
            json.loads('{"ok":true,"ok":false}', object_pairs_hook=client._object)
        for value in ["NaN", "Infinity", "-Infinity"]:
            with self.assertRaises(client.DeviceError):
                json.loads('{"value":' + value + '}', parse_constant=client._constant)


if __name__ == "__main__":
    unittest.main(verbosity=2)
