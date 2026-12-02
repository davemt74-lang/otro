"""Opt-in HomeServer USB diagnostics. No capture, output or mutation commands.

The gateway credential authenticates this installation to Cloud. Existing bench
HELLO/STATUS frames identify a compatible local session, not trusted hardware.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import threading

from client_v1 import DeviceError

ROOT = Path(__file__).resolve().parents[2]
PROFILES = {"audio-starter-v1": ("controller", "microphone", "speaker", "power"),
            "screen-camera-starter-v1": ("controller", "microphone", "speaker", "display", "touch", "camera", "power")}


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


audio = _load("vp3_diagnostics_audio_bench", "tools/audio-starter/bench_protocol.py")
s31 = _load("vp3_diagnostics_s31_bench", "tools/s31-screen-camera/s31_bench.py")


class BoardUnavailable(Exception):
    """Bounded public failure; never include serial bytes, ports or secrets."""


def _part(state, code=None):
    return {"state": state, **({"error_code": code} if code else {})}


def _combine(*states):
    return next((state for state in ("error", "unavailable", "unknown") if state in states), "ready")


class AudioReader:
    profile = "audio-starter-v1"

    def __init__(self, port, *, transport_factory=None, simulated=False, timeout=1.5):
        self.port = audio.local_port(port)
        self.factory = transport_factory or audio.open_serial
        self.simulated = simulated
        self.timeout = timeout
        self.session = None

    def open(self):
        self.close()
        try:
            transport = self.factory(self.port)
            self.session = audio.BenchSession(transport, self.port)
            self.session.connect(timeout=self.timeout, attempts=1)
            if not self.session.compatible:
                raise BoardUnavailable("UNSUPPORTED_BOARD")
        except Exception:
            self.close()
            raise BoardUnavailable("BOARD_UNAVAILABLE") from None

    def read(self):
        if not self.session or not self.session.bound:
            raise BoardUnavailable("RECONNECT_REQUIRED")
        try:
            status = self.session.command("status", timeout=self.timeout)
            if not self.session.compatible:
                raise BoardUnavailable("UNSUPPORTED_BOARD")
            parts = status["components"]
            components = {"controller": _part(_combine(parts["identity"], parts["ram"])),
                          "microphone": _part(_combine(parts["adc"], parts["i2s_rx"])),
                          "speaker": _part(_combine(parts["dac"], parts["i2s_tx"])),
                          "power": _part("unknown")}
            if status["last_error"] is not None:
                components["controller"] = _part("error", "board_fault")
            return {"firmware_version": status["firmware_version"], "components": components}
        except Exception:
            self.close()
            raise BoardUnavailable("BOARD_UNAVAILABLE") from None

    def close(self):
        session, self.session = self.session, None
        if session:
            # Default bench disconnect cancels and erases RAM. A status reader
            # MUST NOT change another local operation, even during cleanup.
            session.disconnect(cancel=False)


class ScreenReader:
    profile = "screen-camera-starter-v1"

    def __init__(self, port, *, transport_factory=None, simulated=False, timeout=1.5):
        self.bench = s31.SerialBench(port, timeout=timeout, serial_factory=transport_factory)
        self.simulated = simulated

    def open(self):
        self.close()
        try:
            self.bench.__enter__()
            records = self.bench.execute("HELLO")
            if not s31.operation_succeeded("HELLO", records):
                raise BoardUnavailable("UNSUPPORTED_BOARD")
        except Exception:
            self.close()
            raise BoardUnavailable("BOARD_UNAVAILABLE") from None

    def read(self):
        # execute() can auto-HELLO after a lost boot. Do not silently bind a
        # replacement board on the same USB port: explicit reconnect is required.
        if self.bench.boot is None:
            raise BoardUnavailable("RECONNECT_REQUIRED")
        try:
            records = self.bench.execute("STATUS")
            if not s31.operation_succeeded("STATUS", records):
                raise BoardUnavailable("INVALID_STATUS")
            terminal = [event for event in records if s31.is_terminal("STATUS", event)][-1]
            flags = s31.fields(terminal["result"])
            components = {"controller": _part("error", "board_fault") if flags["fault"] == "1" else _part("ready"),
                          "power": _part("unknown")}
            for part, flag in (("microphone", "audio"), ("speaker", "audio"), ("display", "display"),
                               ("touch", "touch"), ("camera", "camera")):
                components[part] = _part("ready" if flags[flag] == "1" else "unavailable")
            return {"firmware_version": s31.FIRMWARE, "components": components}
        except Exception:
            self.close()
            raise BoardUnavailable("BOARD_UNAVAILABLE") from None

    def close(self):
        self.bench.__exit__()


class DiagnosticsBridge:
    """One explicitly selected port, profile and owner-approved installation.

    No auto-discovery or automatic reconnect. Authority is rechecked before
    serial access and publication. Any authority failure clears local readings
    and closes the port. All operations are synchronous; no late worker writes.
    """
    def __init__(self, client, source_factory):
        self.client = client
        self.factory = source_factory
        self.source = None
        self.latest = None
        self.linked = False
        self.stopped = threading.Event()

    def _authority(self):
        if self.stopped.is_set():
            self.stop()
            raise DeviceError("SESSION_REQUIRED")
        try:
            self.client.require_reporting()
        except Exception:
            self.stop()
            raise
        if self.stopped.is_set():
            self.stop()
            raise DeviceError("SESSION_REQUIRED")

    def connect(self):
        if self.source:
            raise BoardUnavailable("RECONNECT_REQUIRED")
        self._authority()
        self.source = self.factory()
        if self.source.profile not in PROFILES:
            self.stop()
            raise BoardUnavailable("UNSUPPORTED_BOARD")
        try:
            self.source.open()
            self.linked = True
        except BoardUnavailable:
            self.source.close()
            self.linked = False
        self.tick()

    def tick(self):
        self._authority()
        if not self.source:
            raise BoardUnavailable("RECONNECT_REQUIRED")
        self.latest = None
        report = None
        if self.linked:
            try:
                report = self.source.read()
            except BoardUnavailable:
                self.source.close()
                self.linked = False
        if report is None:
            report = {"firmware_version": "unavailable", "components": {
                part: _part("unavailable", "usb_disconnected") if part == "controller" else _part("unknown")
                for part in PROFILES[self.source.profile]}}
        report.update(sdk_version="vp3-homeserver-usb-diagnostics-1",
                      source="simulation" if self.source.simulated else "usb_driver",
                      board_link="unverified" if self.source.simulated else "connected" if self.linked else "disconnected")
        self._authority()  # Revocation while STATUS was in flight cannot publish.
        try:
            self.client.event("device.state.report", report)
            self.client.poll_acknowledgements()
        except Exception:
            self.stop()
            raise
        if self.stopped.is_set():
            self.stop()
            raise DeviceError("SESSION_REQUIRED")
        self.latest = report
        return report

    def reconnect(self):
        """Explicit local review of this port; starts a fresh Cloud session."""
        self._authority()
        self.latest = None
        if self.source:
            self.source.close()
        self.source = None
        self.linked = False
        try:
            self.client.open()
            self.connect()
        except Exception:
            self.stop()
            raise

    def stop(self):
        self.stopped.set()
        self.latest = None
        self.linked = False
        if self.source:
            self.source.close()
