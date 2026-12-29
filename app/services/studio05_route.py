"""Private, synthetic scan rehearsal over a dedicated mutual TLS bulk stream.

Only process-local pairs are supported. No port, address, existing R7 bridge,
shared relay, capture command or writer. The trusted coordinator supplies the
approved manifest, both peer pins and a thread-safe current-grant check. It
owns the source buffers and must cancel on loss of source or on dismissal.
After one successful take() the coordinator also owns the destination buffers.
"""
from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
import re
import secrets
import socket
import ssl
import struct
import threading
import time

from .private_access_r7 import Locked, digest, encode, require
from .private_channel_r7 import Endpoint


_PROTOCOL = "vp3.studio05.scan.v1"
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_HEX = re.compile(r"[0-9a-f]{64}")
_LIMIT = 2 * 1024**2
_COUNT = 80
_HEADER = struct.Struct("!BI")


def _hash(value):
    return type(value) is str and _HEX.fullmatch(value) is not None


def _parts(frames):
    require(type(frames) in (tuple, list) and 0 < len(frames) <= _COUNT)
    require(all(type(b) in (bytes, bytearray) and 0 < len(b) <= _LIMIT for b in frames))
    return tuple((len(b), digest(b)) for b in frames)


@dataclass(frozen=True, repr=False)
class Binding:
    account: str
    profile: str
    device: str
    recipient: str
    revision: str
    lens: str
    grant: str
    build: str
    calibration: str
    parts: tuple[tuple[int, str], ...]

    def __post_init__(self):
        for value in (self.account, self.profile, self.device, self.recipient, self.revision,
                      self.lens, self.grant):
            require(type(value) is str and _IDENTIFIER.fullmatch(value))
        require(_hash(self.build) and _hash(self.calibration))
        require(type(self.parts) is tuple and 0 < len(self.parts) <= _COUNT)
        for item in self.parts:
            require(type(item) is tuple and len(item) == 2 and type(item[0]) is int
                    and 0 < item[0] <= _LIMIT and _hash(item[1]))

    def key(self):
        return bytes.fromhex(digest(encode([_PROTOCOL, asdict(self)])))


def manifest(*, account, profile, device, recipient, revision, lens, grant, build, calibration, frames):
    """The trusted grant issuer must approve this exact ordered inventory."""
    return Binding(account, profile, device, recipient, revision, lens, grant, build,
                   calibration, _parts(frames))


def _wipe(block):
    block[:] = bytes(len(block))


class Receiver:
    """One isolated transfer, in memory. A receipt grants no retention rights.

    The coordinator also calls sweep() on idle expiry and cancel() when
    authority is withdrawn. Disconnection alone leaves a resumable prefix.
    """
    def __init__(self, binding, *, phone_pin, home_pin, authorize):
        require(type(binding) is Binding and callable(authorize))
        require(_hash(phone_pin) and _hash(home_pin) and phone_pin != home_pin)
        self._binding = binding
        self._key = binding.key()
        self._phone_pin = phone_pin
        self._home_pin = home_pin
        self._authorize = authorize
        self._start = self._last = (time.monotonic(), time.time())
        self._guard = threading.RLock()
        self._busy = threading.Lock()
        self._frames = []
        self._receipt = None
        self._active = True
        self._check()

    def cancel(self):
        with self._guard:
            self._active = False
            self._receipt = None
            while self._frames:
                _wipe(self._frames.pop())

    def _live(self):
        # Under the receiver lock. Either an elapsed monotonic deadline,
        # sleep across a UTC deadline or a backward clock retires the handle.
        require(self._active)
        now = (time.monotonic(), time.time())
        if not all(previous <= t < start + 300 for previous, t, start
                   in zip(self._last, now, self._start)):
            self.cancel()
            raise Locked()
        self._last = now

    def _check(self):
        with self._guard:
            self._live()
        # Never hold a receiver lock while consulting an external authority.
        # A revoker can synchronously cancel even during a grant lookup.
        try:
            require(self._authorize() is True)
        except Exception:
            self.cancel()
            raise Locked() from None
        with self._guard:
            self._live()

    def sweep(self):
        try:
            self._check()
        except Locked:
            return False
        return True

    def _accept(self, index, data):
        require((len(data), digest(data)) == self._binding.parts[index])
        self._check()
        with self._guard:
            self._live()
            require(self._receipt is None and index == len(self._frames))
            self._frames.append(data)

    def _seal(self):
        self._check()
        with self._guard:
            self._live()
            require(len(self._frames) == len(self._binding.parts))
            if self._receipt is None:
                self._receipt = secrets.token_hex(32)
            return bytes.fromhex(self._receipt)

    def take(self, receipt):
        """Consume once on HomeServer only. The wire never returns frames."""
        require(self._busy.acquire(blocking=False))
        try:
            self._check()
            with self._guard:
                self._live()
                require(_hash(receipt) and self._receipt is not None
                        and secrets.compare_digest(receipt, self._receipt))
                payload = tuple(self._frames)
            try:
                require(_parts(payload) == self._binding.parts)
            except Locked:
                self.cancel()
                raise
            self._check()
            with self._guard:
                self._live()
                self._frames.clear()
                self.cancel()
                return payload
        finally:
            self._busy.release()


