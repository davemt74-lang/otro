"""Exercise the local phone diagnostic route with a disposable owner and an in-memory HTTPS transport."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sandbox = tempfile.TemporaryDirectory(prefix="phone-test-r7-")
home = Path(sandbox.name).resolve()
os.environ.update(HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home),
                  HOMESERVER_DATA_DIR=str(home / "isolated"))
from app import phone_diagnostics_r7 as api, security
from app.config import settings
from app.services import https_bridge_session as https, remote_identity

URL = "http://127.0.0.1:4377"
PATH = "/api/v1/control/phone-test-r7"
POLL = "https://vp3.me/api/homeserver-https-poll-v1300.php"
SIGNAL = "https://vp3.me/api/homeserver-phone-r7.php"
TOKEN = "fixture-only-" + "s" * 40
SID = "b" * 32
BOX = base64.b64encode(bytes(range(96))).decode()
PHONE = {"device": "d" * 32, "label": "Test phone", "revision": "f" * 64}
REQUEST = {"action": "open", "device": PHONE["device"], "revision": PHONE["revision"], "sid": SID, "box": BOX}
PROTECTED = dict(level="protected", state="verification_required", copies=2, required=2, pending_count=0,
                 save="saved_protected", repair=None)
LIMITS = dict(available_bytes=2048 << 20, commit_free_bytes=2048 << 20, disk_free_bytes=128 << 20)


def inventory():
    return {p.relative_to(settings.data_dir): (p.stat().st_mtime_ns, p.read_bytes())
            for p in settings.data_dir.rglob("*") if p.is_file()}


class PhoneDiagnostics(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=home))
        self.addCleanup(object.__setattr__, settings, "data_dir", settings.data_dir)
        object.__setattr__(settings, "data_dir", Path(directory))
        self.device = remote_identity.load_or_create_remote_identity()["device_id"]
        https.save_https_session(POLL, TOKEN)
        self.owner = security.OWNER_SESSION_TOKEN
        self.health = dict(status="ready", resources=LIMITS, storage=PROTECTED)
        self.app = FastAPI()
        self.app.include_router(api.router)
        self.app.state.system_health_r7 = SimpleNamespace(read=lambda: self.health)
        self.calls, self.options = [], []
        self.listing = dict(ok=True, home=self.device, devices=[PHONE])
        self.response = lambda: httpx.Response(200, json=self.listing)

        def forward(request):
            self.calls.append(request)
            return self.response()

        def client(**options):
            self.options.append(options)
            return httpx.AsyncClient(transport=httpx.MockTransport(forward), **options)

        self.enterContext(patch.object(api, "httpx", SimpleNamespace(AsyncClient=client)))

    async def send(self, expected, payload=None, *, overrides=None, address="127.0.0.1"):
        headers = {"origin": URL, "x-vp3-local": "protection-r7", "content-type": "application/json",
                   "cookie": "homeserver_owner=" + self.owner, "sec-fetch-site": "same-origin"}
        headers.update(overrides or {})
        body = payload if isinstance(payload, bytes) else json.dumps(payload if payload is not None else {"action": "list"})
        transport = httpx.ASGITransport(app=self.app, client=(address, 4231))
        async with httpx.AsyncClient(base_url=URL, transport=transport, trust_env=False) as local:
            response = await local.post(PATH, content=body, headers=headers)
        self.assertEqual(response.status_code, expected)
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertNotIn(TOKEN, response.text)
        self.assertNotIn(self.owner, response.text)
        self.assertNotIn("set-cookie", response.headers)
        if expected != 200:
            self.assertEqual(response.json(), {"ok": False})
        return response.json()

    async def test_fixed_route_owner_headers_opaque_answer_and_unchanged_credentials(self):
        before = inventory()
        self.response = lambda: httpx.Response(200, json={**self.listing, "token": TOKEN,
            "devices": [{**PHONE, "other": self.owner}]})
        self.assertEqual(await self.send(200), self.listing)
        cases = [
            (REQUEST, dict(remaining=180)),
            (dict(action="poll", sid=SID), dict(remaining=42, box=BOX)),
            (dict(action="close", sid=SID), dict(closed=True, confirmed=False)),
            (dict(action="poll", sid=SID), dict(closed=True, confirmed=True)),
        ]
        for body, reply in cases:
            self.response = lambda: httpx.Response(200, json=dict(ok=True, token=TOKEN, **reply))
            self.assertEqual(await self.send(200, body), dict(ok=True, **reply))
            self.assertEqual(json.loads(self.calls[-1].content), body)
        self.assertEqual(len(self.calls), 5)
        for req, options in zip(self.calls, self.options, strict=True):
            self.assertEqual((str(req.url), req.method), (SIGNAL, "POST"))
            self.assertEqual(req.headers["x-homeserver-device"], self.device)
            self.assertEqual(req.headers["x-vp3-homeserver-session"], TOKEN)
            self.assertEqual(req.headers["accept-encoding"], "identity")
            self.assertNotIn("cookie", req.headers)
            self.assertNotIn("authorization", req.headers)
            self.assertFalse(options["follow_redirects"])
            self.assertFalse(options["trust_env"])
            self.assertLessEqual(options["timeout"], 4)
        self.assertEqual(inventory(), before)

    async def test_origin_and_owner_required(self):
        for bad in ({"cookie": ""}, {"cookie": "homeserver_owner=different"}, {"host": "other"},
                    {"origin": "https://vp3.me"}, {"sec-fetch-site": "cross-site"},
                    {"content-type": "text/plain"}, {"x-vp3-local": ""}):
            await self.send(403, overrides=bad)
        await self.send(403, address="192.0.2.20")
        self.assertFalse(self.calls)

    async def test_invalid_requests_never_leave_home(self):
        for body in (b'{"action":"poll","action":"list"}', b'{"action":"list"}' + b" " * 28672,
                     b"[]", b"\xff", {"action": "restore"}, {"action": "list", "url": SIGNAL},
                     {"action": "poll"}, {"action": "close", "sid": "X" * 32},
                     {**REQUEST, "device": ""}, {**REQUEST, "box": "??" * 60},
                     {**REQUEST, "revision": True}, {**REQUEST, "box": "A" * 24580}):
            await self.send(409, body)
        self.assertFalse(self.calls)

    async def test_invalid_identity_cannot_repair_or_enroll(self):
        for other in ("https://example.invalid/api/homeserver-https-poll-v1300.php", POLL + "/other",
                      "http://127.0.0.1/api/homeserver-https-poll-v1300.php"):
            https.save_https_session(other, TOKEN)
            await self.send(409)
        settings.remote_https_session_path.unlink()
        await self.send(409)
        self.assertFalse(settings.remote_https_session_path.exists())
        https.save_https_session(POLL, TOKEN)
        path = settings.remote_bridge_secret_path
        path.unlink()
        await self.send(409)
        self.assertFalse(path.exists())
        path.write_bytes(b"unreadable")
        before = inventory()
        await self.send(409)
        self.assertEqual(inventory(), before)
        self.assertFalse(self.calls)

    async def test_unavailable_storage_repair_and_pending_saves(self):
        for status in ("starting", "unknown", "recovery"):
            self.health = dict(status=status)
            await self.send(409)
        for change in (dict(state="degraded"), dict(state="rebuilding"), dict(state="unknown"),
                       dict(copies=1), dict(copies=None), dict(pending_count=1)):
            self.health = dict(status="ready", storage={**PROTECTED, **change}, resources=LIMITS)
            await self.send(409)
        for phase in ("degraded", "restricted", "remote_wait", "rebuilding", "staged", "committed"):
            self.health["storage"] = {**PROTECTED, "repair": {"phase": phase}}
            await self.send(409)
        self.health = dict(status="ready")
        await self.send(409)
        self.assertFalse(self.calls)

    async def test_resource_limits_and_eligible_settings(self):
        for name, limit in LIMITS.items():
            self.health["resources"] = {**LIMITS, name: limit - 1}
            await self.send(409)
        self.assertFalse(self.calls)
        self.health["resources"] = LIMITS
        for store in (dict(state="unprotected", level="unconfigured"),
                      dict(state="unprotected", level="local", copies=1, required=1, pending_count=0),
                      {**PROTECTED, "repair": dict(phase="verified")}):
            self.health["storage"] = store
            await self.send(200)

    async def test_recheck_authority_and_recovery_after_response(self):
        session = https.load_https_session()
        with patch.object(api, "load_https_session", side_effect=[session, None]):
            await self.send(409)
        with patch.object(api, "load_https_session", side_effect=[session, {**session, "session_token": "n" * 48}]):
            await self.send(409)
        with patch.object(api, "read_existing_remote_device_id", side_effect=[self.device, "hs-" + "0" * 24]):
            await self.send(409)
        with patch.object(security, "owner_session_matches", side_effect=[True, True, False]):
            await self.send(409)
        with patch.object(api.system_health_r7, "read", side_effect=[self.health, dict(status="recovery")]):
            await self.send(409)
        self.assertEqual(len(self.calls), 5)

    async def test_bad_responses_redacted_and_no_redirect(self):
        for response in (httpx.Response(307, headers={"location": "https://example.invalid/"}),
                         httpx.Response(403, text=TOKEN),
                         httpx.Response(200, content=b'{"ok":false,"ok":true,"remaining":10}'),
                         httpx.Response(200, content=b'{"ok":true,"remaining":10}' + b" " * 32768),
                         httpx.Response(200, json={"ok": True, "remaining": True}),
                         httpx.Response(200, json={"ok": True, "remaining": 181}),
                         httpx.Response(200, json={"ok": True, "remaining": 0}),
                         httpx.Response(200, json={"ok": True, "remaining": 60, "box": "?" * 64})):
            self.response = lambda: response
            before = len(self.calls)
            await self.send(409, {"action": "poll", "sid": SID})
            self.assertEqual(len(self.calls), before + 1)
        self.response = lambda: httpx.Response(200, json={**self.listing, "home": "hs-" + "1" * 24})
        await self.send(409)
        self.response = lambda: httpx.Response(200, json={**self.listing, "devices": [PHONE] * 101})
        await self.send(409)

        def unavailable():
            raise httpx.ReadTimeout(TOKEN)

        self.response = unavailable
        await self.send(409)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        sandbox.cleanup()
