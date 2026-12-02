"""Explicit-run, memory-only CD1 connection client. No media or physical actions.

Canonical protocol: contracts/connected-devices/v1.json in VP3 Cloud.
This client can be vendored by HomeServer with the matching contract and digest.
"""
from __future__ import annotations

import datetime as dt
import http.client
import json
import re
import secrets
import ssl
import time
import uuid
from urllib.parse import urlsplit

PROTOCOL = "vp3.device.v1"
MAX_BYTES = 16384


class DeviceError(Exception):
    """Safe to display: never contains response bodies, tokens or transport URLs."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise DeviceError("INVALID_RESPONSE")
        out[key] = value
    return out


def _constant(_):
    raise DeviceError("INVALID_RESPONSE")


def _id():
    return str(uuid.uuid4())


def _reference(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{16,80}", value) is not None


def _positive(value):
    return type(value) is int and 0 < value <= 9007199254740991


class DeviceClient:
    """One explicit installation. Secrets stay in process memory, never repr/logs."""

    def __init__(self, endpoint: str, *, ca_file: str | None = None, timeout=10):
        parsed = urlsplit(endpoint)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username
                or parsed.password or parsed.query or parsed.fragment
                or not parsed.path.endswith("/api/device-link-v1.php")):
            raise DeviceError("HTTPS_ENDPOINT_REQUIRED")
        self._host, self._port, self._path = parsed.hostname, parsed.port, parsed.path
        self._ssl = ssl.create_default_context(cafile=ca_file)
        self._timeout = timeout
        self._grant = {}
        self._session = {}
        self._pairing = None
        self._exchange = None
        self._verifier = None
        self._sequence = 1
        self._epoch = self._mono = 0
        self._last_report = 0
        self._permissions = {}

    def _post(self, action, data, *, authenticated=True, attempts=1):
        # Serialize once: an uncertain retry must use the identical request.
        raw = json.dumps({"protocol": PROTOCOL, "action": action, **data},
                         ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        if len(raw) > MAX_BYTES:
            raise DeviceError("RESOURCE_LIMIT")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if authenticated:
            headers["Authorization"] = "Bearer " + self._grant.get("credential", "")
            if self._session:
                headers["X-VP3-Device-Session"] = self._session["session_token"]
        for attempt in range(attempts):
            connection = http.client.HTTPSConnection(self._host, self._port,
                context=self._ssl, timeout=self._timeout)
            try:
                # HTTPSConnection does not follow redirects, load cookies or use proxies.
                connection.request("POST", self._path, raw, headers)
                response = connection.getresponse()
                if 300 <= response.status < 400:
                    raise DeviceError("REDIRECT_REJECTED")
                body = response.read(MAX_BYTES + 1)
                if len(body) > MAX_BYTES:
                    raise DeviceError("INVALID_RESPONSE")
                try:
                    result = json.loads(body.decode("utf-8"), object_pairs_hook=_object,
                                        parse_constant=_constant)
                except (ValueError, UnicodeError):
                    raise DeviceError("INVALID_RESPONSE") from None
                if not isinstance(result, dict):
                    raise DeviceError("INVALID_RESPONSE")
                if response.status != 200 or result.get("ok") is not True:
                    code = result.get("code", "REQUEST_REJECTED")
                    if (not isinstance(code, str) or len(code) > 64
                            or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ_" for c in code)):
                        code = "REQUEST_REJECTED"
                    raise DeviceError(code)
                return result
            except ssl.SSLCertVerificationError:
                raise DeviceError("TLS_VERIFICATION_FAILED") from None
            except (OSError, http.client.HTTPException):
                if attempt + 1 == attempts:
                    raise DeviceError("OUTCOME_UNKNOWN") from None
            finally:
                connection.close()
        raise DeviceError("OUTCOME_UNKNOWN")

    def start_pairing(self, profile, *, kind="simulated"):
        if kind not in {"simulated", "physical"}:
            raise DeviceError("INVALID_MESSAGE")
        self._verifier = secrets.token_hex(32)
        self._exchange = _id()
        pairing = self._post("pair_start", {
            "profile": profile, "kind": kind, "verifier": self._verifier,
        }, authenticated=False)
        if (not _reference(pairing.get("pairing_id")) or not isinstance(pairing.get("code"), str)
                or not re.fullmatch(r"[A-HJ-NP-Z2-9]{4}(?:-[A-HJ-NP-Z2-9]{4}){2}", pairing["code"])
                or not isinstance(pairing.get("expires_at"), str)):
            raise DeviceError("INVALID_RESPONSE")
        self._pairing = pairing
        # Public pairing information only. Never return its private verifier.
        return {key: self._pairing[key] for key in ("code", "pairing_id", "expires_at")}

    def exchange(self):
        if not self._pairing:
            raise DeviceError("PAIRING_REQUIRED")
        grant = self._post("pair_exchange", {
            "pairing_id": self._pairing["pairing_id"],
            "verifier": self._verifier, "request_id": self._exchange,
        }, authenticated=False, attempts=3)
        self._validate_grant(grant)
        self._grant = grant
        self._verifier = self._pairing = self._exchange = None

    @staticmethod
    def _validate_grant(grant):
        if (not _reference(grant.get("device_id")) or not _reference(grant.get("installation_id"))
                or not isinstance(grant.get("credential"), str)
                or not re.fullmatch(r"vp3kit_[0-9a-f]{64}", grant["credential"])
                or not _positive(grant.get("credential_generation"))
                or not _positive(grant.get("policy_revision"))):
            raise DeviceError("INVALID_RESPONSE")

    def _policy(self, *, session_bound=False):
        request = {key: self._grant[key] for key in ("device_id", "installation_id")}
        if session_bound:
            request.update(self._scope())
        policy = self._post("report_authority" if session_bound else "policy", request, attempts=3)
        permissions = policy.get("permissions")
        if (not _positive(policy.get("policy_revision")) or not isinstance(permissions, dict)
                or set(permissions) != {"device.connect", "device.state.report", "announcement.receive", "announcement.acknowledge"}
                or any(type(value) is not bool for value in permissions.values())):
            raise DeviceError("INVALID_RESPONSE")
        return policy

    def require_reporting(self):
        """Fresh online authority before opening/reading a local diagnostics port.

        This grants no sensor capture or physical action. A changed policy must
        be reconciled by an explicit fresh session, never silently adopted.
        """
        if not self._session:
            raise DeviceError("SESSION_REQUIRED")
        policy = self._policy(session_bound=True)
        if policy["policy_revision"] != self._grant["policy_revision"]:
            raise DeviceError("POLICY_CHANGED")
        if not all(policy["permissions"][key] for key in ("device.connect", "device.state.report")):
            raise DeviceError("PERMISSION_DENIED")
        self._permissions = policy["permissions"]

    def open(self):
        policy = self._policy()
        self._grant["policy_revision"] = policy["policy_revision"]
        self._permissions = policy["permissions"]
        request = {key: self._grant[key] for key in
                   ("device_id", "installation_id", "policy_revision")}
        request.update(request_id=_id(), boot_id=_id())
        session = self._post("open", request, attempts=3)
        if (not _positive(session.get("next_sequence")) or not _reference(session.get("session_id"))
                or session.get("device_id") != self._grant["device_id"]
                or session.get("installation_id") != self._grant["installation_id"]
                or session.get("policy_revision") != self._grant["policy_revision"]
                or not isinstance(session.get("session_token"), str)
                or not re.fullmatch(r"vp3sess_[0-9a-f]{64}", session["session_token"])):
            raise DeviceError("INVALID_RESPONSE")
        self._session, self._sequence = session, session["next_sequence"]
        try:
            self._epoch = dt.datetime.fromisoformat(session["server_time"]).timestamp()
        except (KeyError, TypeError, ValueError):
            raise DeviceError("INVALID_RESPONSE") from None
        self._mono, self._last_report = time.monotonic(), 0

    def _scope(self):
        return {"device_id": self._grant["device_id"],
                "session_id": self._session["session_id"],
                "policy_revision": self._grant["policy_revision"]}

    def event(self, event_type, payload):
        if not self._session:
            raise DeviceError("SESSION_REQUIRED")
        stamp = dt.datetime.fromtimestamp(self._epoch + time.monotonic() - self._mono,
                                          dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        message = {"protocol": PROTOCOL, **self._scope(), "message_id": _id(),
                   "installation_id": self._grant["installation_id"],
                   "sequence": self._sequence, "message_type": event_type,
                   "timestamp": stamp, "payload": payload}
        result = self._post("event", {"message": message}, attempts=3)
        if result.get("message_id") != message["message_id"] or result.get("sequence") != self._sequence:
            raise DeviceError("OUTCOME_UNKNOWN")
        self._sequence += 1
        return result

    def report_simulated(self, profile, contract, *, speaker_error=False):
        components = {part: {"state": "unknown" if part == "power" else "ready"}
                      for part in contract["profiles"][profile]["components"]}
        components["controller"]["measurements"] = {"uptime_seconds": int(time.monotonic() - self._mono)}
        if speaker_error:
            components["speaker"] = {"state": "error", "error_code": "simulated_codec_error"}
        receipt = self.event("device.state.report", {"firmware_version": "simulated",
            "source": "simulation", "board_link": "unverified",
            "sdk_version": "vp3-python-simulator-1", "components": components})
        self._last_report = time.monotonic()
        return receipt

    def tick(self, profile, contract):
        if time.monotonic() - self._last_report >= contract["heartbeat_seconds"]:
            self.report_simulated(profile, contract)
        return self.poll_acknowledgements()

    def poll_acknowledgements(self):
        """Acknowledge gateway delivery without inventing component reports."""
        if not self._session:
            raise DeviceError("SESSION_REQUIRED")
        if not all(self._permissions.get(key) is True for key in ("announcement.receive", "announcement.acknowledge")):
            return 0
        commands = self._post("poll", self._scope(), attempts=3).get("commands")
        if not isinstance(commands, list) or len(commands) > 5:
            raise DeviceError("INVALID_RESPONSE")
        acknowledgements = 0
        for command in commands:
            if (not isinstance(command, dict) or command.get("type") != "announcement.deliver"
                    or not isinstance(command.get("id"), str) or not isinstance(command.get("nonce"), str)):
                raise DeviceError("INVALID_RESPONSE")
            self.event("announcement.acknowledge", {"command_id": command["id"],
                       "nonce": command["nonce"], "result": "received"})
            acknowledgements += 1
        return acknowledgements

    def rotate(self):
        result = self._post("rotate", {**self._scope(), "request_id": _id(),
                                      "verifier": secrets.token_hex(32)}, attempts=3)
        self._validate_grant({**self._grant, **result})
        if result.get("credential_generation") != self._grant["credential_generation"] + 1:
            raise DeviceError("INVALID_RESPONSE")
        self._grant.update(result)
        self._session = {}
        self.open()

    def close(self):
        try:
            if self._session:
                self.event("device.session.close", {})
        finally:
            self._session = self._grant = {}
            self._permissions = {}
            self._verifier = self._pairing = self._exchange = None
