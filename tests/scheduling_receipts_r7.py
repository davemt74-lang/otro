"""Disposable scheduling response-loss tests. No enrollment or real provider."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import vp3_scheduling_connector as connector

CONFIG = dict(endpoint="https://fixture.invalid/api/homeserver-scheduling-v620.php",
              token="fixture", pairing_token_hash="a"*64)
BOOKING = {"booking": {"kind": "personal", "booking_id": 29}}


class Recovery(unittest.TestCase):
    def attempt(self, first, second, grants=True, expected_calls=2, accepted=False):
        calls = []
        def provider(endpoint, *, json, headers):
            self.assertEqual(CONFIG["endpoint"], endpoint)
            calls.append(json)
            reply = (first, second)[len(calls)-1]
            if isinstance(reply, Exception):
                raise reply
            return reply

        with patch.object(connector, "_load", return_value=CONFIG), \
                patch.object(connector, "_pairing_binding_active", side_effect=[True, grants, grants]), \
                patch.object(httpx, "Client") as client:
            client.return_value.__enter__.return_value.post.side_effect = provider
            def submit():
                return connector.request("booking.create", {"target_id": 7}, idempotency_key="action-1")
            if accepted:
                self.assertEqual(submit(), BOOKING)
            else:
                with self.assertRaisesRegex(connector.VP3SchedulingConnectorError, "result unknown"):
                    submit()
        self.assertEqual(len(calls), expected_calls)
        self.assertEqual(calls[0]["operation"], "booking.create")
        if expected_calls == 2:
            self.assertEqual(calls[1], {"operation":"receipt.lookup", "idempotency_key":"action-1",
                "arguments":{"operation":"booking.create","arguments":{"target_id":7}}})

    def test_dropped_after_acceptance(self):
        receipt = httpx.Response(200, json={"ok":True, "result":{"state":"confirmed","receipt":BOOKING}})
        for failure in (httpx.ReadTimeout("lost"), httpx.Response(200,content=b"{"),
                        httpx.Response(200,json={"ok":True,"result":{"pending":True}}), httpx.Response(503)):
            self.attempt(failure, receipt, accepted=True)

    def test_no_redispatch_on_lookup_failure_or_old_server(self):
        for result in (httpx.ReadTimeout("lost"), httpx.Response(422), httpx.Response(401),
                       httpx.Response(200,json={"ok":True,"result":{"state":"review_required"}}),
                       httpx.Response(200,json={"ok":True,"result":{"state":"confirmed","receipt":{}}})):
            self.attempt(httpx.ReadTimeout("lost"), result)

    def test_revoked_before_or_after_lookup(self):
        self.attempt(httpx.ReadTimeout("lost"), None, grants=False, expected_calls=1)
        self.attempt(httpx.Response(200,json={"ok":True,"result":BOOKING}), None, grants=False, expected_calls=1)


if __name__=="__main__":
    unittest.main(verbosity=2)
