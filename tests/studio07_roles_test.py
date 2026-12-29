"""Local R7 and Cloud role checks for the protected Studio 01 rehearsal.

Use the paired VP3_INTEROP_CLOUD checkout with PHP CLI, the Phase 5 test
environment and the pinned Studio 01 asset. No database or owner is required.
"""
import ast
from dataclasses import FrozenInstanceError, fields, replace
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from room_layout_r7 import asset_file, studio_layout
from studio05_lab import disposable_store, reopen, OWNER
from app.services.private_access_r7 import Locked
from app.services.studio07_roles import FIELDS, LABELS, ROLES, Scope, bind, check


def approved(**changes):
    return replace(Scope(owner=OWNER.account, profile=OWNER.profile, site="office",
                         room="room_Studio01", revision="r1", actor=OWNER.person, task="screen_count",
                         grant="grant01", role="eyes", fields=frozenset({"count"}), session="s01",
                         issued_ms=100, until_ms=300100, chat_open=True, speaker=OWNER.person,
                         audience=OWNER.person, device=OWNER.device, authenticated=True,
                         confirmed=True, provisional=False, online=True), **changes)


class Roles(unittest.TestCase):
    def test_exact_ddd_roster_and_home_workload(self):
        cloud = Path(os.environ.get("VP3_INTEROP_CLOUD", asset_file().parents[2]))
        roster = subprocess.run(["php", "tests/ddd-studio-roles-v1.php"], cwd=cloud, check=True,
                                timeout=15, stdout=subprocess.PIPE).stdout
        self.assertEqual(json.loads(roster), dict(LABELS))
        # Importing the workload test would recreate a provider test environment.
        code = ast.parse(Path(__file__).with_name("role_workload_r7.py").read_bytes())
        records = next(ast.literal_eval(node.value) for node in code.body
                       if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                       and node.targets[0].id == "ROLES")
        self.assertEqual(tuple(records), ROLES)
        self.assertEqual(len(ROLES), 29)
        self.assertEqual(set(ROLES), set(FIELDS))

    def test_field_permissions_are_ceilings(self):
        self.assertEqual([r for r in ROLES if "correction" in FIELDS[r]], ["ob1"])
        self.assertEqual([r for r in ROLES if "note" in FIELDS[r]], ["ob1", "annotation"])
        self.assertEqual([r for r in ROLES if "observation" in FIELDS[r]],
                         ["ob1", "annotation", "hardware", "eyes"])
        for role in ROLES:
            grant = approved(role=role)
            self.assertTrue(check(grant, lambda: grant, "count", 100))
            for name in FIELDS["ob1"] - {"count"}:
                self.assertRaises(Locked, check, grant, lambda: grant, name, 100)
                request = replace(grant, fields=frozenset({"count", name}))
                if name in FIELDS[role]:
                    self.assertTrue(check(request, lambda: request, name, 100))
                else:
                    # An overbroad grant cannot unlock even a permitted subfield.
                    self.assertRaises(Locked, check, request, lambda: request, "count", 100)

    def test_false_claims_and_untyped_wire_values(self):
        mutations = dict(owner="guest", actor="guest", site="room/interchange", profile=None,
                         revision="", room="kitchen\n", grant="", task="", role="Main",
                         fields=set(["count"]), device="", generation=True, until_ms=300101,
                         issued_ms=-1, chat_open=1, purpose="camera", speaker="TV", audience="visitor",
                         origin="voice", authenticated=1, provisional=0, confirmed=False, online=False)
        for key, value in mutations.items():
            bad = approved(**{key: value})
            with self.subTest(key=key):
                self.assertRaises(Locked, check, bad, lambda: bad, "count", 100)
                self.assertRaises(Locked, check, approved(), lambda: bad, "count", 100)
        for wrong in (frozenset(), frozenset({"count", "write"}), frozenset({True})):
            bad = approved(fields=wrong)
            self.assertRaises(Locked, check, bad, lambda: bad, "count", 100)

    def test_every_binding_changes_at_delivery(self):
        a = approved()
        substitutions = {
            "owner": "alt", "profile": "alt", "site": "office2", "room": "room_Studio02",
            "revision": "r2", "actor": "alt", "task": "different", "grant": "grant02",
            "role": "annotation", "fields": frozenset({"count", "observation"}), "session": "s02",
            "issued_ms": 101, "until_ms": 300099, "chat_open": False, "generation": 2,
            "purpose": "room_view", "origin": "chat", "speaker": "visitor", "audience": "visitor",
            "device": "pc2", "authenticated": False, "confirmed": False, "provisional": True,
            "online": False,
        }
        self.assertEqual({f.name for f in fields(a)}, set(substitutions))
        for name, value in substitutions.items():
            with self.subTest(field=name):
                self.assertTrue(check(a, lambda: a, "count", 100))
                self.assertRaises(Locked, check, a, lambda: replace(a, **{name: value}), "count", 110)
        self.assertRaises(FrozenInstanceError, setattr, a, "role", "ob1")
        self.assertNotIn(a.grant, repr(a))

    def test_assignment_round_trip_and_grant_expiry(self):
        a = approved(chat_open=False)
        b = replace(a, role="annotation", generation=2)
        again = replace(a, generation=3)
        self.assertRaises(Locked, check, a, lambda: b, "count", 111)
        self.assertRaises(Locked, check, a, lambda: again, "count", 112)
        self.assertTrue(check(again, lambda: again, "count", 300099))
        for now in [None, True, 99, 300100, 300101, 110.0]:
            self.assertRaises(Locked, check, again, lambda: again, "count", now)

    def test_unavailable_authority_is_private(self):
        def failed():
            raise RuntimeError("unreleased-label")
        a = approved()
        for current in (None, lambda: None, failed):
            with self.assertRaises(Locked) as failure:
                check(a, current, "count", 100)
            self.assertEqual(str(failure.exception), "Private access is locked.")


