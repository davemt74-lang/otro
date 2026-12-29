"""Isolated end-to-end tests. Only disposable certificates and invented frame data."""
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from private_channel_r7 import certificates
from app.services import studio05_route as route
from app.services.private_access_r7 import Locked


def _hex(data):
    return sha256(data).hexdigest()


class Bulk(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        vault = tempfile.TemporaryDirectory()
        cls.addClassCleanup(vault.cleanup)
        (cls.home, cls.h), (cls.phone, cls.p), (cls.other, cls.q) = certificates(Path(vault.name))

    def setUp(self):
        self.allowed = True
        self.params = dict(account="test", profile="owner", device="phoneA", recipient="homeA",
                           grant="c" * 32, lens="rear", revision="b" * 64, build="1" * 64,
                           calibration="2" * 64)
        self.frames = (b"synthetic-private-scan-A", b"synthetic-private-scan-B",
                       b"synthetic-private-scan-C" * 12345)
        self.binding = route.manifest(**self.params, frames=self.frames)
        self.box = self.inbox(self.binding)

    def inbox(self, binding):
        inbox = route.Receiver(binding, phone_pin=self.p, home_pin=self.h, authorize=lambda: self.allowed)
        self.addCleanup(inbox.cancel)
        return inbox

    def send(self, **opts):
        return route.transfer(**(dict(receiver=self.box, binding=self.binding, frames=self.frames,
                                      via="direct", home=self.home, phone=self.phone, home_pin=self.h) | opts))

    def interrupt(self, after, *, via="direct"):
        original = route._send_part

        def drop(stream, index, block, check):
            if index == after:
                # Break in the middle of an encrypted frame, after the prefix was verified.
                route._write(stream, route._HEADER.pack(index, len(block)))
                route._write(stream, block[:len(block)//2])
                stream.shutdown(socket.SHUT_RDWR)
                raise ConnectionError()
            return original(stream, index, block, check)

        with patch.object(route, "_send_part", drop):
            self.assertRaises(Locked, self.send, via=via)
        self.assertEqual(self.box._frames, list(self.frames[:after]))
        self.assertRaises(Locked, self.box.take, "0" * 64)

    def test_source_and_manifest_limits(self):
        for frames in (None, tuple(), (b"",), (b"A" * (2*1024**2 + 1),), (b"A",) * 81,
                       ("notbytes",), [memoryview(b"x")]):
            self.assertRaises(Locked, route.manifest, **self.params, frames=frames)
        for field, bad in (("account", "invalid\n"), ("profile", True), ("device", ""),
                           ("recipient", "../another"), ("revision", 2), ("grant", " "),
                           ("build", "ab"), ("calibration", False), ("lens", None)):
            self.assertRaises(Locked, replace, self.binding, **{field: bad})
        self.assertRaises(Locked, replace, self.binding, parts=((True, "0"*64),))
        self.assertRaises(Locked, self.send, frames=None)
        self.assertRaises(Locked, self.send, via="ordinary")
        self.assertRaises(Locked, self.send, via="private-relay-r7")
        self.assertRaises(Locked, self.send, via="chat")
        self.assertFalse(self.box._frames)

    def test_mtls_rejects_unenrolled_phone_and_wrong_home(self):
        # Even a second valid cert from the exact same CA cannot upload.
        for via in ("direct", "relay"):
            self.assertRaises(Locked, self.send, via=via, phone=self.other)
            self.assertRaises(Locked, self.send, via=via, home_pin=self.q)
            bad_pin = route.Receiver(self.binding, phone_pin=self.p, home_pin=self.q, authorize=lambda: True)
            self.addCleanup(bad_pin.cancel)
            self.assertRaises(Locked, self.send, via=via, receiver=bad_pin, home_pin=self.q)
            self.assertFalse(bad_pin._frames)
        self.assertFalse(self.box._frames)
        self.assertRaises(Locked, self.send, home=self.phone)
        self.assertFalse(self.box._frames)

    def test_ordinary_r7_client_protocol_cannot_open_scan(self):
        with route._wire("direct") as (left, right):
            server = threading.Thread(target=route._serve, args=(self.box, right, self.home))
            server.start()
            try:
                self.assertRaises(Locked, self.phone.wrap, left, home=False)
            finally:
                left.close()
                server.join(timeout=6)
                self.assertFalse(server.is_alive())
        self.assertFalse(self.box._frames)

    def test_mutable_source_change_is_detected_before_next_frame_leaves(self):
        source = list(map(bytearray, self.frames))
        sent = []
        snapshots = []
        send = route._send_part

        def swap(stream, index, block, check):
            sent.append(index)
            snapshots.append(block)
            send(stream, index, block, check)
            source[1][0] ^= 1

        with patch.object(route, "_send_part", swap):
            self.assertRaises(Locked, self.send, frames=source)
        self.assertEqual(sent, [0])
        self.assertEqual(snapshots, [bytes(len(source[0]))])
        self.assertEqual(source[0], self.frames[0])
        self.assertEqual(self.box._frames, [self.frames[0]])
        self.assertEqual(self.box.take(self.send()), self.frames)

    def test_relay_sees_only_tls_and_no_plaintext(self):
        # Record below TLS at the private relay boundary during this test only.
        forwarded = []
        real = route._forward

        class Tap:
            def __init__(self, sock):
                self.sock = sock

            def recv(self, size):
                packet = self.sock.recv(size)
                forwarded.append(packet)
                return packet

        with patch.object(route, "_forward", lambda src, dst, limit: real(Tap(src), dst, limit)):
            receipt = self.send(via="relay")
        trace = b"".join(forwarded)
        self.assertGreater(len(trace), sum(map(len, self.frames)))
        self.assertIn(b"vp3.studio05.scan.v1", trace)
        self.assertNotIn(b"synthetic-private-scan", trace)
        self.assertNotIn(self.binding.key(), trace)
        self.assertNotIn(bytes.fromhex(receipt), trace)
        self.assertEqual(self.box.take(receipt), self.frames)

    def test_reconnect_both_directions_skips_only_confirmed_prefix(self):
        for source, target in (("direct", "relay"), ("relay", "direct")):
            self.box = self.inbox(self.binding)
            self.interrupt(2, via=source)
            with patch.object(route, "_send_part", wraps=route._send_part) as sent:
                receipt = self.send(via=target)
                self.assertEqual([call.args[1] for call in sent.call_args_list], [2])
            self.assertEqual(self.box.take(receipt), self.frames)

    def test_opaque_relay_lost_during_transfer_then_new_direct_attempt(self):
        real = route._forward
        # Disconnect one direction of the relay itself irrespective of sender state.
        with patch.object(route, "_forward", lambda src, dst, limit: real(src, dst, min(limit, 32768))):
            self.assertRaises(Locked, self.send, via="relay")
        self.assertLess(len(self.box._frames), len(self.frames))
        receipt = self.send(via="direct")
        self.assertEqual(self.box.take(receipt), self.frames)

    def test_stale_or_changed_op_and_missing_memory_never_resume(self):
        self.interrupt(1)
        for name in self.params:
            value = "a" * 64 if name in ("build", "calibration") else "changed"
            self.assertRaises(Locked, self.send, binding=replace(self.binding, **{name: value}))
        for changed in (self.frames[:2], self.frames[1:], tuple(reversed(self.frames)),
                        (self.frames[1], *self.frames[1:]), (b"other", *self.frames[1:])):
            self.assertRaises(Locked, self.send, frames=changed)
            self.assertRaises(Locked, self.send, frames=changed,
                              binding=route.manifest(**self.params, frames=changed))
        self.assertEqual(len(self.box._frames), 1)
        self.assertRaises(Locked, self.send, frames=())
        self.box.cancel()  # Source process died. The next scan needs a new grant and manifest.
        self.assertRaises(Locked, self.send)
        self.assertFalse(self.box._frames)

    def test_corrupted_payload_out_of_order_and_length_conflict(self):
        first, *_ = self.frames
        for index, size, payload in ((1, len(first), first), (0, 2**31, b""),
                                     (0, len(first), b"X" * len(first))):
            def changed(stream, *_):
                route._write(stream, route._HEADER.pack(index, size) + payload)

            with patch.object(route, "_send_part", changed):
                self.assertRaises(Locked, self.send)
            self.assertFalse(self.box._frames)
        receipt = self.send()
        self.box._frames[0][0] ^= 1
        self.assertRaises(Locked, self.box.take, receipt)
        self.assertFalse(self.box.sweep())

    def test_lost_final_reply_retries_the_same_receipt_and_releases_once(self):
        lost = []
        write = route._write

        def cut_after_seal(stream, data):
            if self.box._receipt and data == bytes.fromhex(self.box._receipt):
                lost.append(data.hex())
                raise ConnectionResetError()
            write(stream, data)

        with patch.object(route, "_write", cut_after_seal):
            self.assertRaises(Locked, self.send)
        with patch.object(route, "_send_part", side_effect=AssertionError("unexpected resend")):
            receipt = self.send(via="relay")
            self.assertEqual(lost, [receipt])
            self.assertEqual(receipt, self.send())
        self.assertRaises(Locked, self.box.take, "e"*64)
        self.assertEqual(self.box.take(receipt), self.frames)
        self.assertRaises(Locked, self.box.take, receipt)
        self.assertRaises(Locked, self.send)

    def test_cancellation_during_receive_and_reactivation(self):
        installed = threading.Event()
        done = threading.Event()
        real = route._send_part
        failures = []

        def paused(stream, index, block, check):
            if index == 1:
                installed.set()
                self.assertTrue(done.wait(5))
            real(stream, index, block, check)

        def sending():
            try:
                self.send(via="relay")
            except Locked:
                failures.append("locked")

        with patch.object(route, "_send_part", paused):
            worker = threading.Thread(target=sending)
            worker.start()
            try:
                self.assertTrue(installed.wait(4))
                self.assertRaises(Locked, self.send)
                held = self.box._frames[0]
                self.allowed = False
                self.assertFalse(self.box.sweep())
                self.assertEqual(held, bytes(len(held)))
                self.allowed = True
            finally:
                done.set()
                worker.join(timeout=8)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, ["locked"])
        self.assertRaises(Locked, self.send)

    def test_ttl_and_authority_failure_retire_even_a_sealed_transfer(self):
        for age in (299, 300, 301):
            with patch.object(route.time, "monotonic", return_value=999):
                self.box = self.inbox(self.binding)
            with patch.object(route.time, "monotonic", return_value=1298):
                receipt = self.send()
            with patch.object(route.time, "monotonic", return_value=999 + age):
                if age < 300:
                    self.assertEqual(self.box.take(receipt), self.frames)
                else:
                    self.assertRaises(Locked, self.box.take, receipt)
                    self.assertFalse(self.box._frames)
            self.assertFalse(self.box.sweep())
        for failure in (False, None, 1, "ok"):
            self.allowed = failure
            self.assertRaises(Locked, self.inbox, self.binding)
        self.allowed = True
        self.box = self.inbox(self.binding)
        receipt = self.send()
        self.box._authorize = lambda: 1/0
        self.assertRaises(Locked, self.box.take, receipt)
        self.assertFalse(self.box._frames)

    def test_sleep_and_wall_clock_rollback_expire_paused_transfers(self):
        for invalid in (1001, 1300, 1301):
            with patch.object(route.time, "time", return_value=1000):
                self.box = self.inbox(self.binding)
                self.interrupt(1)
            with patch.object(route.time, "time", return_value=1299):
                self.assertTrue(self.box.sweep())
            with patch.object(route.time, "time", return_value=invalid):
                self.assertFalse(self.box.sweep())
            self.assertFalse(self.box._frames)
            with patch.object(route.time, "time", return_value=1299):
                self.assertRaises(Locked, self.send)

    def test_cancel_while_authority_lookup_is_blocked(self):
        entered, release = threading.Event(), threading.Event()

        def wait():
            entered.set()
            return release.wait(4)

        self.interrupt(1)
        self.box._authorize = wait
        sweeps = []
        thread = threading.Thread(target=lambda: sweeps.append(self.box.sweep()))
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.box.cancel()
        finally:
            release.set()
            thread.join(timeout=5)
        self.assertEqual(sweeps, [False])
        self.assertFalse(self.box._frames)

    def test_80_by_two_mib_pause_cancel_and_resume(self):
        # Identical sizes, distinct content. This is temporary transport only.
        self.frames = tuple(bytes([i + 1]) * (2*1024**2) for i in range(80))
        expected = tuple((len(b), _hex(b)) for b in self.frames)
        self.binding = route.manifest(**self.params, frames=self.frames)
        self.assertEqual(self.binding.parts, expected)
        self.box = self.inbox(self.binding)
        self.interrupt(79)
        held = tuple(self.box._frames)
        self.box.cancel()
        self.assertTrue(all(b == bytes(len(b)) for b in held))
        self.assertFalse(self.box.sweep())
        self.assertRaises(Locked, self.send, via="relay")
        del held
        self.binding = replace(self.binding, grant="d"*32)
        self.box = self.inbox(self.binding)
        self.interrupt(79, via="relay")
        receipt = self.send(via="direct")
        self.assertEqual(receipt, self.send(via="relay"))
        received = self.box.take(receipt)
        self.assertEqual(tuple((len(b), _hex(b)) for b in received), expected)
        for frame in received:
            frame[:] = bytes(len(frame))


if __name__ == "__main__":
    unittest.main()
