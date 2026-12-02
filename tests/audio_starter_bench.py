"""Behavioral USB bench tests; no physical microphone/speaker acceptance claims."""
from __future__ import annotations

import copy
import contextlib
import io
import json
import os
import select
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "audio-starter"))

import bench
import bench_protocol as bp


def status(**updates):
    value = {"board_id": bp.BOARD_ID, "firmware_version": bp.FIRMWARE_VERSION,
             "device_id": "audio-" + "a" * 32, "boot_id": "b" * 32, "state": "idle", "operation_id": None,
             "last_command_sequence": 0, "recorded_samples": 0, "recorded_bytes": 0,
             "sample_rate_hz": 16000, "sample_bits": 16, "channels": 1, "max_record_ms": 5000,
             "recording_available": False, "components": {name: "ready" for name in sorted(bp.COMPONENTS)}, "last_error": None}
    value.update(updates)
    return value


def reply(request, value, error=None):
    return {"protocol": bp.PROTOCOL, "type": "response", "id": request["id"], "command": request["command"],
            "boot_id": value["boot_id"], "ok": error is None, "error": error, "status": copy.deepcopy(value)}


def event(kind, operation, value):
    return {"protocol": bp.PROTOCOL, "type": "event", "event": kind, "boot_id": value["boot_id"],
            "operation_id": operation, "status": copy.deepcopy(value)}


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class FakeSerial:
    def __init__(self, *, chunk=29, auto_finish=True):
        self.buffer = bytearray()
        self.requests = []
        self.value = status()
        self.clock = Clock()
        self.chunk = chunk
        self.auto_finish = auto_finish
        self.closed = False
        self.fail_read = False
        self.handler = None

    def enqueue(self, *values):
        for value in values:
            self.buffer.extend(json.dumps(value, separators=(",", ":")).encode("ascii") + b"\n")

    def read(self, amount):
        self.clock.now += 0.0005
        if self.fail_read:
            raise OSError("cable removed")
        take = min(amount, self.chunk, len(self.buffer))
        result = bytes(self.buffer[:take])
        del self.buffer[:take]
        return result

    def write(self, data):
        request = json.loads(data)
        self.requests.append(request)
        if self.handler and self.handler(request):
            return len(data)
        command = request["command"]
        if command in bp.MUTATIONS:
            self.value["last_command_sequence"] = request["command_sequence"]
        if command in bp.OPERATIONS:
            self.value.update(state={"record": "recording", "play": "playing", "tone": "tone"}[command],
                              operation_id=request["id"], recording_available=False)
            if command == "record":
                self.value.update(recorded_samples=0, recorded_bytes=0)
            self.enqueue(reply(request, self.value), event("started", request["id"], self.value))
            if self.auto_finish:
                self.finish("completed", command, request["id"], request.get("duration_ms", 1000))
        elif command in {"stop", "cancel", "clear"}:
            operation = self.value["operation_id"]
            if operation:
                self.value["state"] = "stopping"
                self.enqueue(reply(request, self.value))
                self.finish("cancelled" if command == "cancel" else "stopped", command, operation)
            else:
                if command in {"cancel", "clear"}:
                    self.value.update(recorded_samples=0, recorded_bytes=0, recording_available=False)
                self.enqueue(reply(request, self.value))
        else:
            self.enqueue(reply(request, self.value))
        return len(data)

    def finish(self, outcome, command, operation, duration=1000):
        if command == "record":
            self.value.update(recorded_samples=duration * 16, recorded_bytes=duration * 32)
        elif outcome == "cancelled":
            self.value.update(recorded_samples=0, recorded_bytes=0)
        self.value.update(state="idle", operation_id=None, recording_available=self.value["recorded_samples"] > 0)
        self.enqueue(event(outcome, operation, self.value))

    def close(self):
        self.closed = True


