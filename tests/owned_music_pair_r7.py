"""Cross-reader rehearsal with both storefronts' synthetic QA editions only.

Use the fixture directory created by tests/vp3-player-fixture.mjs with
--recovery --edition. This test never installs roots into the local server.
"""
from hashlib import sha256
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.owned_music_api_r7 import _tab
from app.services.owned_music_r7 import Player
from app.services.vp3_reader_r7 import Album, Trust


def verify(qa, store):
    folder = qa / store

    def read(name):
        return (folder / name).read_bytes()

    def open_album(stream, listener="VP3"):
        # Both purchases use the same listener backup. The Later fixture
        # carries a valid replacement key that cannot unlock older grants.
        owner = qa / listener
        return Album(stream, (owner / "backup.vp3b").read_bytes(), (owner / "secret").read_bytes(),
                     Trust(read("root"), read("snapshot.vp3t")))

    with (folder / "factory.vp3").open("rb") as factory:
        try:
            open_album(factory)
        except ValueError as error:
            assert str(error) == "claim_needed"
        else:
            raise AssertionError("factory copy opened")

    with (folder / "media.vp3").open("rb") as stream:
        try:
            open_album(stream, "Later")
        except ValueError as error:
            assert str(error) == "locked"
        else:
            raise AssertionError("replacement key opened an old grant")

    counts = [0, 0, 0]
    hashes = [sha256() for _ in counts]

    class Output:
        def __init__(self, rate, channels):
            self.route = "local-mock"

        def write(self, frame):
            counts[player.index] += len(frame)
            hashes[player.index].update(frame)

        def close(self):
            pass

    player = Player(Output)
    with (folder / "media.vp3").open("rb") as stream:
        album = open_album(stream)
        assert album.unit.hex() == read("unit").decode("ascii").strip()
        assert not album.damaged and len(album.tracks) == 3
        assert album.tracks[0][0] != album.tracks[2][0]
        assert album.audio(0).name == album.audio(2).name
        video_index = next(i for i, t in enumerate(album.tabs) if t[0] == "video")
        extra = _tab(album, 0, video_index, 0)
        assert set(extra) == {"video_description", "transcript"}
        assert extra["video_description"] and extra["transcript"]
        player.install(album, "")
        now = [100.]
        player.controls.clock = lambda: now[0]
        # Drive the real decoder and the frame commit path without a
        # wall-clock speaker. No audio is written to disk or a device.
        player.playing = True
        assert player.pump()
        session = player.controls.approve(player)
        now[0] += 3601
        try:
            player.controls.dispatch(player, dict(v=1, session=session, seq=1, action="pause"))
        except ValueError as error:
            assert str(error) == "stale"
        else:
            raise AssertionError("expired controller worked")
        assert player.playing and not player.controls.active()
        while player.playing:
            if not player.pump():
                raise AssertionError("playback stopped early")
        for index, count in enumerate(counts):
            audio = album.audio(index)
            assert count == audio.samples * audio.detail[1] * 2
        assert hashes[0].digest() == hashes[2].digest() != hashes[1].digest()
        identity = (album.unit, album.listener, album.binding)
        player.close()

    # A fresh reader can use the original purchase, listener backup and
    # secret after the server and the temporary controller are gone.
    with (folder / "media.vp3").open("rb") as stream:
        restored = open_album(stream)
        assert (restored.unit, restored.listener, restored.binding) == identity
        replacement = Player(Output)
        state = replacement.install(restored, "")
        assert state["sample"] == 0 and not state["controller"]
        replacement.close()
    print(store, "OK", len(counts), "occurrences", sum(counts), "PCM bytes")


if __name__ == "__main__":
    if len(sys.argv) != 2 or not __debug__:
        sys.exit("Usage: python tests/owned_music_pair_r7.py QA")
    with patch("socket.socket.connect", side_effect=AssertionError("network access")):
        qa = Path(sys.argv[1])
        verify(qa, "VP3")
        verify(qa, "Stoneward")