class StoreBinding(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.control = self.enterContext(disposable_store(Path(temp.name)))
        self.rooms, self.access = reopen(self.control)
        self.addCleanup(self.rooms.reset)
        self.base = asset_file().read_bytes()
        r0 = self.rooms.save(self.access, operation="create", base=self.base,
                             layout=studio_layout(self.base), parent=None)
        self.scope = approved(room=self.rooms.record(self.access), revision=r0["head"])

    def test_wrong_site_owner_record_or_revision_never_decodes(self):
        with patch.object(self.rooms, "_decode", side_effect=AssertionError("unexpected decoding")) as decode:
            for changes in [dict(owner="alt", actor="alt", speaker="alt", audience="alt"),
                            dict(room=OWNER.record), dict(site="other"), dict(profile="other"),
                            dict(device="other"), dict(revision="other")]:
                self.assertRaises(Locked, bind, replace(self.scope, **changes), self.rooms, self.access)
            self.assertTrue(bind(self.scope, self.rooms, self.access))
            decode.assert_not_called()
        self.assertEqual(self.rooms.store.status()["sequence"], 1)

    def test_replaced_or_closed_session(self):
        self.assertTrue(bind(self.scope, self.rooms, self.access))
        read = self.rooms.open(OWNER, site="office", actions=frozenset({"room.read"}), owner_confirmed=True)
        self.assertRaises(Locked, bind, self.scope, self.rooms, self.access)
        self.assertTrue(bind(self.scope, self.rooms, read))
        self.rooms.close(read)
        self.assertRaises(Locked, bind, self.scope, self.rooms, read)

    def test_stale_deleted_or_revoked(self):
        r1 = self.rooms.save(self.access, operation="desk", layout=studio_layout(self.base, shift_um=200000),
                             parent=self.scope.revision)
        self.assertRaises(Locked, bind, self.scope, self.rooms, self.access)
        updated = replace(self.scope, revision=r1["head"])
        self.assertTrue(bind(updated, self.rooms, self.access))
        deleted = self.rooms.delete(self.access, operation="retire", parent=r1["head"])
        self.assertRaises(Locked, bind, updated, self.rooms, self.access)
        self.assertRaises(Locked, bind, replace(updated, revision=deleted["head"]), self.rooms, self.access)

    def test_storage_revocation_while_pending(self):
        self.assertTrue(bind(self.scope, self.rooms, self.access))
        self.rooms.store.fence(generation=1, revoke=OWNER.profile)
        self.assertRaises(Locked, bind, self.scope, self.rooms, self.access)


if __name__ == "__main__":
    unittest.main()
