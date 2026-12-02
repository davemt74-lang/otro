"""USB-only VP3 Audio Starter bench protocol; no production pairing or PCM transfer."""
from __future__ import annotations

import copy
import datetime as dt
import json
import re
import time
import uuid
from collections import deque
from typing import Any, Callable

PROTOCOL = "vp3.audio-bench.v1"
BOARD_ID = "espressif.lyrat-mini.1_2"
FIRMWARE_VERSION = "0.1.0"
BAUD_RATE = 115200
MAX_REQUEST_BYTES = 1024
MAX_REPLY_BYTES = 4096
MAX_RECORD_MS = 5000
MAX_SEQUENCE = 2147483647
MUTATIONS = frozenset(("record", "stop", "play", "tone", "cancel", "clear"))
OPERATIONS = frozenset(("record", "play", "tone"))
COMMANDS = MUTATIONS | {"hello", "status"}
STATES = frozenset(("idle", "recording", "playing", "tone", "stopping", "error"))
COMPONENTS = frozenset(("identity", "ram", "adc", "dac", "i2s_rx", "i2s_tx"))
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
BOOT_RE = re.compile(r"[0-9a-f]{32}\Z")
DEVICE_RE = re.compile(r"audio-[0-9a-f]{32}\Z")


class BenchError(Exception):
    """A safe, user-presentable bench failure."""


class ProtocolError(BenchError):
    pass


class CommandTimeout(BenchError):
    pass


class Disconnected(BenchError):
    pass


class CommandRejected(BenchError):
    def __init__(self, error: dict[str, str]):
        self.code = error["code"]
        super().__init__(f"{error['code']}: {error['message']}")


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError("Duplicate JSON key")
        result[key] = value
    return result


def strict_json(data: str | bytes) -> Any:
    try:
        if isinstance(data, bytes):
            data = data.decode("ascii")
        return json.loads(data, object_pairs_hook=_object,
                          parse_constant=lambda value: (_ for _ in ()).throw(ProtocolError("Non-finite JSON number")))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ProtocolError("Invalid ASCII JSON") from exc


def _keys(value: Any, expected: set[str] | frozenset[str], name: str) -> None:
    if not isinstance(value, dict) or set(value) != set(expected):
        raise ProtocolError(f"Unexpected {name} fields")


