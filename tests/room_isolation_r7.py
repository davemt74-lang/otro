"""Offline Studio 01 isolation against the Tracky surfaces shipped in HomeServer.

Run python -B tests/room_isolation_r7.py with the same GLB as room_layout_r7.
Tracky's scene consent is NOT the separate Tracky2 device history control.
The private recovery snapshot is expected to contain the room until deletion.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from unittest import TestCase, main
from unittest.mock import patch

ROOM = "private_room_canary_47"
NOTE = "private_note_canary_38"
PUBLIC = "public_sensor_29"


def offline_step(root, step):
    # Initialize every process after redirecting the app database to the fixture.
    data = root / "runtime"
    os.environ.update(HOMESERVER_DATA_DIR=str(data), VP3_OS_HARDWARE_ADAPTER="disabled")
    from room_layout_r7 import asset_file
    from private_store_r7 import KEY
    from app.database import db, initialize_database, settings
    from app.services import (
        tracky_agent_eyes_context as context, tracky_agent_eyes_scene as scene,
        tracky_agent_eyes_shared_scene as shared, tracky_native_diagnosis as diagnosis,
        tracky_physical_context as physical,
    )
    from app.services.private_access_r7 import Scope
    from app.services.private_store import PrivateStore, Refused
    from app.services.room_layout_r7 import STUDIO01_SHA256, studio_layout
    from app.services.room_store_r7 import RoomStore

    assert settings.db_path.parent.resolve() == data
    initialize_database()
    control, member = root / "control", root / "local"
    scope = Scope("owner", "me", "owner", "pc", "owner", ROOM, "owner")
    actions = frozenset({"room.read", "room.save", "room.delete"})
    if step == "create":
        control.mkdir()
        member.mkdir()
    store = PrivateStore(control, scope.account, KEY)
    if step == "create":
        store.initialize([member], level="local", rehearsal=True)
    rooms = RoomStore(store, current=lambda s, site, a: s == scope and site == "office" and a in actions)
    grant = rooms.open(scope, site="office", actions=actions, owner_confirmed=True)

    def clean(source, raw):
        for marker in (ROOM, NOTE, STUDIO01_SHA256, "vp3.studio01.room.v1"):
            assert marker.encode() not in raw, f"Room marker in {source}"

    def inspect(enabled, *, live=True):
        snapshot = shared.snapshot()
        package = physical._cloud_payload()
        assert package["payload"].get("agent_scene_share") == snapshot
        if enabled:
            # Positive control. The test must inspect a populated, pending export.
            assert snapshot["summary"]["room_id"] == PUBLIC and shared.pending()
        elif snapshot:
            assert snapshot["summary"]["state"] == "revoked"
        surfaces = [store.status(), shared.status(), physical.sync_status(),
                    physical.current_context(), diagnosis.diagnose(), package]
        if live:
            surfaces += [rooms.coverage(grant, now=int(time.time())),
                         rooms.receipt(grant, operation="create")]
        clean("diagnostics or prepared upload", json.dumps(surfaces).encode())
        # Includes settings, world history, queued events and ordinary conversations.
        with db() as connection:
            for row in connection.iterdump():
                clean("HomeServer database", row.encode())
        for path in data.rglob("*"):
            if path.is_file():
                clean("runtime file", os.fsencode(path.name) + path.read_bytes())

    observation = dict(state="recent_observation", request_fingerprint="a" * 16,
                       observed_at=datetime.now(timezone.utc).isoformat(),
                       scene=dict(room_id=PUBLIC, objects=["cup"], setting="indoor", lighting="bright"))
    with (patch.object(context, "projection", return_value=observation),
          patch.object(scene, "binding", return_value={}), patch.object(scene, "check_binding"),
          patch.object(physical, "remote_identity_metadata", return_value={"device_id": "test-site"})):
        assert not shared.status()["enabled"]
        if step == "create":
            base = asset_file().read_bytes()
            rooms.save(grant, operation="create", parent=None, base=base,
                       layout=studio_layout(base), notes={"monitorRight": NOTE})
        inspect(False, live=step != "deleted")
        shared.set_sharing(enabled=True, consent=True)
        shared.record_current()
        if step != "deleted":
            room = rooms.read(grant)
            assert room["notes"] == {"monitorRight": NOTE}
            if step == "create":
                rooms.save(grant, operation="edit", parent=room["head"],
                           layout=studio_layout(base, shift_um=200_000))
            else:
                assert room["revision"] == 2
            files, _, _ = store.snapshot(now=int(time.time()))
            record = files["records/" + rooms.record(grant) + ".json"]
            assert ROOM.encode() in record and NOTE.encode() in record
            inspect(True)
            if step == "delete":
                rooms.delete(grant, operation="withdraw", parent=room["head"])
        if step != "create":
            with TestCase().assertRaises(Refused):
                rooms.read(grant)
            files, _, _ = store.snapshot(now=int(time.time()))
            for name, content in files.items():
                clean("new recovery inventory", name.encode() + content)
            inspect(True, live=False)
            shared.set_sharing(enabled=False, consent=True)
            inspect(False, live=False)


class RoomIsolation(TestCase):
    def test_offline_reopen_then_delete_then_restart(self):
        with tempfile.TemporaryDirectory() as root:
            for step in ("create", "delete", "deleted"):
                subprocess.run([sys.executable, "-B", __file__, "--step", root, step], check=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--step"]:
        with patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected network")) as network:
            offline_step(Path(sys.argv[2]).resolve(), sys.argv[3])
            network.assert_not_called()
    else:
        main()
