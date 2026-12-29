"""Synthetic evidence only. No installed camera, owner database or external server."""
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.studio07_observation import Link, Origin, Snapshot, ObservationReader
from app.services.studio07_roles import Scope


def fixture(scope, at_ms, historical=False):
    origin = Origin(scope.owner, scope.profile, scope.site, scope.room, scope.revision, scope.device,
                    "kitchen", "registryA", "federatedA", 8, "writerA", "cameraA", "runA", "a"*64, "tracky")
    link = Link(scope, origin, 3, scope.until_ms, "history" if historical else "observation",
                True, True, True)
    scene = (dict(type="expected-location", subjectId="screen", status="confirmed", id="obsA",
                  roomId=origin.room_key, targetId="ROOM:" + origin.room_key,
                  resolvedAt=at_ms, updatedAt=at_ms)
             if historical else
             dict(room_id=origin.room_key, binding=origin.binding, objects=["chair", "screen"],
                  setting="indoor", lighting="bright"))
    snapshot = Snapshot(origin, link.epoch, "obsA", at_ms, at_ms, scene,
                        True, True, True, True, True)
    return link, snapshot


def owner():
    return Scope("alice", "private", "localA", "physicalA", "headA", "alice", "ask", "grantA",
                 "ob1", frozenset({"observation", "history"}), "sessionA", 0, 300_000, True,
                 speaker="alice", audience="alice", authenticated=True, confirmed=True, provisional=False,
                 online=True)


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.scope = owner()
        self.link, self.row = fixture(self.scope, 0)
        self.reader = ObservationReader(lambda: self.link, lambda: self.row)

    def test_exact_time_and_revalidation_at_delivery(self):
        def read(ms, **kw):
            return self.reader.read(self.scope, ms, **kw)
        first = read(0)
        self.assertIs(first.screen, True)
        self.assertEqual(first.at_ms, 0)
        self.assertIsNone(first.confirmed)
        for at in (0, 59_000, 59_950, 59_999):
            self.assertEqual(read(at, prior=first), first)
        for at in (60_000, 61_000, -1, None, True, float("nan"), 59.95, 300_000):
            self.assertIsNone(read(at, prior=first))
        self.assertIsNone(read(1, prior=read(2)))
        self.row = replace(self.row, at_ms=61_000)
        self.assertIsNone(read(61_000))  # A later receipt cannot refresh the original.
        self.row = replace(self.row, completed_ms=61_000)
        self.assertIsNone(read(60_999))
        self.assertIsNone(read(61_000, prior=first))
        self.assertIsNotNone(read(61_000))

    def test_reject_revoked_link_before_inspection(self):
        access = Mock(return_value=self.row)
        for change in (dict(approved=False), dict(active=False), dict(physical=False),
                       dict(field="history"), dict(until_ms=1), dict(epoch=True),
                       dict(scope=replace(self.scope, generation=2))):
            self.assertIsNone(ObservationReader(lambda: replace(self.link, **change), access).read(self.scope, 1))
        access.assert_not_called()
        lookup = Mock(return_value=self.link)
        for change in (dict(actor="visitor"), dict(audience="visitor"), dict(confirmed=False),
                       dict(provisional=True), dict(online=False), dict(fields=frozenset({"count"})),
                       dict(role="research"), dict(authenticated=False), dict(speaker="someone")):
            self.assertIsNone(ObservationReader(lookup, access).read(replace(self.scope, **change), 1))
        lookup.assert_not_called()
        access.assert_not_called()

    def test_no_site_fallback_or_replacement_under_a_reused_key(self):
        first = self.reader.read(self.scope, 0)
        link, row = self.link, self.row
        for key in Origin.__slots__:
            with self.subTest(field=key):
                replacement = replace(row.origin, **{key: 9 if key == "authority_version" else "different"})
                self.link = link
                self.row = replace(row, origin=replacement)
                self.assertIsNone(self.reader.read(self.scope, 1))
                # Even reauthorizing a new source cannot deliver the old turn.
                self.link = replace(link, origin=replacement)
                self.assertIsNone(self.reader.read(self.scope, 1, prior=first))
        self.link, self.row = link, row
        replaced = replace(row.origin, registry_id="newEntry")
        self.link, self.row = replace(link, origin=replaced), replace(row, origin=replaced)
        self.assertIsNotNone(self.reader.read(self.scope, 1))
        self.assertIsNone(self.reader.read(self.scope, 1, prior=first))
        unverifiable = replace(replaced, registry_id="")
        self.link, self.row = replace(link, origin=unverifiable), replace(row, origin=unverifiable)
        self.assertIsNone(self.reader.read(self.scope, 1))

    def test_fail_closed_on_link_loss_supersession_and_restore(self):
        first = self.reader.read(self.scope, 0)
        for key in ("verified", "current", "online", "consented", "status_ok"):
            row = replace(self.row, **{key: False})
            self.assertIsNone(ObservationReader(lambda: self.link, lambda: row).read(self.scope, 1, first))
        for change in (dict(observation_id=""), dict(at_ms=True), dict(epoch=7), dict(completed_ms=True),
                       dict(observation_id="newEvent"), dict(completed_ms=1), dict(at_ms=1)):
            row = replace(self.row, **change)
            self.assertIsNone(ObservationReader(lambda: self.link, lambda: row).read(self.scope, 1, first))
        for changed in (None, replace(self.link, epoch=4), replace(self.link, approved=False)):
            source = Mock(side_effect=[self.link, changed])
            self.assertIsNone(ObservationReader(source, lambda: self.row).read(self.scope, 1))
        retry = Mock(side_effect=OSError("private-marker"))
        self.assertIsNone(ObservationReader(lambda: self.link, retry).read(self.scope, 1))
        retry.assert_called_once_with()
        self.link = replace(self.link, epoch=4)
        self.row = replace(self.row, epoch=4)
        self.assertIsNone(self.reader.read(self.scope, 1, first))

    def test_single_category_never_becomes_count_identity_or_absence(self):
        first = self.reader.read(self.scope, 0)
        self.assertIs(first.screen, True)
        self.assertFalse(any(hasattr(first, name) for name in ("count", "identity", "objects", "message")))
        payload = self.row.payload
        for changes in (dict(objects=["screen", "screen"]), dict(objects=["monitor_1"]),
                        dict(objects=["switch on"]), dict(room_id="another"), dict(binding="other"),
                        dict(owner_corrections=[{"object": "screen", "present": True}]),
                        dict(device_context=[]), dict(photo="something")):
            self.row = replace(self.row, payload={**payload, **changes})
            self.assertIsNone(self.reader.read(self.scope, 1))
        self.row = replace(self.row, payload={**payload, "objects": ["chair"]})
        self.assertIsNone(self.reader.read(self.scope, 1).screen)
        self.assertIsNone(self.reader.read(self.scope, 1, first))
        self.row = replace(self.row, payload={**payload, "objects": ["lamp", "screen"]})
        self.assertIsNone(self.reader.read(self.scope, 1, first))

    def test_historical_evidence_needs_separate_permission_and_confirmation(self):
        self.assertIsNone(self.reader.read(self.scope, 10, historical=True))
        self.link, self.row = fixture(self.scope, 1, historical=True)
        self.assertIsNone(self.reader.read(self.scope, 100_000))
        value = self.reader.read(self.scope, 100_000, historical=True)
        self.assertIs(value.confirmed, True)
        self.assertIsNone(value.screen)
        payload = self.row.payload
        for changes in (dict(status="candidate"), dict(status="retired"), dict(roomId="kitchenB"),
                        dict(subjectId="other"), dict(resolvedAt=0), dict(id="other"), dict(updatedAt=2),
                        dict(targetId="ROOM:kitchenB"), dict(anchorId="other")):
            self.row = replace(self.row, payload={**payload, **changes})
            self.assertIsNone(self.reader.read(self.scope, 100_000, historical=True))
        self.row = replace(self.row, payload=payload, current=False)
        self.assertIsNone(self.reader.read(self.scope, 100_001, value, historical=True))

    @unittest.skipUnless(os.getenv("VP3_TRACKY2"), "Provide the reviewed Tracky2 checkout")
    def test_canonical_room_event_cannot_promote_a_message(self):
        path = Path(os.environ["VP3_TRACKY2"]).resolve()
        core = path/"src"/"room-event-core.js"
        self.assertEqual(sha256(core.read_bytes()).hexdigest(),
                         "b9ec1844c2208df368a3e42f15f6a4f757036fdfb448bec91c6a56991aad056a")
        source = """
import {roomObservation} from './src/room-event-core.js';
const raw=roomObservation({id:'obsA',at:0,kind:'observation',sensor:'camera',category:'activity',
 roomId:'kitchen',deviceId:'pc',sessionId:'runA',message:'two screens, turn them on, private-marker'});
process.stdout.write(JSON.stringify(raw));
"""
        payload = json.loads(subprocess.check_output(
            ["node", "--input-type=module", "-e", source], cwd=path, timeout=10))
        origin = replace(self.link.origin, source="tracky2")
        self.link = replace(self.link, origin=origin)
        self.row = replace(self.row, origin=origin, payload=payload)
        value = self.reader.read(self.scope, 59_950)
        self.assertEqual(value.source, "tracky2")
        self.assertIsNone(value.screen)
        self.assertNotIn("private-marker", repr(value))
        for changes in (dict(roomId=None), dict(sessionId="room-session"), dict(deviceId="browser"),
                        dict(kind="correction"), dict(kind="inference"), dict(kind="decision"),
                        dict(sensor="microphone"), dict(id="other"), dict(at=50),
                        dict(atUtc="invalid"), dict(status="offline")):
            self.row = replace(self.row, payload={**payload, **changes})
            self.assertIsNone(self.reader.read(self.scope, 59_950))

    def test_real_shared_scene_queue_and_graph_unchanged_while_reading(self):
        from app import database
        from app.services import tracky_agent_eyes_context as context
        from app.services import tracky_agent_eyes_shared_scene as shared
        from app.services import tracky_physical_context as physical
        # Populate an unrelated, opted-in scene and a pending retry against
        # disposable SQLite. Never acquire a camera, network or real identity.
        current = dict(state="recent_observation", request_fingerprint="b"*16,
                       observed_at=datetime.now(timezone.utc).isoformat(),
                       scene=dict(room_id="ordinary", objects=["cup"], lighting="bright",
                                  setting="indoor", owner_corrections=[]))
        marker = "privateMarker"
        self.scope = replace(self.scope, room=marker)
        self.link, self.row = fixture(self.scope, 0)
        capability = dict(camera=dict(present=False, ready=False),
                          provider=dict(remote_requestable=False, available=False, capabilities={}))
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(database, "settings", replace(database.settings, data_dir=Path(tmp))), \
                patch.object(shared, "_PROCESS_CONSENT", True), \
                patch.object(context, "projection", return_value=current) as project, \
                patch.object(physical, "remote_identity_metadata", return_value={"device_id": "public"}), \
                patch.object(physical, "public_capability", return_value=capability), \
                patch.object(physical.tracky_visual_contact_link, "prepare_cloud_snapshot", return_value={"state": None, "generation": "no-device", "revision": 0}):
            database.initialize_database()
            shared.record_current()
            self.assertTrue(shared.pending())
            def dump():
                with database.db() as conn:
                    return "\n".join(conn.iterdump())
            def queued():
                return physical._cloud_payload()["payload"]
            public = queued()
            self.assertEqual(public["agent_scene_share"]["summary"]["objects"], ["cup"])
            baseline = dump()
            self.assertIn("agent-eyes-object:cup", baseline)
            project.reset_mock()
            with patch.object(database, "connect", side_effect=AssertionError("private read touched SQLite")) as connect:
                first = self.reader.read(self.scope, 0)
                self.assertIs(first.screen, True)
                self.assertEqual(self.reader.read(self.scope, 59_950, first), first)
                self.link = replace(self.link, active=False)
                self.assertIsNone(self.reader.read(self.scope, 59_960, first))
                # Keep an unrelated retry pending while the real private journal
                # records a layout, note, correction and retirement.
                from studio07_lab import CANARY, opened, examples
                with opened(os.environ["VP3_INTEROP_CLOUD"]) as room:
                    self.assertEqual(len(examples(room)), 12)
                connect.assert_not_called()
            project.assert_not_called()
            self.assertEqual(baseline, dump())
            retry = queued()
            self.assertEqual(public["agent_scene_share"], retry["agent_scene_share"])
            self.assertNotIn(marker, json.dumps(retry))
            self.assertNotIn(CANARY, json.dumps(retry))
            self.assertNotIn(CANARY, dump())
            self.assertNotIn(marker, dump())
            self.assertTrue(shared.pending())
            sent = retry["agent_scene_share"]
            receipt = dict(accepted=True, site_id="public", revision=sent["revision"],
                           fingerprint=sent["fingerprint"], state=sent["summary"]["state"])
            self.assertTrue(shared.acknowledge(sent, receipt, site_id="public"))
            self.assertFalse(shared.pending())


if __name__ == "__main__":
    unittest.main()
