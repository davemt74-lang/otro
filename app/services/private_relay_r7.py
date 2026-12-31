"""Bounded rendezvous for an independently authenticated end-to-end channel.

This adapter defaults to native, process-local stream pairs. The trusted host
reserves a route and privately hands each role its own single-use capability.
Capabilities and role choices never travel in the untrusted byte stream. No
network ingress, public reservation API, directory, address or dialer exists.
A network deployment would need a separately reviewed, authenticated outer
control plane. An attachment grants no HomeServer or application permission.
Endpoints must complete their own mutual TLS checks before application data.
Rehearsal callers may explicitly select the standard library's socketpair on
Windows. Its temporary loopback listener closes before returning the pair.
"""
from __future__ import annotations

from contextlib import contextmanager, suppress
import _socket
import math
import secrets
import select
import socket
import threading
import time

_NATIVE = hasattr(_socket, "socketpair") and hasattr(socket, "AF_UNIX")


class RelayDenied(RuntimeError):
    """Opaque denial. Do not disclose whether another role or route exists."""


def _bounded(value, high, *, integer=False):
    if (type(value) not in (int, float) or (integer and type(value) is not int)
            or not 0 < value <= high or not math.isfinite(value)):
        raise ValueError("relay_limit")
    return value


class _Route:
    """Trusted controller handle. Never give the handle itself to either peer."""

    def __init__(self, ttl):
        self.client_ticket = secrets.token_bytes(32)
        self.home_ticket = secrets.token_bytes(32)
        self.deadline = time.monotonic() + ttl
        self.ends = {}
        self.ready = threading.Event()
        self.revoked = threading.Event()
        self.closed = threading.Event()
        self.report = {}


