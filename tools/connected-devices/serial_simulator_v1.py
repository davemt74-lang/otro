"""Explicit fake USB boards. Exercises the real retained bench wire parsers."""
import json
import uuid


class SerialSimulator:
    def __init__(self, profile):
        self.profile = profile
        self.boot = uuid.uuid4().hex
        self.identity = "audio-" + uuid.uuid4().hex
        self.buffer = bytearray()
        self.requests = []
        self.closed = False
        self.disconnected = False
        self.fault = None
        self.sequence = 0

    def reset_input_buffer(self):
        self.buffer.clear()

    def read(self, size):
        if self.closed or self.disconnected:
            raise OSError("SIMULATED_DISCONNECT")
        count = min(size, 37, len(self.buffer))
        result = bytes(self.buffer[:count])
        del self.buffer[:count]
        return result

    def close(self):
        self.closed = True
        self.buffer.clear()

    def write(self, data):
        if self.closed or self.disconnected:
            raise OSError("SIMULATED_DISCONNECT")
        if self.profile == "audio-starter-v1":
            request = json.loads(data)
            command = request["command"]
            self.requests.append(command)
            if command not in {"hello", "status"}:
                raise AssertionError("Diagnostics attempted a physical mutation")
            parts = {part: "ready" for part in ("identity", "ram", "adc", "dac", "i2s_rx", "i2s_tx")}
            if self.fault:
                parts[self.fault] = "error"
            status = {"board_id": "espressif.lyrat-mini.1_2", "firmware_version": "0.1.0",
                      "device_id": self.identity, "boot_id": self.boot, "state": "idle", "operation_id": None,
                      "last_command_sequence": 0, "recorded_samples": 0, "recorded_bytes": 0,
                      "sample_rate_hz": 16000, "sample_bits": 16, "channels": 1, "max_record_ms": 5000,
                      "recording_available": False, "components": parts, "last_error": None}
            reply = {"protocol": "vp3.audio-bench.v1", "type": "response", "id": request["id"],
                     "command": command, "boot_id": self.boot, "ok": True, "error": None, "status": status}
            self.buffer.extend(json.dumps(reply).encode() + b"\n")
        else:
            fields = data.decode("ascii").strip().split("|")
            _, request, command = fields[:3]
            self.requests.append(command)
            if command not in {"HELLO", "STATUS"}:
                raise AssertionError("Diagnostics attempted a physical mutation")
            self.sequence += 1
            result = "board=espressif.s31-korvo-1.1_1;firmware=0.3.1;last=0" if command == "HELLO" else \
                ";".join(f"{key}={0 if self.fault == key else 1}" for key in ("display", "touch", "audio", "camera")) + ";busy=0;clip=0;last=0;fault=0"
            self.buffer.extend(f"VP3|vp3.s31-bench.v3|{self.boot.upper()}|{request}|{command}|{self.sequence}|{result}\n".encode())
        return len(data)