@contextmanager
def _tls(raw, endpoint, *, home, peer):
    require(type(endpoint) is Endpoint and _hash(peer))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if home else ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.options |= ssl.OP_NO_COMPRESSION | ssl.OP_NO_TICKET
    if home:
        ctx.num_tickets = 0
    ctx.set_alpn_protocols([_PROTOCOL])
    ctx.load_verify_locations(cafile=endpoint.trust_root)
    ctx.load_cert_chain(endpoint.certificate, endpoint.key)
    raw.settimeout(4)
    with ctx.wrap_socket(raw, server_side=home,
                         server_hostname=None if home else "vp3-home.invalid") as stream:
        certificate = stream.getpeercert(binary_form=True)
        require(stream.selected_alpn_protocol() == _PROTOCOL and certificate
                and secrets.compare_digest(digest(certificate), peer))
        yield stream


def _read(stream, size, check):
    """Read only the length already approved by the local manifest."""
    data = bytearray(size)
    pos = 0
    deadline = time.monotonic() + 5
    try:
        while pos < size:
            check()
            require(time.monotonic() < deadline)
            stream.settimeout(.25)
            try:
                count = stream.recv_into(memoryview(data)[pos:])
            except TimeoutError:
                continue
            require(count)
            pos += count
        check()
        return data
    except BaseException:
        _wipe(data)
        raise


def _write(stream, data):
    stream.settimeout(5)
    stream.sendall(data)


def _serve(receiver, raw, home):
    """Fixed binary dialogue. No paths, general RPC, filenames or peer grants."""
    with raw:
        try:
            with _tls(raw, home, home=True, peer=receiver._phone_pin) as stream:
                check = receiver._check
                require(_read(stream, 32, check) == receiver._key)
                with receiver._guard:
                    receiver._live()
                    first = len(receiver._frames)
                _write(stream, receiver._key + bytes([first]))
                for index in range(first, len(receiver._binding.parts)):
                    size, _ = receiver._binding.parts[index]
                    require(_read(stream, _HEADER.size, check) == _HEADER.pack(index, size))
                    data = _read(stream, size, check)
                    try:
                        receiver._accept(index, data)
                    except BaseException:
                        _wipe(data)
                        raise
                    _write(stream, bytes([index + 1]))
                require(_read(stream, 32, check) == receiver._key)
                _write(stream, receiver._seal())
        except Exception:
            # No peer, certificate, manifest, grant or payload details in logs.
            return


def _send_part(stream, index, block, check):
    _write(stream, _HEADER.pack(index, len(block)))
    view = memoryview(block)
    for start in range(0, len(view), 65536):
        check()
        _write(stream, view[start:start + 65536])


def _send(raw, phone, home_pin, binding, frames, check):
    with _tls(raw, phone, home=False, peer=home_pin) as stream:
        check()
        key = binding.key()
        _write(stream, key)
        state = _read(stream, 33, check)
        require(state[:32] == key and state[32] <= len(frames))
        for index in range(state[32], len(frames)):
            source = frames[index]
            if type(source) is bytearray:
                # Mutable capture buffers can change while a previous part is
                # in flight. Approve a single bounded snapshot before sending.
                with memoryview(source) as view:
                    require(len(view) == binding.parts[index][0])
                    block = bytearray(view)
                try:
                    require(digest(block) == binding.parts[index][1])
                    _send_part(stream, index, block, check)
                finally:
                    _wipe(block)
            else:
                _send_part(stream, index, source, check)
            require(_read(stream, 1, check) == bytes([index + 1]))
        check()
        _write(stream, key)
        return _read(stream, 32, check).hex()


def _forward(source, target, quota):
    """One direction of the scan-only opaque test relay, bounded to 32 KiB in flight."""
    try:
        while quota > 0:
            packet = source.recv(min(32768, quota))
            if not packet:
                break
            target.sendall(packet)
            quota -= len(packet)
    except OSError:
        pass
    finally:
        with suppress(OSError):
            target.shutdown(socket.SHUT_WR)


def _pair():
    # Require native local sockets. Never let a TCP-emulating socketpair open a port.
    import _socket
    require(hasattr(_socket, "socketpair") and hasattr(socket, "AF_UNIX"))
    return socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)


@contextmanager
def _wire(via):
    left, other = _pair()
    with left, other:
        if via == "direct":
            yield left, other
            return
        require(via == "relay")
        back, right = _pair()
        with back, right:
            other.settimeout(6)
            back.settimeout(6)
            threads = []
            try:
                for args in ((other, back, _COUNT * _LIMIT + 4 * 1024**2), (back, other, 1024**2)):
                    worker = threading.Thread(target=_forward, args=args, daemon=True)
                    worker.start()
                    threads.append(worker)
                yield left, right
            finally:
                for endpoint in (other, back):
                    with suppress(OSError):
                        endpoint.shutdown(socket.SHUT_RDWR)
                for worker in threads:
                    worker.join()


def transfer(receiver, binding, frames, *, home, phone, home_pin, via):
    """One explicit direct or relay attempt. A retry must present all the same bytes."""
    require(type(receiver) is Receiver and type(binding) is Binding)
    require(type(via) is str and via in ("direct", "relay"))
    require(receiver._busy.acquire(blocking=False))
    try:
        receiver._check()
        require(_hash(home_pin) and home_pin == receiver._home_pin)
        require(type(frames) in (tuple, list) and 0 < len(frames) <= _COUNT)
        frames = tuple(frames)
        require(_parts(frames) == binding.parts)
        with _wire(via) as (left, right):
            server = threading.Thread(target=_serve, args=(receiver, right, home), daemon=True)
            server.start()
            try:
                receipt = _send(left, phone, home_pin, binding, frames, receiver._check)
            finally:
                left.close()
                server.join()
            receiver._check()
            return receipt
    except Exception:
        receiver.sweep()
        raise Locked() from None
    finally:
        receiver._busy.release()