class BenchProtocolTests(unittest.TestCase):
    def connected(self, **kwargs):
        fake = FakeSerial(**kwargs)
        session = bp.BenchSession(fake, "COM7", clock=fake.clock)
        session.connect(timeout=0.3, attempts=1)
        return fake, session

    def operation(self, session, command, **kwargs):
        session.command(command, timeout=0.3, **kwargs)
        identity = next(reversed(session.operations))
        return session.wait_for_operation(identity, timeout=0.3)

    def test_fragmented_handshake_is_readonly(self):
        fake = FakeSerial(chunk=1)
        fake.buffer.extend(b"rst:0x1 (POWERON_RESET)\r\nboot:0x13\r\n")
        session = bp.BenchSession(fake, "COM7", clock=fake.clock)
        session.connect(timeout=1, attempts=1)
        self.assertTrue(session.compatible)
        self.assertEqual([request["command"] for request in fake.requests], ["hello"])
        self.assertNotIn("boot_id", fake.requests[0])
        self.assertNotIn("command_sequence", fake.requests[0])

    def test_record_play_tone_are_explicit_and_version_fenced(self):
        fake, session = self.connected()
        record = self.operation(session, "record", duration_ms=100)
        self.assertEqual(record["recorded_samples"], 1600)
        self.operation(session, "play")
        session.confirm_heard("playback", True)
        self.operation(session, "tone")
        session.confirm_heard("tone", True)
        session.physical_board_confirmed = True
        result = session.report()
        self.assertEqual(result["physical_acceptance"], "owner_reported_pass")
        self.assertEqual(result["physical_certification"], "unverified")
        self.assertFalse(result["raw_audio_saved"])
        self.assertEqual([r["command_sequence"] for r in fake.requests if r["command"] in bp.MUTATIONS], [1, 2, 3])
        self.assertTrue(all(r.get("boot_id") == session.boot_id for r in fake.requests[1:]))
        session._fail_connection("Cable disconnected; current state unconfirmed")
        self.assertEqual(session.report()["physical_acceptance"], "unverified")
        self.assertTrue(session.report()["owner_reported_checks"]["tone"]["heard"])

    def test_existing_handshake_cannot_rebind_a_session_with_old_assessments(self):
        fake, session = self.connected()
        with self.assertRaises(bp.BenchError):
            session.command("hello")
        self.assertEqual(len(fake.requests), 1)

    def test_unknown_firmware_and_wrong_board_remain_readonly(self):
        for field, value in (("firmware_version", "9.9.9"), ("board_id", "other.board")):
            with self.subTest(field=field):
                fake = FakeSerial()
                fake.value[field] = value
                session = bp.BenchSession(fake, "COM7", clock=fake.clock)
                session.connect(timeout=0.3, attempts=1)
                self.assertFalse(session.compatible)
                with self.assertRaises(bp.BenchError):
                    session.command("tone")
                session.command("status", timeout=0.3)
                self.assertEqual([r["command"] for r in fake.requests], ["hello", "status"])

    def test_duplicate_unknown_nonascii_oversized_and_fragmented_frames(self):
        parser = bp.JsonLines()
        valid = reply({"id": "r1", "command": "hello"}, status())
        encoded = json.dumps(valid).encode("ascii") + b"\n"
        self.assertEqual(parser.feed(encoded[:17]), [])
        self.assertEqual(parser.feed(encoded[17:])[0]["id"], "r1")
        wrong = copy.deepcopy(valid)
        wrong["unexpected"] = True
        self.assertEqual(parser.feed(json.dumps(wrong).encode() + b"\n"), [])
        self.assertEqual(parser.feed(b'{"protocol":"x","protocol":"y"}\n'), [])
        self.assertEqual(parser.feed(b'\xff\n'), [])
        self.assertEqual(parser.feed(b"{" + b"x" * 5000), [])
        self.assertLessEqual(len(parser.buffer), bp.MAX_REPLY_BYTES)
        self.assertEqual(parser.feed(b"\n" + encoded), [valid])
        self.assertEqual(parser.rejected, 4)

    def test_invalid_status_cannot_become_ready(self):
        for changes in ({"last_command_sequence": True}, {"recorded_samples": 80001, "recorded_bytes": 160002},
                        {"recorded_bytes": 4}, {"recording_available": True}, {"sample_rate_hz": 48000},
                        {"device_id": None}, {"state": "recording"}, {"operation_id": "orphan"}):
            with self.subTest(changes=changes), self.assertRaises(bp.ProtocolError):
                bp.validate_status(status(**changes))
        broken = status(device_id=None, state="error")
        broken["components"]["identity"] = "error"
        self.assertIsNone(bp.validate_status(broken)["device_id"])

    def test_mutation_timeout_is_never_replayed_and_status_reconciles_cancel(self):
        fake, session = self.connected(auto_finish=False)
        def lose_ack(request):
            if request["command"] != "record":
                return False
            fake.value.update(state="recording", operation_id=request["id"], last_command_sequence=request["command_sequence"])
            return True
        fake.handler = lose_ack
        with self.assertRaises(bp.CommandTimeout):
            session.command("record", duration_ms=100, timeout=0.02)
        self.assertTrue(session.uncertain)
        with self.assertRaises(bp.BenchError):
            session.command("cancel")
        session.command("status", timeout=0.3)
        self.assertFalse(session.uncertain)
        session.command("cancel", timeout=0.3)
        while fake.buffer:
            session.poll()
        self.assertEqual([r["command"] for r in fake.requests], ["hello", "record", "status", "cancel"])
        self.assertEqual(fake.requests[-1]["command_sequence"], 2)
        self.assertEqual(session.status["state"], "idle")

    def test_status_timeout_disables_controls_until_reconciled(self):
        fake, session = self.connected()
        fake.handler = lambda request: request["command"] == "status"
        with self.assertRaises(bp.CommandTimeout):
            session.command("status", timeout=0.01)
        with self.assertRaises(bp.BenchError):
            session.command("tone")
        fake.handler = None
        session.command("status", timeout=0.3)
        self.assertFalse(session.uncertain)

    def test_unknown_and_stale_replies_do_not_bind(self):
        fake, session = self.connected()
        fake.enqueue(reply({"id": "old", "command": "status"}, status(last_command_sequence=99)))
        fake.enqueue(event("completed", "unrequested", status(last_command_sequence=100)))
        session.command("status", timeout=0.3)
        self.assertEqual(session.status["last_command_sequence"], 0)
        self.assertEqual(len(session.operations), 0)

    def test_reboot_response_requires_new_handshake(self):
        fake, session = self.connected()
        fake.value["boot_id"] = "c" * 32
        with self.assertRaises(bp.Disconnected):
            session.command("status", timeout=0.3)
        self.assertFalse(session.bound)
        with self.assertRaises(bp.BenchError):
            session.command("tone")

    def test_first_terminal_event_wins_before_ack(self):
        fake, session = self.connected(chunk=512)
        def before_ack(request):
            if request["command"] != "tone":
                return False
            active = status(state="tone", operation_id=request["id"], last_command_sequence=1)
            ended = status(last_command_sequence=1)
            fake.enqueue(event("started", request["id"], active), event("error", request["id"], ended),
                         event("completed", request["id"], ended), reply(request, active))
            return True
        fake.handler = before_ack
        session.command("tone", timeout=0.3)
        operation = session.operations[next(reversed(session.operations))]
        self.assertEqual(operation["terminal_event"], "error")
        self.assertEqual(session.status["state"], "idle")
        with self.assertRaises(bp.BenchError):
            session.confirm_heard("tone", True)

    def test_latest_cancelled_attempt_cannot_reuse_heard_confirmation(self):
        fake, session = self.connected()
        self.operation(session, "tone")
        session.confirm_heard("tone", True)
        fake.auto_finish = False
        session.command("tone", timeout=0.3)
        session.command("cancel", timeout=0.3)
        while fake.buffer:
            session.poll()
        with self.assertRaises(bp.BenchError):
            session.confirm_heard("tone", True)
        self.assertNotIn("tone", session.confirmations)

    def test_new_recording_invalidates_old_playback_assessment(self):
        fake, session = self.connected()
        self.operation(session, "record", duration_ms=100)
        self.operation(session, "play")
        session.confirm_heard("playback", True)
        self.operation(session, "record", duration_ms=200)
        self.assertNotIn("playback", session.confirmations)
        with self.assertRaises(bp.BenchError):
            session.confirm_heard("playback", True)

    def test_rejected_valid_sequence_is_consumed_without_retry(self):
        fake, session = self.connected()
        def reject(request):
            if request["command"] != "tone":
                return False
            fake.value["last_command_sequence"] = request["command_sequence"]
            fake.enqueue(reply(request, fake.value, {"code": "BUSY", "message": "Device busy"}))
            return True
        fake.handler = reject
        with self.assertRaises(bp.CommandRejected):
            session.command("tone", timeout=0.3)
        session.command("cancel", timeout=0.3)
        self.assertEqual(fake.requests[-1]["command_sequence"], 2)

    def test_capture_bounds_and_bool_rejected_before_io(self):
        fake, session = self.connected()
        for value in (None, 0, 99, 5001, True, 500.0):
            with self.subTest(value=value), self.assertRaises(bp.BenchError):
                session.command("record", duration_ms=value)
        self.assertEqual(len(fake.requests), 1)

    def test_disconnect_does_not_infer_erasure_after_cable_loss(self):
        fake, session = self.connected(auto_finish=False)
        session.command("record", duration_ms=100, timeout=0.3)
        fake.fail_read = True
        with self.assertRaises(bp.Disconnected):
            session.poll()
        self.assertFalse(session.disconnect(timeout=0.02))
        self.assertTrue(session.report()["outcome_unconfirmed"])
        self.assertIn("unconfirmed", session.connection_note)

    def test_disconnect_requires_idle_quiescence_not_error_empty_clip(self):
        fake, session = self.connected()
        fake.value.update(state="error", last_error={"code": "QUIESCE_FAILED", "message": "Mute failed"})
        self.assertFalse(session.disconnect(timeout=0.1))
        self.assertTrue(session.uncertain)

    def test_cli_cancel_terminal_quiesce_failure_is_nonzero_and_reported(self):
        fake = FakeSerial(chunk=512, auto_finish=False)
        fake.value.update(state="recording", operation_id="inherited-capture", last_command_sequence=1)
        def fail_cancel(request):
            if request["command"] != "cancel":
                return False
            fake.value.update(state="stopping", last_command_sequence=request["command_sequence"])
            fake.enqueue(reply(request, fake.value))
            fake.value.update(state="error", operation_id=None,
                              last_error={"code": "QUIESCE_FAILED", "message": "Mute failed"})
            fake.enqueue(event("error", "inherited-capture", fake.value))
            return True
        fake.handler = fail_cancel
        output, errors = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "failure.json"
            with patch.object(bench, "open_serial", return_value=fake), contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                result = bench.main(["cancel", "--port", "COM7", "--report", str(destination)])
            self.assertEqual(result, 2)
            self.assertIn("quiescence is unconfirmed", errors.getvalue())
            self.assertEqual(json.loads(destination.read_text())["observed_status"]["last_error"]["code"], "QUIESCE_FAILED")
        self.assertEqual([request["command"] for request in fake.requests], ["hello", "cancel"])

    def test_explicit_disconnect_waits_for_cancelled_terminal(self):
        fake, session = self.connected(auto_finish=False)
        session.command("record", duration_ms=100, timeout=0.3)
        self.assertTrue(session.disconnect(timeout=0.3))
        self.assertTrue(fake.closed)
        self.assertEqual(fake.requests[-1]["command"], "cancel")

    def test_local_ports_only_and_no_default(self):
        for value in (None, "", "rfc2217://host:23", "socket://localhost:80", "/tmp/recording", "/dev/../tmp/file", "COM0", "COM3;echo bad"):
            with self.subTest(port=value), self.assertRaises(bp.BenchError):
                bp.local_port(value)
        self.assertEqual(bp.local_port("com12"), "COM12")
        self.assertEqual(bp.local_port("/dev/pts/12"), "/dev/pts/12")

    def test_transport_sets_control_lines_before_open(self):
        calls = []
        class SerialStub:
            def __init__(self, **kwargs):
                calls.append(("construct", kwargs))
            def __setattr__(self, key, value):
                calls.append((key, value))
                object.__setattr__(self, key, value)
            def open(self):
                calls.append(("open", self.port, self.dtr, self.rts))
            def close(self):
                pass
        import serial
        with patch.object(serial, "Serial", SerialStub):
            bp.open_serial("COM6")
        self.assertIsNone(calls[0][1]["port"])
        self.assertEqual(calls[-1], ("open", "COM6", False, False))

    def test_worker_completion_survives_bounded_queue_pressure(self):
        worker = bench.BenchWorker(start=False)
        token = worker.send("connect", port="COM7")
        self.assertEqual(token, 1)
        worker.completed_job = token
        worker.snapshot(complete=True)
        for _ in range(100):
            worker.snapshot()
        self.assertLessEqual(worker.outbox.qsize(), 32)
        snapshots = []
        while not worker.outbox.empty():
            snapshots.append(worker.outbox.get_nowait())
        self.assertTrue(all(value["completed_job"] == token for value in snapshots))
        with self.assertRaises(bp.BenchError):
            worker.send("tone")

    def closing_worker(self, *, auto_finish=True):
        fake = FakeSerial(auto_finish=auto_finish)
        worker = bench.BenchWorker(transport_factory=lambda port: fake, start=False)
        return fake, worker

    def test_close_before_queued_record_dispatch_starts_no_media(self):
        fake, worker = self.closing_worker()
        worker.execute("connect", {"port": "COM7"})
        worker.send("record", duration_ms=100)
        worker.request_close()
        _, command, values = worker.inbox.get_nowait()
        with self.assertRaises(bp.BenchError):
            worker.execute(command, values)
        self.assertEqual([r["command"] for r in fake.requests], ["hello"])
        self.assertIsNone(worker.session.pending)

    def test_close_before_port_open_does_not_connect(self):
        fake, worker = self.closing_worker()
        worker.request_close()
        with self.assertRaises(bp.BenchError):
            worker.execute("connect", {"port": "COM7"})
        self.assertEqual(fake.requests, [])
        self.assertIsNone(worker.session)

    def test_close_after_request_preparation_still_blocks_media_write(self):
        fake, worker = self.closing_worker()
        worker.execute("connect", {"port": "COM7"})
        original_note = worker.session._note
        def closing_note(kind, **fields):
            original_note(kind, **fields)
            if kind == "request" and fields.get("command") == "tone":
                worker.request_close()
        worker.session._note = closing_note
        with self.assertRaises(bp.BenchError):
            worker.execute("tone", {})
        self.assertEqual([r["command"] for r in fake.requests], ["hello"])
        self.assertIsNone(worker.session.pending)
        self.assertFalse(worker.session.uncertain)

    def test_close_preserves_cancel_and_terminal_cleanup_of_active_recording(self):
        fake, worker = self.closing_worker(auto_finish=False)
        worker.execute("connect", {"port": "COM7"})
        worker.execute("record", {"duration_ms": 100})
        worker.request_close()
        worker.execute("shutdown", {})
        self.assertEqual([r["command"] for r in fake.requests], ["hello", "record", "cancel"])
        self.assertTrue(worker.session.closed)
        self.assertFalse(worker.session.uncertain)
        self.assertEqual(worker.session.status["recorded_samples"], 0)
        self.assertEqual(worker.session.status["state"], "idle")

    def test_full_queue_cannot_lose_shutdown_intent(self):
        fake, worker = self.closing_worker()
        worker.execute("connect", {"port": "COM7"})
        worker.send("record", duration_ms=100)
        with self.assertRaises(bp.BenchError):
            worker.send("shutdown")
        _, command, values = worker.inbox.get_nowait()
        with self.assertRaises(bp.BenchError):
            worker.execute(command, values)
        worker.execute("shutdown", {})
        self.assertEqual([r["command"] for r in fake.requests], ["hello", "cancel"])
        self.assertTrue(worker.session.closed)

    def test_report_has_no_audio_or_raw_protocol_and_preserves_existing_file(self):
        fake, session = self.connected()
        self.operation(session, "record", duration_ms=100)
        report = session.report()
        self.assertEqual(report["physical_acceptance"], "unverified")
        self.assertNotIn("raw", " ".join(report.keys()).replace("raw_audio_saved", ""))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "package"
            root.mkdir()
            with self.assertRaises(bp.BenchError):
                bench.export_report(root / "report.json", report, root=root)
            target = Path(temporary) / "report.json"
            bench.export_report(target, report, root=root)
            with self.assertRaises(bp.BenchError):
                bench.export_report(target, report, root=root)
            self.assertEqual(json.loads(target.read_text())["schema"], "vp3.audio-bench.report.v1")

    @unittest.skipUnless(os.name == "posix", "POSIX PTY verifies the real pyserial host boundary")
    def test_real_pyserial_fragmented_pty_handshake_and_tone(self):
        import pty
        master, slave = pty.openpty()
        path = os.ttyname(slave)
        done = threading.Event()
        requests = []
        errors = []
        def emulate():
            buffer = bytearray()
            state = status()
            try:
                while not done.is_set():
                    if not select.select([master], [], [], 0.05)[0]:
                        continue
                    buffer.extend(os.read(master, 1024))
                    while b"\n" in buffer:
                        line, _, rest = buffer.partition(b"\n")
                        buffer[:] = rest
                        request = json.loads(line)
                        requests.append(request)
                        messages = []
                        if request["command"] == "tone":
                            state.update(state="tone", operation_id=request["id"], last_command_sequence=1)
                            messages.append(reply(request, state))
                            state.update(state="idle", operation_id=None)
                            messages.append(event("completed", request["id"], state))
                        else:
                            messages.append(reply(request, state))
                        for message in messages:
                            wire = json.dumps(message, separators=(",", ":")).encode() + b"\n"
                            for index in range(0, len(wire), 23):
                                os.write(master, wire[index:index + 23])
            except Exception as exc:
                if not done.is_set():
                    errors.append(exc)
        thread = threading.Thread(target=emulate, daemon=True)
        thread.start()
        session = None
        try:
            session = bp.BenchSession(bp.open_serial(path), path)
            session.connect(timeout=2, attempts=1)
            session.command("tone", timeout=2)
            result = session.wait_for_operation(next(reversed(session.operations)), timeout=2)
            self.assertEqual(result["terminal_event"], "completed")
            self.assertEqual([value["command"] for value in requests], ["hello", "tone"])
            self.assertFalse(errors)
        finally:
            done.set()
            if session:
                session.disconnect(cancel=False)
            thread.join(timeout=1)
            os.close(master)
            os.close(slave)


if __name__ == "__main__":
    unittest.main(verbosity=2)
