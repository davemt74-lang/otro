"""Regression probes for private answer races across views and contributor reads."""
from dataclasses import replace
import os
import unittest
from unittest.mock import Mock

from studio07_lab import Client, DUPLICATE, REFUSED, fixture, opened, pilot

TURN = "review07"


class AnswerRaces(unittest.TestCase):
    def denied(self, delivery):
        self.assertIs(delivery.result, REFUSED)
        self.assertEqual(delivery.reports, ())
        self.assertEqual(delivery.receipt, "")

    def test_peer_cannot_read_or_consume_the_leaders_turn(self):
        host = pilot()
        service = host.open()
        self.assertIs(service.begin(TURN, "eyes"), REFUSED)
        self.assertEqual(host.reads, 0)
        self.assertIsNone(service.begin(TURN, "ob1"))
        self.assertEqual(service.deliver(TURN).receipt, TURN)

    def test_cross_room_peer_refused_before_observation_lookup(self):
        host = pilot()
        p = host.ledger[TURN, "eyes"]
        p = replace(p, scope=replace(p.scope, room="roomB"))
        host.ledger[TURN, "eyes"] = p
        host.find(p, "left")
        host.sources["eyes"] = list(fixture(p.scope, host.ms - 2500))
        host.snapshot = Mock(wraps=host.snapshot)
        service = host.open()
        self.assertIs(service.begin(TURN, "ob1"), REFUSED)
        self.assertNotIn("eyes", [call.args[0] for call in host.snapshot.call_args_list])

    def test_finding_must_follow_event_and_precede_display(self):
        for offset in (-70_000, -2_501, 1):
            with self.subTest(offset=offset):
                host = pilot()
                claim = host.findings[TURN, "annotation"]
                host.findings[TURN, "annotation"] = replace(claim, at_ms=host.ms + offset)
                self.assertIs(host.open().begin(TURN, "ob1"), REFUSED)
        host = pilot()
        claim = host.findings[TURN, "eyes"]
        host.findings[TURN, "eyes"] = replace(claim, at_ms=host.sources["eyes"][1].at_ms)
        self.assertEqual(host.ask(host.ledger[TURN, "ob1"]).receipt, TURN)

    def test_missing_or_malformed_attached_permit(self):
        host = pilot()
        del host.findings[TURN, "eyes"]
        self.assertIs(host.open().begin(TURN, "ob1"), REFUSED)
        host = pilot()
        claim = host.findings[TURN, "eyes"]
        # True == 1 in Python. Comparing dataclasses without rechecking the
        # attached authority cannot distinguish this forged generation.
        bad = replace(claim.permit, scope=replace(claim.permit.scope, generation=True))
        host.findings[TURN, "eyes"] = replace(claim, permit=bad)
        self.assertIs(host.open().begin(TURN, "ob1"), REFUSED)

    def test_third_read_detects_replaced_registry_even_after_reapproval(self):
        host = Client()
        p = host.physical("visible")
        original = host.snapshot
        def shifted(role):
            if host.reads == 2:
                link, snapshot = host.sources[role]
                origin = replace(snapshot.origin, registry_id="otherEntry")
                host.sources[role] = [replace(link, origin=origin), replace(snapshot, origin=origin)]
            return original(role)
        host.snapshot = shifted
        service = host.open()
        self.assertIsNone(service.begin(p.turn, "ob1"))
        self.denied(service.deliver(p.turn))
        self.assertEqual(host.reads, 3)
        self.assertFalse(service.visible(p.turn))

    def test_leader_revoked_during_last_peer_collection(self):
        host = pilot()
        service = host.open()
        self.assertIsNone(service.begin(TURN, "ob1"))
        original = host.snapshot
        def withdraw(role):
            if role == "annotation":
                host.sources["ob1"][0] = replace(host.sources["ob1"][0], active=False)
            return original(role)
        host.snapshot = withdraw
        self.denied(service.deliver(TURN))
        self.assertFalse(service.visible(TURN))

    def test_reentrant_close_or_cancel_cannot_publish(self):
        for close in (False, True):
            for at in (1, 2, 3):
                with self.subTest(close=close, at=at):
                    host = Client()
                    permit = host.physical("visible")
                    service = host.open()
                    original = host.snapshot
                    def interrupt(role):
                        result = original(role)
                        if host.reads == at:
                            if close:
                                service.close()
                            else:
                                service.cancel(permit.turn)
                        return result
                    host.snapshot = interrupt
                    begun = service.begin(permit.turn, "ob1")
                    if at == 1:
                        self.assertIs(begun, REFUSED)
                    else:
                        self.assertIsNone(begun)
                        self.denied(service.deliver(permit.turn))
                    self.assertFalse(service.visible(permit.turn))
                    self.assertIs(host.ask(permit).result, DUPLICATE)

    def test_duplicate_after_reopening_view_has_no_second_read(self):
        host = Client()
        permit = host.physical("visible")
        self.assertEqual(host.ask(permit).receipt, permit.turn)
        before = host.reads
        self.assertIs(host.ask(permit).result, DUPLICATE)
        self.assertEqual(host.reads, before)

    def test_owner_statement_needs_current_room_lease(self):
        with opened(os.environ["VP3_INTEROP_CLOUD"]) as data:
            host = Client(data)
            p = host.permit("owner")
            host.find(p, "monitorLeft")
            service = host.open()
            self.assertIsNone(service.begin(p.turn, "ob1"))
            host.rooms.reset()
            self.denied(service.deliver(p.turn))


if __name__ == "__main__":
    unittest.main()
