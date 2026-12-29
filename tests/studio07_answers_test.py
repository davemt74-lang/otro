"""Protected Studio 01 answer contract, including late changes and closed windows."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import json
import os
import unittest
from unittest.mock import Mock, patch

from studio07_lab import Client, NOW, opened, add_note, pilot, CANARY
from app.services.studio07_answers import REFUSED, DUPLICATE, WITHHELD, FAILED


def update(client, permit, **changes):
    client.ledger[permit.turn, permit.scope.role] = replace(permit, scope=replace(permit.scope, **changes))


class ProtectedTurn(unittest.TestCase):
    def test_untrusted_speakers_and_unrelated_confirmation_spend_turn_before_read(self):
        for change in (dict(provisional=True), dict(confirmed=False), dict(origin="tv"),
                       dict(purpose="yes"), dict(purpose="media"), dict(origin="recognition"),
                       dict(speaker="visitor"), dict(actor="other"), dict(audience="other"),
                       dict(authenticated=False), dict(online=False), dict(task="other")):
            with self.subTest(change=change):
                host = Client()
                p = host.physical("visible")
                update(host, p, **change)
                self.assertIs(host.ask(p).result, REFUSED)
                host.ledger[p.turn, "ob1"] = p
                self.assertIs(host.ask(p).result, DUPLICATE)
                self.assertEqual(host.reads, 0)

    def test_delayed_enrichment_cannot_replace_first_specialist_permit(self):
        host = Client()
        p = host.physical("visible", role="eyes")
        stale = replace(p, scope=replace(p.scope, provisional=True))
        host.lookup = Mock(side_effect=[stale] + [p]*20)
        self.assertIs(host.ask(p).result, REFUSED)
        self.assertIs(host.ask(p).result, DUPLICATE)
        self.assertEqual(host.reads, 0)

    def test_changed_authority_during_retrieval_and_offline_retry(self):
        for change in (dict(room="other"), dict(fields=frozenset()), dict(session="newsession"),
                       dict(actor="other"), dict(owner="other"), dict(online=False),
                       dict(audience="visitor"), dict(role="eyes"), dict(chat_open=False),
                       dict(generation=3), dict(device="another")):
            with self.subTest(change=change):
                host = Client()
                p = host.physical("visible")
                service = host.open()
                self.assertIsNone(service.begin(p.turn, "ob1"))
                update(host, p, **change)
                self.assertIs(service.deliver(p.turn).result, REFUSED)
                host.ledger[p.turn, "ob1"] = p
                self.assertIs(host.ask(p).result, DUPLICATE)
                self.assertEqual(host.reads, 1)

    def test_last_peer_cannot_hide_revoke_then_reapproval_of_first_source(self):
        host = pilot()
        original = host.snapshot
        def toggle(role):
            if role == "annotation" and host.reads == 8:
                link = host.sources["ob1"][0]
                host.sources["ob1"][0] = replace(link, active=False)
                host.sources["ob1"][0] = link
            return original(role)
        host.snapshot = toggle
        result = host.ask(host.ledger["review07", "ob1"])
        self.assertEqual((host.reads, host.version), (9, 3))
        self.assertIs(result.result, REFUSED)
        self.assertFalse(result.receipt or result.reports)

    def test_reassignment_back_to_original_still_invalidates_answer(self):
        host = Client()
        p = host.physical("visible")
        service = host.open()
        self.assertIsNone(service.begin(p.turn, "ob1"))
        for room in ("roomB", p.scope.room):
            update(host, p, room=room)
            host.version += 1
        self.assertIs(service.deliver(p.turn).result, REFUSED)
        self.assertEqual(host.reads, 1)

    def test_grant_and_evidence_boundaries_and_clock_rollback(self):
        for age, wait, expected in ((59950, 49, "unknown"), (59950, 50, "refused"),
                                    (0, -1, "refused"), (1, 299000, "refused")):
            host = Client()
            p = host.physical("visible", age)
            service = host.open()
            self.assertIsNone(service.begin(p.turn, "ob1"))
            host.ms += wait
            result = service.deliver(p.turn)
            self.assertEqual(result.result.status, expected)
            if wait < 0:
                host.ms = NOW + 1
                self.assertIs(host.ask(host.physical("visible")).result, REFUSED)
            if expected == "unknown":
                self.assertTrue(service.visible(p.turn))
                host.ms += 1
                self.assertFalse(service.visible(p.turn))

    def test_missing_link_and_ambiguous_request_have_no_side_effects(self):
        host = Client()
        self.assertIs(host.ask(host.permit("visible")).result, REFUSED)
        host.physical("visible")
        for intent, expected in (("instruction", "refused"), ("ambiguous", "clarify")):
            d = host.ask(host.permit(intent))
            self.assertEqual(d.result.status, expected)
            self.assertFalse(d.reports)
        self.assertEqual(host.reads, 0)

    def test_technical_failure_is_separate_and_does_not_disclose_exception(self):
        host = Client()
        p = host.physical("visible")
        host.lookup = Mock(side_effect=RuntimeError(CANARY))
        d = host.ask(p)
        self.assertIs(d.result, FAILED)
        self.assertIsNot(d.result, REFUSED)
        self.assertNotIn(CANARY, json.dumps(asdict(d)))
        self.assertIs(host.ask(p).result, DUPLICATE)
        self.assertEqual(host.reads, 0)

    def test_concurrent_delivery_has_one_receipt(self):
        host = Client()
        p = host.physical("visible")
        service = host.open()
        self.assertIsNone(service.begin(p.turn, "ob1"))
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = list(pool.map(service.deliver, [p.turn, p.turn]))
        self.assertCountEqual([d.receipt for d in attempts], ["", p.turn])
        self.assertCountEqual([d.result.status for d in attempts], ["unknown", "duplicate"])

    def test_approved_delta_only_and_no_fallback_for_missing_sources(self):
        with opened(os.environ["VP3_INTEROP_CLOUD"]) as data:
            host = Client(data)
            p = host.permit("change")
            host.ledger[p.turn, "ob1"] = replace(p, parent="other")
            self.assertIs(host.ask(p).result, REFUSED)
            d = host.ask(host.permit("change")).result
            self.assertEqual(d.source, "Saved design · R0 → R1")
            self.assertIn("+21.9376 cm on X", d.answer)
            self.assertIn("physical", d.limit)
            with patch.object(host.rooms, "read", side_effect=AssertionError(CANARY)) as read:
                self.assertIs(host.ask(host.permit("visible")).result, REFUSED)
                self.assertEqual(host.ask(host.permit("ambiguous")).result.status, "clarify")
                read.assert_not_called()

    def test_note_does_not_follow_unknown_rescan_or_disclose_prompt(self):
        with opened(os.environ["VP3_INTEROP_CLOUD"]) as data:
            host = Client(data)
            add_note(host)
            for observation in ("single_screen", "split_screen", "activate"):
                p = host.permit("compare")
                host.find(p, observation)
                d = host.ask(p)
                self.assertNotIn(CANARY, json.dumps(asdict(d)))
                if observation == "activate":
                    self.assertIs(d.result, REFUSED)
                else:
                    self.assertEqual(d.result.status, "unknown")
                    self.assertIn("left monitor", d.result.answer)
            room = host.rooms.read(host.access)
            self.assertEqual(room["notes"], {"monitorLeft": CANARY})
            self.assertEqual(room["head"], host.room["head"])

    def test_closed_window_and_deleted_revision_require_fresh_turn(self):
        with opened(os.environ["VP3_INTEROP_CLOUD"]) as data:
            host = Client(data)
            p = host.permit("original", chat=False)
            self.assertIs(host.ask(p).result, WITHHELD)
            update(host, p, chat_open=True)
            self.assertIs(host.ask(p).result, DUPLICATE)
            p = host.permit("original")
            service = host.open()
            self.assertIsNone(service.begin(p.turn, "ob1"))
            host.rooms.delete(host.access, operation="delete07", parent=host.room["head"])
            self.assertIs(service.deliver(p.turn).result, REFUSED)
            self.assertFalse(service.visible(p.turn))


if __name__ == "__main__":
    unittest.main()
