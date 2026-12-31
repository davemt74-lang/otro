"""Disposable rendezvous tests. Windows explicitly uses stdlib loopback pairs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path
import secrets
import socket
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import private_relay_r7 as implementation
from app.services.private_relay_r7 import OpaqueRelay, RelayDenied, relay_pair

PAIR = {} if implementation._NATIVE else {"pair_factory": socket.socketpair}


def read_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(min(8192, size-len(data)))
        if not chunk:
            raise AssertionError("early stream closure")
        data.extend(chunk)
    return bytes(data)


class Rendezvous(unittest.TestCase):
    def broker(self, **options):
        broker = OpaqueRelay(**PAIR, **options)
        self.addCleanup(broker.close)
        return broker

    def open(self, broker, role, ticket):
        peer = broker.attach(role, ticket)
        peer.settimeout(3)
        self.addCleanup(peer.close)
        return peer

    def test_duplex_backpressure_and_bounded_metadata(self):
        # The nested channel supplies ciphertext. Model it with irregular bytes
        # and exercise partial acceptance in both directions concurrently.
        a, b = secrets.token_bytes(267937), secrets.token_bytes(319991)
        guard = nullcontext() if PAIR else patch.object(socket.socket, "bind", side_effect=AssertionError("listener"))
        with patch.object(socket, "create_connection", side_effect=AssertionError("outbound dial")), guard, \
             patch.object(socket, "getaddrinfo", side_effect=AssertionError("address resolution")):
            with relay_pair(**PAIR) as (client, home, report):
                self.assertEqual(report, {})
                for peer in (client, home):
                    peer.settimeout(4)
                    peer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
                with ThreadPoolExecutor(max_workers=4) as pool:
                    sent = [pool.submit(client.sendall, a), pool.submit(home.sendall, b)]
                    read = [pool.submit(read_exact, home, len(a)), pool.submit(read_exact, client, len(b))]
                    for send in sent:
                        send.result(timeout=6)
                    self.assertEqual([f.result(timeout=6) for f in read], [a, b])
        self.assertEqual(report, {"reason":"closed", "client_bytes":len(a), "home_bytes":len(b)})

    def test_half_close_preserves_final_response(self):
        with relay_pair(**PAIR) as (client, home, report):
            client.settimeout(2)
            home.settimeout(2)
            client.sendall(b"\x01\x03")
            client.shutdown(socket.SHUT_WR)
            self.assertEqual(read_exact(home, 2), b"\x01\x03")
            self.assertEqual(home.recv(1), b"")
            home.sendall(b"\xfe")
            self.assertEqual(read_exact(client, 1), b"\xfe")
        self.assertEqual(report, {"reason":"closed", "client_bytes":2, "home_bytes":1})

    def test_role_binding_route_isolation_replay_and_capacity(self):
        broker = self.broker(capacity=2)
        first, second = broker.reserve(), broker.reserve()
        with self.assertRaises(RelayDenied):
            broker.reserve()
        token = first.client_ticket
        for role, ticket in [("home", token), ("client", first.home_ticket),
                             ("admin", token), ("client", "address"), ("client", b"/" * 32)]:
            with self.assertRaisesRegex(RelayDenied, "^relay_unavailable$"):
                broker.attach(role, ticket)
        one = self.open(broker, "client", token)
        two = self.open(broker, "client", second.client_ticket)
        with self.assertRaises(RelayDenied):
            broker.attach("client", token)
        one.sendall(b"A")
        two.sendall(b"B")
        home_two = self.open(broker, "home", second.home_ticket)
        home_one = self.open(broker, "home", first.home_ticket)
        self.assertEqual(home_two.recv(1), b"B")
        self.assertEqual(home_one.recv(1), b"A")
        broker.revoke(first)
        self.assertEqual(first.report, {"reason":"revoked", "client_bytes":1, "home_bytes":0})
        self.assertEqual(one.recv(1), b"")
        self.assertEqual(home_one.recv(1), b"")
        with self.assertRaises(RelayDenied):
            broker.attach("client", token)
        home_two.sendall(b"C")
        self.assertEqual(two.recv(1), b"C")
        replacement = broker.reserve()
        self.assertNotEqual(replacement.client_ticket, token)
        broker.close()
        self.assertEqual(replacement.report["reason"], "revoked")
        with self.assertRaises(RelayDenied):
            broker.reserve()
        self.assertEqual(broker._tickets, {})
        self.assertEqual(broker._routes, set())

    def test_simultaneous_duplicate_ticket_has_one_winner(self):
        broker = self.broker()
        route = broker.reserve()
        ticket = route.client_ticket

        def attempt(_):
            try:
                return broker.attach("client", ticket)
            except RelayDenied:
                return None

        with ThreadPoolExecutor(max_workers=12) as pool:
            peers = [s for s in pool.map(attempt, range(24)) if s is not None]
        self.assertEqual(len(peers), 1)
        with closing(peers[0]):
            home = self.open(broker, "home", route.home_ticket)
            peers[0].sendall(b"\x00")
            self.assertEqual(home.recv(1), b"\x00")

    def test_expiry_with_missing_peer_frees_capacity(self):
        broker = self.broker(capacity=1, ticket_ttl=.15)
        route = broker.reserve()
        missing = route.home_ticket
        client = self.open(broker, "client", route.client_ticket)
        self.assertTrue(route.closed.wait(2))
        self.assertEqual(route.report, {"reason":"expired", "client_bytes":0, "home_bytes":0})
        self.assertEqual(client.recv(1), b"")
        with self.assertRaises(RelayDenied):
            broker.attach("home", missing)
        broker.reserve()

    def test_idle_absolute_deadline_and_combined_byte_limit(self):
        for configuration, reason in [({"idle":.15}, "idle"), ({"lifetime":.15}, "lifetime")]:
            with relay_pair(**PAIR, **configuration) as (client, home, report):
                client.settimeout(2)
                self.assertEqual(client.recv(1), b"")
            self.assertEqual(report["reason"], reason)
        with relay_pair(byte_limit=5, **PAIR) as (client, home, report):
            client.settimeout(2)
            home.settimeout(2)
            client.sendall(b"12")
            self.assertEqual(read_exact(home, 2), b"12")
            home.sendall(b"345")
            self.assertEqual(read_exact(client, 3), b"345")
            self.assertEqual(client.recv(1), b"")
        self.assertEqual(report, {"reason":"quota", "client_bytes":2, "home_bytes":3})

    def test_native_prerequisite_and_explicit_stdlib_rehearsal(self):
        with self.assertRaises(ValueError):
            OpaqueRelay(pair_factory=lambda: None)
        with patch.object(implementation, "_NATIVE", False):
            with self.assertRaises(RelayDenied):
                OpaqueRelay().reserve()
            with relay_pair(pair_factory=socket.socketpair) as (client, home, report):
                client.settimeout(2)
                home.settimeout(2)
                client.sendall(b"\x90")
                self.assertEqual(home.recv(1), b"\x90")
            self.assertEqual(report["client_bytes"], 1)

    def test_invalid_limits_and_socket_failure_fail_closed(self):
        for configuration in [{"idle":float("inf")}, {"ticket_ttl":float("nan")}, {"capacity":True},
                              {"lifetime":121}, {"capacity":33}, {"byte_limit":0}, {"byte_limit":1.5}]:
            with self.assertRaises(ValueError):
                OpaqueRelay(**configuration)
        broker = self.broker()
        route = broker.reserve()
        home = self.open(broker, "home", route.home_ticket)
        with patch.object(socket, "socketpair", side_effect=OSError("sensitive endpoint")):
            with self.assertRaisesRegex(RelayDenied, "^relay_unavailable$"):
                broker.attach("client", route.client_ticket)
        self.assertTrue(route.closed.wait(2))
        self.assertEqual(route.report, {"reason":"revoked", "client_bytes":0, "home_bytes":0})
        self.assertEqual(home.recv(1), b"")


if __name__ == "__main__":
    unittest.main(verbosity=2)