class OpaqueRelay:
    """One process-local broker. Waiting routes count against capacity.

    Both role-bound capabilities refer to the same in-memory route. Consumption,
    revocation and expiry all remove eligibility. Only a close report held by
    the trusted controller survives a route, with no address or identifier.
    """

    def __init__(self, *, capacity=8, ticket_ttl=5, lifetime=60, idle=10, byte_limit=4*1024*1024,
                 pair_factory=None):
        if pair_factory is not None and pair_factory is not socket.socketpair:
            raise ValueError("relay_pair_factory")
        self._allow_emulation = pair_factory is not None
        self._capacity = _bounded(capacity, 32, integer=True)
        self._ttl = _bounded(ticket_ttl, 30)
        self._lifetime = _bounded(lifetime, 120)
        self._idle = _bounded(idle, 30)
        self._limit = _bounded(byte_limit, 16*1024*1024, integer=True)
        self._lock = threading.Lock()
        self._closed = False
        self._tickets = {}
        self._routes = set()

    def reserve(self):
        """Trusted host only. No caller-provided route, destination or identity."""
        with self._lock:
            if (self._closed or len(self._routes) >= self._capacity
                    or not (_NATIVE or self._allow_emulation)):
                raise RelayDenied("relay_unavailable")
            route = _Route(self._ttl)
            if (route.client_ticket == route.home_ticket or route.client_ticket in self._tickets
                    or route.home_ticket in self._tickets):
                raise RelayDenied("relay_unavailable")
            self._routes.add(route)
            self._tickets[route.client_ticket] = (route, "client")
            self._tickets[route.home_ticket] = (route, "home")
            try:
                threading.Thread(target=self._serve, args=(route,), daemon=True).start()
            except RuntimeError:
                self._forget(route)
                raise RelayDenied("relay_unavailable") from None
            return route

    def attach(self, role: str, ticket: bytes) -> socket.socket:
        """Consume a capability atomically before handing out a raw stream."""
        if type(ticket) is not bytes or len(ticket) != 32 or type(role) is not str or role not in ("client", "home"):
            raise RelayDenied("relay_unavailable")
        with self._lock:
            route, allowed = self._tickets.get(ticket, (None, None))
            if (self._closed or allowed != role or route.revoked.is_set()
                    or time.monotonic() >= route.deadline):
                raise RelayDenied("relay_unavailable")
            del self._tickets[ticket]
            if role == "client":
                route.client_ticket = None
            else:
                route.home_ticket = None
            try:
                peer, end = (socket.socketpair() if self._allow_emulation
                             else socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM))
            except OSError:
                route.revoked.set()
                route.ready.set()
                raise RelayDenied("relay_unavailable") from None
            route.ends[role] = end
            if len(route.ends) == 2:
                route.ready.set()
            return peer

    def _forget(self, route):
        self._routes.discard(route)
        self._tickets.pop(route.client_ticket, None)
        self._tickets.pop(route.home_ticket, None)
        route.client_ticket = route.home_ticket = None

    def revoke(self, route):
        """Only the trusted controller retains the route handle. Wait for teardown."""
        with self._lock:
            if route not in self._routes:
                return
            route.revoked.set()
            route.ready.set()
        route.closed.wait()

    def close(self):
        with self._lock:
            self._closed = True
            routes = tuple(self._routes)
            for route in routes:
                route.revoked.set()
                route.ready.set()
        for route in routes:
            route.closed.wait()

    def _serve(self, route):
        counts = [0, 0]
        reason = "unavailable"
        try:
            ready = route.ready.wait(max(0, route.deadline-time.monotonic()))
            if route.revoked.is_set():
                reason = "revoked"
            elif not ready or time.monotonic() >= route.deadline:
                reason = "expired"
            else:
                ends = (route.ends["client"], route.ends["home"])
                reason = self._forward(ends, route.revoked, counts)
        except (OSError, ValueError):
            # No addresses, packet contents, credentials or exception text.
            reason = "unavailable"
        finally:
            with self._lock:
                for end in route.ends.values():
                    with suppress(OSError):
                        end.close()
                route.ends.clear()
                self._forget(route)
                route.report.update(client_bytes=counts[0], home_bytes=counts[1], reason=reason)
                route.closed.set()

    def _forward(self, ends, revoked, counts):
        # A single outstanding chunk per direction bounds memory even if a peer
        # stops reading. Reserve from the combined budget before each read.
        for end in ends:
            end.setblocking(False)
        last = time.monotonic()
        deadline = last + self._lifetime
        remaining = self._limit
        pending = [b"", b""]
        reading = [True, True]
        while True:
            if revoked.is_set():
                return "revoked"
            now = time.monotonic()
            if now >= deadline:
                return "lifetime"
            if now >= last + self._idle:
                return "idle"
            if not remaining and not any(pending):
                return "quota"
            if not any(reading) and not any(pending):
                return "closed"
            inputs = [s for i, s in enumerate(ends) if reading[i] and not pending[i] and remaining]
            outputs = [s for i, s in enumerate(ends) if pending[1-i]]
            readable, writable, _ = select.select(inputs, outputs, [], min(0.05, deadline-now, last+self._idle-now))
            if time.monotonic() >= min(deadline, last+self._idle):
                continue
            for i, end in enumerate(ends):
                if revoked.is_set():
                    return "revoked"
                if end in readable and remaining:
                    try:
                        packet = end.recv(min(16384, remaining))
                    except BlockingIOError:
                        continue
                    if packet:
                        pending[i] = packet
                        remaining -= len(packet)
                        last = time.monotonic()
                    else:
                        # This direction's buffer is empty. Preserve replies
                        # from a peer after a clean half-close.
                        reading[i] = False
                        ends[1-i].shutdown(socket.SHUT_WR)
                if end in writable:
                    try:
                        sent = end.send(pending[1-i])
                    except BlockingIOError:
                        continue
                    if not sent:
                        return "unavailable"
                    pending[1-i] = pending[1-i][sent:]
                    counts[1-i] += sent
                    last = time.monotonic()


@contextmanager
def relay_pair(*, pair_factory=None, **limits):
    """Yield two disposable raw endpoints for mTLS, plus the close report."""
    broker = OpaqueRelay(capacity=1, pair_factory=pair_factory, **limits)
    try:
        route = broker.reserve()
        with broker.attach("client", route.client_ticket) as client, broker.attach("home", route.home_ticket) as home:
            yield client, home, route.report
        route.closed.wait(0.2)
    finally:
        broker.close()