def _int(value: Any, low: int, high: int, name: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ProtocolError(f"Invalid {name}")
    return value


def _text(value: Any, maximum: int, name: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum or any(ord(c) < 32 or ord(c) > 126 for c in value):
        raise ProtocolError(f"Invalid {name}")
    return value


def _id(value: Any, name: str, nullable: bool = False) -> None:
    if nullable and value is None:
        return
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ProtocolError(f"Invalid {name}")


def _error(value: Any) -> None:
    if value is None:
        return
    _keys(value, {"code", "message"}, "error")
    if not isinstance(value["code"], str) or not re.fullmatch(r"[A-Z0-9_]{1,64}", value["code"]):
        raise ProtocolError("Invalid error code")
    _text(value["message"], 256, "error message")


def validate_status(value: Any) -> dict[str, Any]:
    _keys(value, {"board_id", "firmware_version", "device_id", "boot_id", "state", "operation_id",
                  "last_command_sequence", "recorded_samples", "recorded_bytes", "sample_rate_hz",
                  "sample_bits", "channels", "max_record_ms", "recording_available", "components",
                  "last_error"}, "status")
    _text(value["board_id"], 96, "board profile")
    _text(value["firmware_version"], 64, "firmware version")
    if not isinstance(value["boot_id"], str) or not BOOT_RE.fullmatch(value["boot_id"]):
        raise ProtocolError("Invalid boot identity")
    if value["state"] not in STATES:
        raise ProtocolError("Unknown device state")
    _id(value["operation_id"], "operation identity", True)
    _int(value["last_command_sequence"], 0, MAX_SEQUENCE, "command sequence")
    _int(value["recorded_samples"], 0, 80000, "recorded samples")
    _int(value["recorded_bytes"], 0, 160000, "recorded bytes")
    if value["recorded_bytes"] != value["recorded_samples"] * 2:
        raise ProtocolError("Inconsistent recorded sample count")
    for key, fixed in (("sample_rate_hz", 16000), ("sample_bits", 16), ("channels", 1), ("max_record_ms", MAX_RECORD_MS)):
        if type(value[key]) is not int or value[key] != fixed:
            raise ProtocolError(f"Unsupported {key}")
    if type(value["recording_available"]) is not bool:
        raise ProtocolError("Invalid recording availability")
    if value["recording_available"] and not value["recorded_samples"]:
        raise ProtocolError("An empty recording cannot be available")
    _keys(value["components"], COMPONENTS, "component")
    if any(v not in {"ready", "error", "unavailable"} for v in value["components"].values()):
        raise ProtocolError("Unknown component state")
    if value["device_id"] is None:
        if value["components"]["identity"] != "error" or value["state"] != "error":
            raise ProtocolError("Missing device identity without an identity failure")
    elif not isinstance(value["device_id"], str) or not DEVICE_RE.fullmatch(value["device_id"]):
        raise ProtocolError("Invalid device identity")
    active = value["state"] in {"recording", "playing", "tone", "stopping"}
    if active != (value["operation_id"] is not None):
        raise ProtocolError("Inconsistent active operation")
    _error(value["last_error"])
    return value


def validate_message(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or value.get("protocol") != PROTOCOL:
        raise ProtocolError("Unknown protocol")
    if value.get("type") == "response":
        _keys(value, {"protocol", "type", "id", "command", "boot_id", "ok", "error", "status"}, "response")
        _id(value["id"], "reply identity", True)
        if value["command"] is not None and value["command"] not in COMMANDS:
            raise ProtocolError("Unknown reply command")
        if type(value["ok"]) is not bool:
            raise ProtocolError("Invalid response outcome")
        _error(value["error"])
        if value["ok"] != (value["error"] is None):
            raise ProtocolError("Inconsistent response outcome")
    elif value.get("type") == "event":
        _keys(value, {"protocol", "type", "event", "boot_id", "operation_id", "status"}, "event")
        if value["event"] not in {"started", "completed", "stopped", "cancelled", "error"}:
            raise ProtocolError("Unknown event")
        _id(value["operation_id"], "event operation")
    else:
        raise ProtocolError("Unknown message type")
    validate_status(value["status"])
    if value["boot_id"] != value["status"]["boot_id"]:
        raise ProtocolError("Mismatched boot identity")
    if value["type"] == "event":
        if value["event"] == "started":
            if value["status"]["operation_id"] != value["operation_id"]:
                raise ProtocolError("Mismatched started operation")
        elif value["status"]["state"] not in {"idle", "error"} or value["status"]["operation_id"] is not None:
            raise ProtocolError("Terminal event is not quiescent")
    return value


class JsonLines:
    """Bounded fragmentation parser. Errors never retain/echo received bytes."""
    def __init__(self) -> None:
        self.buffer = bytearray()
        self.dropping = False
        self.errors: deque[str] = deque(maxlen=32)
        self.rejected = 0

    def feed(self, data: bytes, *, allow_boot_noise: bool = False) -> list[dict[str, Any]]:
        result = []
        for byte in data:
            if byte == 10:
                if self.dropping:
                    self.dropping = False
                    continue
                line = bytes(self.buffer)
                self.buffer.clear()
                if allow_boot_noise and not line.startswith(b"{"):
                    continue
                try:
                    if not line or line.endswith(b"\r"):
                        raise ProtocolError("Expected an ASCII JSON line terminated by LF")
                    result.append(validate_message(strict_json(line)))
                except (ProtocolError, TypeError, ValueError) as exc:
                    self.rejected += 1
                    self.errors.append(str(exc) if isinstance(exc, ProtocolError) else "Invalid protocol value")
            elif not self.dropping:
                if len(self.buffer) >= MAX_REPLY_BYTES:
                    self.buffer.clear()
                    self.dropping = True
                    self.rejected += 1
                    self.errors.append("Reply exceeds the 4096-byte limit")
                else:
                    self.buffer.append(byte)
        return result


def local_port(value: str) -> str:
    """Reject pyserial URL handlers and non-device paths; never choose a port."""
    if not isinstance(value, str) or not value or len(value) > 512:
        raise BenchError("Choose one explicit local COM port or /dev device")
    if re.fullmatch(r"COM[1-9][0-9]{0,4}", value, re.IGNORECASE):
        return value.upper()
    if value.startswith("/dev/") and re.fullmatch(r"/dev/[A-Za-z0-9_./-]+", value):
        if all(part not in {"", ".", ".."} for part in value[1:].split("/")):
            return value
    raise BenchError("Only a local COM port or /dev device is allowed; remote serial URLs are unsupported")


def open_serial(port: str):
    port = local_port(port)
    try:
        import serial
    except ImportError as exc:
        raise BenchError("pyserial 3.5 is required for source use; use the packaged Windows bench executable") from exc
    if getattr(serial, "VERSION", None) != "3.5":
        raise BenchError("This bench requires pyserial 3.5")
    connection = serial.Serial(port=None, baudrate=BAUD_RATE, timeout=0.05, write_timeout=1,
                               xonxoff=False, rtscts=False, dsrdtr=False)
    connection.dtr = False
    connection.rts = False
    connection.port = port
    try:
        connection.open()
    except Exception as exc:
        connection.close()
        raise Disconnected(f"Cannot open the selected port: {exc}") from exc
    return connection


class BenchSession:
    """Single-owner transport state. Call from one worker; commands are never replayed."""
    def __init__(self, transport: Any, port: str, *, clock=time.monotonic,
                 stop_requested: Callable[[], bool] | None = None) -> None:
        self.transport = transport
        self.port = local_port(port)
        self.clock = clock
        self.stop_requested = stop_requested if stop_requested is not None else lambda: False
        self.decoder = JsonLines()
        self.bound = False
        self.closed = False
        self.status: dict[str, Any] | None = None
        self.boot_id: str | None = None
        self.device_id: str | None = None
        self.active_operation: str | None = None
        self.uncertain = False
        self.connection_note = "No firmware handshake observed"
        self.observed_at: str | None = None
        self.connected_at: str | None = None
        self.pending: dict[str, Any] | None = None
        self.response: dict[str, Any] | None = None
        self.history: deque[dict[str, Any]] = deque(maxlen=256)
        self.operations: dict[str, dict[str, Any]] = {}
        self.seen_events: deque[tuple[str, str, str]] = deque(maxlen=256)
        self.confirmations: dict[str, dict[str, Any]] = {}
        self.physical_board_confirmed = False
        self.clip_generation = 0

    @property
    def compatible(self) -> bool:
        return bool(self.bound and self.status and self.status["board_id"] == BOARD_ID
                    and self.status["firmware_version"] == FIRMWARE_VERSION)

    def _note(self, kind: str, **fields: Any) -> None:
        self.history.append({"observed_at": utc_now(), "kind": kind, **fields})

    def _fail_connection(self, text: str) -> None:
        self.bound = False
        self.uncertain = True
        self.connection_note = text
        self._note("connection_unconfirmed", message=text)

    def _apply_status(self, value: dict[str, Any]) -> bool:
        if self.status and value["last_command_sequence"] < self.status["last_command_sequence"]:
            return False
        operation = self.operations.get(value["operation_id"], {})
        if operation.get("terminal_event"):
            return False  # A delayed ACK must not resurrect a completed operation.
        self.status = copy.deepcopy(value)
        self.active_operation = value["operation_id"]
        self.observed_at = utc_now()
        return True

    def _receive(self, message: dict[str, Any]) -> None:
        if message["type"] == "response":
            if not self.pending or message["id"] != self.pending["id"] or message["command"] != self.pending["command"]:
                return
            if self.pending["command"] == "hello":
                if message["ok"]:
                    self.boot_id = message["boot_id"]
                    self.device_id = message["status"]["device_id"]
                    self.bound = True
                    self.uncertain = False
                    self.connected_at = utc_now()
                    self.connection_note = "Read-only firmware handshake observed; physical board revision is not measured"
            elif not self.bound or message["boot_id"] != self.boot_id:
                self._fail_connection("Device rebooted or changed; reconnect before any command")
                raise Disconnected(self.connection_note)
            if message["status"]["device_id"] != self.device_id:
                self._fail_connection("Device identity changed; reconnect before any command")
                raise Disconnected(self.connection_note)
            self._apply_status(message["status"])
            self.response = message
            return
        if not self.bound or message["boot_id"] != self.boot_id or message["status"]["device_id"] != self.device_id:
            return
        operation_id = message["operation_id"]
        if self.operations.get(operation_id, {}).get("terminal_event"):
            return  # The first terminal outcome wins even when its ACK is still pending.
        expected = self.pending and self.pending["command"] in OPERATIONS and self.pending["id"] == operation_id
        if operation_id != self.active_operation and not expected:
            return
        key = (message["boot_id"], operation_id, message["event"])
        if key in self.seen_events:
            return
        if self.status and message["status"]["last_command_sequence"] < self.status["last_command_sequence"]:
            return
        self.seen_events.append(key)
        if not self._apply_status(message["status"]):
            return
        entry = self.operations.get(operation_id)
        if entry is not None:
            if message["event"] != "started":
                entry["terminal_event"] = message["event"]
                entry["completed_at"] = utc_now()
                entry["recorded_samples"] = message["status"]["recorded_samples"]
                entry["last_error"] = copy.deepcopy(message["status"]["last_error"])
        self._note("operation_event", event=message["event"], operation_id=operation_id,
                   state=message["status"]["state"], recorded_samples=message["status"]["recorded_samples"])

    def poll(self) -> None:
        if self.closed:
            return
        try:
            data = self.transport.read(512)
        except Exception as exc:
            self._fail_connection("Serial connection lost; stop and RAM erasure are unconfirmed")
            raise Disconnected(self.connection_note) from exc
        if not isinstance(data, bytes):
            self._fail_connection("Serial transport returned invalid data")
            raise Disconnected(self.connection_note)
        rejected = self.decoder.rejected
        messages = self.decoder.feed(data, allow_boot_noise=not self.bound)
        if self.decoder.rejected != rejected:
            self._note("rejected_frames", count=self.decoder.rejected - rejected)
        for message in messages:
            self._receive(message)

    def connect(self, timeout: float = 1.5, attempts: int = 3) -> dict[str, Any]:
        if self.closed:
            raise Disconnected("The selected port is closed")
        if self.bound:
            raise BenchError("Already connected; disconnect before another handshake")
        self.status = None
        self.boot_id = None
        self.device_id = None
        self.active_operation = None
        self.operations.clear()
        self.confirmations.clear()
        self.seen_events.clear()
        self.physical_board_confirmed = False
        self.clip_generation = 0
        for index in range(min(max(attempts, 1), 3)):
            try:
                return self.command("hello", timeout=timeout)
            except CommandTimeout:
                if index + 1 >= attempts or index == 2:
                    raise
        raise CommandTimeout("No known firmware handshake received")

    def command(self, command: str, *, duration_ms: int | None = None, timeout: float = 1.5) -> dict[str, Any]:
        if self.closed:
            raise Disconnected("The selected port is closed")
        if command not in COMMANDS:
            raise BenchError("Unsupported bench command")
        if command in OPERATIONS and self.stop_requested():
            raise BenchError("The bench is closing; no new media will be dispatched")
        if self.pending:
            raise BenchError("Wait for the current request before sending another")
        if command == "hello" and self.bound:
            raise BenchError("Already connected; disconnect before starting a new handshake")
        if command != "hello" and (not self.bound or not self.status):
            raise BenchError("Connect and inspect the firmware identity first")
        if command == "record":
            _int(duration_ms, 100, MAX_RECORD_MS, "record duration in milliseconds")
        elif duration_ms is not None:
            raise BenchError("Only record accepts a duration")
        if command in MUTATIONS:
            if not self.compatible:
                raise BenchError("This host only controls the known LyraT-Mini V1.2 bench firmware 0.1.0")
            if self.uncertain:
                raise BenchError("Previous outcome is unconfirmed; refresh read-only status before another action")
            assert self.status is not None
            if self.status["last_command_sequence"] >= MAX_SEQUENCE:
                raise BenchError("Command sequence is exhausted; reset and reconnect the board")
            if command in OPERATIONS and (self.status["state"] != "idle" or any(v != "ready" for v in self.status["components"].values())):
                raise BenchError("The board must be idle with all required driver components ready")
            if command == "play" and not self.status["recording_available"]:
                raise BenchError("No RAM recording is available")
            if command == "clear" and self.status["state"] not in {"idle", "error"}:
                raise BenchError("Stop the active operation before clearing the recording")
        request: dict[str, Any] = {"protocol": PROTOCOL, "id": uuid.uuid4().hex, "command": command}
        if command != "hello":
            request["boot_id"] = self.boot_id
        if command in MUTATIONS:
            request["command_sequence"] = self.status["last_command_sequence"] + 1
        if command == "record":
            request["duration_ms"] = duration_ms
        encoded = json.dumps(request, separators=(",", ":"), ensure_ascii=True).encode("ascii") + b"\n"
        if len(encoded) - 1 > MAX_REQUEST_BYTES:
            raise BenchError("Request exceeds the firmware limit")
        self.pending = request
        self.response = None
        if command in {"record", "cancel", "clear"}:
            self.clip_generation += 1
            self.confirmations.pop("playback", None)
        if command in OPERATIONS:
            if len(self.operations) >= 128:
                self.operations.pop(next(iter(self.operations)))
            self.operations[request["id"]] = {"command": command, "operation_id": request["id"],
                                              "requested_at": utc_now(), "acknowledged": False,
                                              "duration_ms": duration_ms, "terminal_event": None,
                                              "clip_generation": self.clip_generation}
            self.confirmations.pop("tone" if command == "tone" else "playback", None)
        self._note("request", command=command, request_id=request["id"], sequence=request.get("command_sequence"))
        try:
            # Close may arrive after request preparation. It never writes from
            # the Tk thread or fabricates an acknowledgement for this request.
            if command in OPERATIONS and self.stop_requested():
                self._note("dispatch_prevented", command=command, request_id=request["id"])
                raise BenchError("Closed before dispatch; no media command was written")
            try:
                written = self.transport.write(encoded)
                if written != len(encoded):
                    raise OSError("Incomplete serial write")
            except Exception as exc:
                self._fail_connection("Serial write failed; command outcome and RAM erasure are unconfirmed")
                raise Disconnected(self.connection_note) from exc
            deadline = self.clock() + max(0.01, min(timeout, 10))
            while self.clock() < deadline and self.response is None:
                self.poll()
            if self.response is None:
                if command in MUTATIONS or command == "status":
                    self.uncertain = True
                    self.connection_note = "Command acknowledgement timed out; refresh status before any further action"
                    self._note("command_outcome_unconfirmed", command=command, request_id=request["id"])
                raise CommandTimeout(f"No {command} acknowledgement; the command was not retried")
            reply = self.response
            if command in OPERATIONS:
                self.operations[request["id"]]["acknowledged"] = reply["ok"]
            if command == "status":
                self.uncertain = False
                self.connection_note = "Read-only status reconciled; only terminal events confirm operation completion"
            if not reply["ok"]:
                self._note("command_rejected", command=command, code=reply["error"]["code"])
                raise CommandRejected(reply["error"])
            return copy.deepcopy(reply["status"])
        finally:
            self.pending = None
            self.response = None

    def wait_for_operation(self, operation_id: str, timeout: float = 7.0) -> dict[str, Any]:
        deadline = self.clock() + min(max(timeout, 0.01), 12)
        while self.clock() < deadline:
            operation = self.operations.get(operation_id)
            if operation and operation.get("terminal_event"):
                return copy.deepcopy(operation)
            self.poll()
        self.uncertain = True
        self.connection_note = "No terminal event observed; physical completion is unconfirmed"
        raise CommandTimeout(self.connection_note)

    def confirm_heard(self, kind: str, heard: bool) -> None:
        if kind not in {"tone", "playback"} or type(heard) is not bool:
            raise BenchError("Choose an explicit heard / not heard assessment")
        expected = "tone" if kind == "tone" else "play"
        candidates = [op for op in self.operations.values() if op["command"] == expected]
        if (not candidates or candidates[-1].get("terminal_event") != "completed" or not self.bound or self.uncertain
                or not self.status or self.status["state"] != "idle"):
            raise BenchError("A completed operation in the current connection is required before a heard-audio assessment")
        operation = candidates[-1]
        if kind == "playback" and operation["clip_generation"] != self.clip_generation:
            raise BenchError("Record and play the current RAM clip before assessing it")
        self.confirmations[kind] = {"heard": heard, "operation_id": operation["operation_id"],
                                    "reported_at": utc_now(), "source": "owner_reported"}

    def disconnect(self, *, cancel: bool = True, timeout: float = 2.5) -> bool:
        """Explicit GUI disconnect tries cancellation; never infers success from closing."""
        confirmed = False
        if cancel and self.bound and self.compatible:
            try:
                if self.uncertain:
                    self.command("status", timeout=min(timeout, 1))
                operation_id = self.active_operation
                response = self.command("cancel", timeout=min(timeout, 1))
                if response["state"] == "idle" and response["recorded_samples"] == 0 and response["last_error"] is None:
                    confirmed = True
                elif operation_id:
                    deadline = self.clock() + timeout
                    while self.clock() < deadline:
                        self.poll()
                        if (self.status and self.status["state"] == "idle" and self.status["last_error"] is None
                                and self.status["recorded_samples"] == 0
                                and any(key[1] == operation_id and key[2] == "cancelled" for key in self.seen_events)):
                            confirmed = True
                            break
            except BenchError:
                pass
        try:
            self.transport.close()
        finally:
            self.closed = True
            self.bound = False
            self.uncertain = not confirmed
            self.connection_note = ("Port closed after firmware confirmed cancellation and empty RAM clip"
                                    if confirmed else "Port closed; current board state and RAM erasure are unconfirmed")
            self._note("disconnected", cancellation_confirmed=confirmed)
        return confirmed

    def report(self) -> dict[str, Any]:
        current_record = any(op["command"] == "record" and op["clip_generation"] == self.clip_generation
                             and op.get("terminal_event") == "completed" and op.get("recorded_samples", 0) > 0
                             for op in self.operations.values())
        owner_pass = (self.bound and not self.uncertain and self.status and self.status["state"] == "idle"
                      and self.physical_board_confirmed and current_record
                      and all(self.confirmations.get(k, {}).get("heard") is True for k in ("tone", "playback")))
        return {"schema": "vp3.audio-bench.report.v1", "generated_at": utc_now(),
                "protocol": PROTOCOL, "scope": "local_usb_bench", "port": self.port,
                "connected_at": self.connected_at, "last_observed_at": self.observed_at,
                "connection_open": not self.closed, "session_bound": self.bound,
                "outcome_unconfirmed": self.uncertain, "connection_note": self.connection_note,
                "compiled_board_profile": self.status.get("board_id") if self.status else None,
                "physical_board_revision_owner_confirmed": self.physical_board_confirmed,
                "observed_status": copy.deepcopy(self.status), "operations": copy.deepcopy(list(self.operations.values())),
                "owner_reported_checks": copy.deepcopy(self.confirmations),
                "physical_acceptance": "owner_reported_pass" if owner_pass else "unverified",
                "physical_certification": "unverified", "cloud_pairing": "not_performed",
                "live_voice": "not_tested", "raw_audio_saved": False,
                "rejected_protocol_frames": self.decoder.rejected, "history": copy.deepcopy(list(self.history))}
