"""One-time test keys and locally encoded, non-musical signal markers only."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import io
from pathlib import Path
from secrets import token_bytes as rand
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

import av
import numpy as np
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from Cryptodome.Protocol import DH, HPKE

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.vp3_reader_r7 import Album, BLOCK, SAMPLES, Trust, canonical, decode, digest


def new_id():
    return rand(16)


def code(number, size):
    return number.to_bytes(size, "big")


def markers(rate, channels, variable, seconds):
    count = seconds*rate
    signal = np.zeros((channels, count), dtype=np.int16)
    signal[0, 47::3091] = 23000
    if channels == 2:
        signal[1, 286::5011] = -12000
    # The variable stream alternates two approved bit rates at independent
    # frame boundaries. Every seek in this fixture has an empty reservoir.
    layout = "mono" if channels == 1 else "stereo"
    def encode(bps):
        encoder = av.CodecContext.create("libmp3lame", "w")
        encoder.sample_rate, encoder.bit_rate = rate, bps
        encoder.layout, encoder.format = layout, "s16p"
        encoder.options = {"reservoir": "0"}
        source = av.AudioFrame.from_ndarray(signal, format="s16p", layout=layout)
        source.sample_rate = rate
        return list(map(bytes, encoder.encode(source)+encoder.encode(None)))
    packets = encode(192000)
    if variable:
        packets[1::2] = encode(128000)[1::2]
    seek = [[i, sum(map(len, packets[:i]))] for i in range(0, len(packets), 200)]
    return b"".join(packets), [rate, channels, len(packets), 933, 712, seek]


@dataclass
class Copy:
    media: bytes
    backup: bytes
    password: bytes
    root: bytes
    snapshot: bytes
    offset: int
    corrections: bytes | None = None

    def open(self):
        return Album(io.BytesIO(self.media), self.backup, self.password, Trust(self.root, self.snapshot),
                     retained_corrections=self.corrections)


def issue(rate=44100, channels=2, variable=False, seconds=17, *, states=(), edit=lambda *_: None,
          prepare=lambda *_: None, change_grant=lambda *_: None, change_updates=lambda *_: None,
          change_plain=lambda raw: raw, change_fact=lambda *_: None):
    """Ephemeral publisher, personal owner and two wrappers for one recording."""
    signers = {role: Ed25519PrivateKey.generate() for role in ("root", "publisher", "distribution", "purchase", "evidence")}
    keys = {role: sk.public_key().public_bytes_raw() for role, sk in signers.items()}
    ids = {role: digest(pk)[:16] for role, pk in keys.items()}

    def sign(role, kind, body):
        msg = [kind, ids[role], body]
        return msg+[signers[role].sign(canonical(["VP3/1/record"]+msg))]
    publisher, issuer = new_id(), new_id()
    trusted = [[ids[k], keys[k], k, {"publisher": publisher, "evidence": issuer}.get(k), "active"]
               for k in ("publisher", "distribution", "purchase", "evidence")]
    trust = canonical(sign("root", "trust", [1, 1, 100, trusted]))

    unit, holder, listener, edition, root, content, revision, audio, notes, lyrics, o1, o2 = [new_id() for _ in range(12)]
    mp3, info = markers(rate, channels, variable, seconds)
    caption = b"Private test notes. "*12
    cue = canonical([[5, 60, "<img src=x>"], [75, 300, "2"]])
    assets, storage, chunks = [], [], []
    for k, kind, raw, metadata in ((audio, "mp3", mp3, info), (notes, "text", caption, None),
                                    (lyrics, "cues", cue, None)):
        assets.append([k, kind, len(raw), digest(raw), metadata])
        data = zlib.compress(raw) if kind == "text" else raw
        parts = [data[i:i+BLOCK] for i in range(0, len(data), BLOCK)]
        storage.append([k, int(kind == "text"), len(data), [digest(p) for p in parts]])
        chunks.extend(parts)
    rows = [[o1, content, revision, 1, 1, "Markers", None, audio, [["lyrics", "Cues", None, lyrics]]],
            [o2, content, revision, 1, 2, "Markers", None, audio, [["notes", "Notes", None, notes]]]]
    release = ["Output checks", "Fixture", None, None, None, 0, None, None, []]
    part = [new_id(), new_id(), "mix", "unknown", "unknown", None, None, [], None, ["unknown"]]
    origins = [[1, content, revision, audio, "unknown", [o1, o2], [part]]]
    children = [[1, new_id(), root, unit, row[0], 3] for row in rows]
    body = [1, publisher, edition, 120, "album", release, rows, [], assets, origins, []]
    updates = []
    if states:
        fact_key, statement = new_id(), new_id()
        fact = [1, statement, issuer, edition, content, revision, audio, digest(mp3), None, None, None,
                "declared", "mix", "Original", "declaration", "1.0", 120, ["Timing unknown"]]
        change_fact(fact)
        raw = canonical(sign("evidence", "fact", fact))
        assets.append([fact_key, "fact", len(raw), digest(raw), None])
        storage.append([fact_key, 0, len(raw), [digest(raw)]])
        chunks.append(raw)
        body[-1].append([statement, fact_key])
        source = parent = digest(raw)
        for serial, state in enumerate(states, 1):
            replacement = None
            if state == "corrected":
                fact[1], fact[13], fact[16] = new_id(), "Correction", 121+serial
                replacement = sign("evidence", "fact", fact.copy())
            change = [1, issuer, edition, statement, source, serial, parent, 122+serial, state, replacement, None]
            signed = sign("evidence", "update", change)
            updates.append(signed)
            parent = digest(canonical(signed))
    extensions = []
    prepare(body, children, storage, chunks, extensions)
    edit(body, children, storage)
    approval = sign("publisher", "edition", body)
    directory = canonical([1, unit, root, children, approval, storage, extensions])
    start = len(directory)+128
    size = start+sum(len(p)+16 for p in chunks)
    h = b"VP3M\r\n\x1a\n\x01\0\0\0"+code(len(directory)+16, 4)+code(size, 8)+ids["distribution"]+bytes(8)
    k = rand(32)
    box = AESGCM(k)
    index = box.encrypt(bytes(12), directory, b"VP3/1/index"+h)
    seal = signers["distribution"].sign(b"VP3/1/seal"+h+index)
    binding = digest(h+index+seal)
    # Stream into a single buffer even for the 256 MiB boundary rehearsal.
    factory = io.BytesIO()
    factory.write(h+index+seal)
    for j, p in enumerate(chunks, 1):
        factory.write(box.encrypt(code(j, 12), p, b"VP3/1/block"+binding+code(j, 4)+code(len(p), 4)))
    private = X25519PrivateKey.generate()
    pk = private.public_key().public_bytes_raw()
    recipient = digest(canonical(["VP3/1/holder", unit, holder, 1, pk]))
    rights = [1, new_id(), unit, root, edition, digest(canonical(approval)),
              binding, digest(factory.getbuffer()), holder, 1, recipient, 3, 121, k]
    change_grant(rights)
    grant = canonical(sign("purchase", "license", rights))
    prefix = b"VP3L\x01\0\0\0"
    hpke = HPKE.new(receiver_key=DH.import_x25519_public_key(pk), aead_id=HPKE.AEAD.AES256_GCM,
                    info=b"VP3/1/license"+binding)
    payload = change_plain((code(len(grant), 4)+grant).ljust(65480, b"\0"))
    envelope = prefix+hpke.enc+hpke.seal(payload, auth_data=prefix+h)
    secret = rand(32)
    a = b"VP3B\x01\0\0\0"+rand(12)
    owner = canonical([1, listener, 1, private.private_bytes_raw(), pk])
    backup = a+AESGCM(secret).encrypt(a[8:], owner, b"VP3/1/backup"+a)
    corrections = None
    if updates:
        prefix = b"VP3U\x01\0\0\0"
        box = HPKE.new(receiver_key=DH.import_x25519_public_key(pk), aead_id=HPKE.AEAD.AES256_GCM,
                       info=b"VP3/1/update"+binding)
        history = list(reversed(updates))+[updates[0]]
        change_updates(history, lambda row: sign("evidence", "update", row))
        timeline = canonical([1, binding, history])
        corrections = prefix+box.enc+box.seal(timeline, auth_data=prefix+h)
    factory.write(envelope)
    return Copy(factory.getvalue(), backup, base64.urlsafe_b64encode(secret).rstrip(b"="),
                keys["root"], trust, start, corrections)


class ReaderTest(unittest.TestCase):
    def test_signed_profile_negotiation(self):
        from app import owned_music_api_r7 as api
        from app.services.owned_music_r7 import Player
        from unittest.mock import patch
        def film(body, children, storage, parts, extensions):
            key, raw = new_id(), b"private test film"
            body[8].append([key, "mp4", len(raw), digest(raw), [320, 180, 1000, "Stage", []]])
            storage.append([key, 0, len(raw), [digest(raw)]])
            parts.append(raw)
            body[7].append(["video", "Extra", "en", key])
        for prepare, expected, wrong in ((None, "VP3M 1.0", "VP3M 1.1"), (film, "VP3M 1.1", "VP3M 1.0")):
            album = (issue(seconds=1, prepare=prepare) if prepare else issue(seconds=1)).open()
            owner = Player()
            try:
                state = owner.install(album, "")
                with patch.object(api, "player", owner), patch.object(owner.controls, "approve") as approve:
                    desc = api._dispatch(dict(action="describe", ticket=state["ticket"], track=0))
                    self.assertEqual(desc["format"], expected)
                    request = dict(action="allow", ticket=state["ticket"], epoch=state["epoch"],
                                   peer=dict(format=wrong, v=1, requires=["session-only"]))
                    self.assertRaisesRegex(ValueError, "unsupported", api._dispatch, request)
                    approve.assert_not_called()
                    request["peer"]["format"] = expected
                    api._dispatch(request)
                    approve.assert_called_once_with(owner)
            finally:
                owner.close()

    def test_video_is_transcript_only_with_bounded_captions(self):
        from app.owned_music_api_r7 import _tab
        key = new_id()
        def add(body, children, storage, parts, extensions):
            raw = b"opaque optional content"
            detail = [1920, 1080, 1000, "Stage", [[10, 900, "Lights"]]]
            body[8].append([key, "mp4", len(raw), digest(raw), detail])
            storage.append([key, 0, len(raw), [digest(raw)]])
            parts.append(raw)
            body[7].append(["video", "Behind the scenes", "en", key])
        book = issue(seconds=1, prepare=add).open()
        self.assertEqual(_tab(book, 0, 0, 0), dict(video_description="Stage", transcript=["Lights"]))
        self.assertRaises(ValueError, book._small, book.assets[key])
        def overlap(body, *_):
            body[8][-1][-1][-1].append([899, 901, "Overlap"])
        self.assertRaises(ValueError, issue(seconds=1, prepare=add, edit=overlap).open)
        def bad_hash(body, *_):
            body[8][-1][3] = bytes(32)
        broken = issue(seconds=1, prepare=add, edit=bad_hash).open()
        self.assertEqual(broken.damaged, {key})
        self.assertRaises(ValueError, _tab, broken, 0, 0, 0)
        self.assertTrue(next(broken.pcm(0)))

    def test_undecodable_signed_frame_stops_both_occurrences(self):
        def corrupt(body, children, storage, parts, extensions):
            # Headers and reservoir are intact, but the side info is malformed.
            # Keep both hashes valid to exercise the actual decoder.
            parts[0] = parts[0][:6]+bytes([255])*30+parts[0][36:]
            body[8][0][3] = digest(parts[0])
            storage[0][3] = [digest(parts[0])]
        book = issue(seconds=1, prepare=corrupt).open()
        self.assertEqual(book.damaged, {book.audio(0).name})
        for occurrence in (0, 1):
            with self.assertRaisesRegex(ValueError, "damaged_track"):
                next(book.pcm(occurrence))
        self.assertIn("Private", book._small(book.assets[book.tracks[1][8][0][3]]))

    def test_passive_image_constraints(self):
        from PIL import Image
        from types import SimpleNamespace
        from app.services.vp3_reader_r7 import _picture
        for kind in ("png", "jpeg"):
            asset = SimpleNamespace(kind=kind, detail=[20, 15])
            output = io.BytesIO()
            Image.new("RGB", (20, 15), "red").save(output, kind.upper())
            source = output.getvalue()
            self.assertTrue(_picture(source, asset).startswith(b"\x89PNG"))
            cases = [source+b"hidden"]
            if kind == "png":
                cases.append(source[:-1]+bytes([source[-1] ^ 1]))
            else:
                cases.append(source[:2]+b"\xff\xfe\x00\x06test"+source[2:])
                cases.append(source.replace(b"\xff\xc0", b"\xff\xc1", 1))
            for bad in cases:
                with self.assertRaises((ValueError, OSError)):
                    _picture(bad, asset)

    def test_release_and_tab_language_tags(self):
        from app.services.vp3_reader_r7 import _language
        for tag in ("es-419", "zh-Hant-TW", "de-CH-1901", "i-ami", "en-US-u-ca-gregory", "x-home"):
            _language(tag)
        for tag in ("a", "x", "en-us-us", "en-x", "en-a", "en-a-ca-a-ua", "en-abcde-ABCDE"):
            self.assertRaises(ValueError, _language, tag)

    def test_signed_release_history(self):
        signer = Ed25519PrivateKey.generate()
        root = signer.public_key().public_bytes_raw()
        publisher = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
        namespace = new_id()
        original = [digest(publisher)[:16], publisher, "publisher", namespace, "active"]
        retired = original[:4]+["retired"]
        compromised = original[:4]+["compromised"]
        issued = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
        purchase = [digest(issued)[:16], issued, "purchase", None, "active"]

        def snapshot(gen, entries):
            msg = ["trust", digest(root)[:16], [1, gen, 100, entries]]
            return canonical(msg+[signer.sign(canonical(["VP3/1/record"]+msg))])

        first = snapshot(2, [original])
        second = snapshot(3, [purchase, retired])
        self.assertEqual(Trust.release_upgrade(root, first, first).generation, 2)
        verified = Trust.release_upgrade(root, first, second)
        self.assertEqual(verified.public(original[0], "publisher", namespace), publisher)
        for bad in (snapshot(1, [original]), snapshot(2, [retired]), snapshot(3, [purchase]),
                    snapshot(3, [original[:3]+[new_id(), "active"]]),
                    snapshot(3, [original[:2]+["evidence", namespace, "active"]]),
                    second[:-1], snapshot(3, [original, retired])):
            with self.assertRaises(ValueError):
                Trust.release_upgrade(root, first, bad)
        revoked = snapshot(3, [compromised])
        with self.assertRaises(ValueError):
            Trust.release_upgrade(root, first, revoked).public(original[0], "publisher", namespace)
        with self.assertRaises(ValueError):
            Trust.release_upgrade(root, revoked, snapshot(4, [original]))

    def test_trim_seek_block_and_repeat(self):
        for rate, channels, variable in ((44100, 2, False), (48000, 1, True), (48000, 2, True), (44100, 1, False)):
            with self.subTest(rate=rate, channels=channels, variable=variable):
                album = issue(rate, channels, variable).open()
                self.assertFalse(album.damaged)
                asset = album.audio(0)
                self.assertGreater(asset.size, BLOCK)
                continuous = b"".join(album.pcm(0))
                self.assertEqual(len(continuous), asset.samples*2*channels)
                self.assertGreater(np.max(np.frombuffer(continuous, dtype="<i2")), 2000)
                for position in (2, 211*SAMPLES+3, asset.samples//2, asset.samples-1):
                    jump = b"".join(album.pcm(1, position))
                    self.assertEqual(digest(jump), digest(continuous[position*2*channels:]))
                self.assertNotEqual(album.tracks[0][0], album.tracks[1][0])
                self.assertEqual(album._small(album.assets[album.tracks[0][8][0][3]])[0][2], "<img src=x>")

    def test_wire_refusals(self):
        from dataclasses import replace
        f = issue(seconds=1)
        for changed in (replace(f, password=issue(seconds=1).password), replace(f, root=rand(32)),
                        replace(f, media=f.media[:-1]), replace(f, media=f.media+b"x"),
                        replace(f, media=f.media[:-65536]), replace(f, media=f.media[:-32]+rand(32)),
                        replace(f, media=f.media[:30]+rand(8)+f.media[38:])):
            with self.assertRaises(ValueError):
                changed.open()
        for raw in (b"\x18\0", b"\xa0", b"\x9f\xff", b"\x81"*20+b"\x01", b"\x00\x00"):
            self.assertRaises(ValueError, decode, raw)
        for mutate in (lambda m, c, s: c[1].__setitem__(1, c[0][1]),
                       lambda m, c, s: c[0].__setitem__(5, 1), lambda m, c, s: m.__setitem__(6, []),
                       lambda m, c, s: m[6][0].__setitem__(8, [["script", "bad", None, ""]]),
                       lambda m, c, s: s[0].__setitem__(1, 1)):
            with self.assertRaises(ValueError):
                issue(seconds=1, edit=mutate).open()

    def test_corrected_and_withdrawn_statement_across_both_occurrences(self):
        for states in (("corrected",), ("corrected", "withdrawn"), ("corrected", "disputed", "confirmed")):
            f = issue(seconds=1, states=states)
            sold = digest(f.media)
            album = f.open()
            self.assertFalse(album.evidence_gap or album.damaged)
            for track in album.tracks:
                if states[-1] == "withdrawn":
                    self.assertNotIn(track[0], album.evidence)
                else:
                    self.assertEqual(album.evidence[track[0]][0]["credit"], "Correction")
            f.corrections = f.corrections[:-1]
            damaged = f.open()
            self.assertTrue(damaged.evidence_gap)
            self.assertFalse(damaged.evidence)
            self.assertEqual(digest(f.media), sold)
            self.assertEqual(next(damaged.pcm(0)), next(album.pcm(0)))

    def test_complete_dispute_withholds_credit_without_a_chain_gap(self):
        from app.owned_music_api_r7 import _describe
        album = issue(seconds=1, states=("disputed",)).open()
        self.assertFalse(album.evidence_gap or album.history_invalid or album.damaged)
        for position in range(len(album.tracks)):
            view = _describe(album, position)
            self.assertEqual(view["evidence"], [])
            self.assertEqual(view["history"][0]["state"], "disputed")
            self.assertEqual(view["history"][0]["serial"], 1)
            self.assertTrue(view["gap"])
            self.assertTrue(next(album.pcm(position)))

    def test_signed_findings_need_supported_scope_and_method(self):
        for index, value in ((15, "2.0"), (14, "Human performance verified"), (12, "voice"),
                             (11, "captured"), (11, "matched")):
            f = issue(seconds=1, states=("confirmed",), change_fact=lambda fact: fact.__setitem__(index, value))
            album = f.open()
            self.assertFalse(album.evidence)
            self.assertTrue(album.evidence_gap)
            self.assertTrue(next(album.pcm(0)))

    def test_private_history_framing_and_retention(self):
        from app.services.owned_history_r7 import layout, open_verified
        self.assertEqual(layout(None), [0]*4)
        self.assertEqual(layout("0,4096,0,0,99"), [0, 4096, 0, 0, 99])
        for invalid in ("0,0", "0,0,0,0,0", "1,2,3,4,+5", "0,0,0,4097", "0,1048577,0,0",
                        "0,0,0,0"+",57"*65, "0,0,0,0"+",1048576"*17):
            with self.assertRaisesRegex(ValueError, "record_limit"):
                layout(invalid)
        test = issue(seconds=1, states=("corrected",))
        with tempfile.TemporaryDirectory() as profile:
            def reopen(*packets, owner=True):
                return open_verified(Path(profile), [(test.root, test.snapshot)], io.BytesIO(test.media),
                                     test.backup, test.password, digest(test.media),
                                     [b"", b"", b"", b"", *packets], lambda: owner)
            with self.assertRaises(ValueError):
                reopen(test.corrections, owner=False)
            first = reopen()
            self.assertEqual(first.evidence[first.tracks[0][0]][0]["credit"], "Original")
            corrected = reopen(test.corrections)
            self.assertEqual(corrected.evidence[corrected.tracks[1][0]][0]["credit"], "Correction")
            with self.assertRaisesRegex(ValueError, "invalid_updates"):
                reopen(test.corrections[:-1])
            self.assertEqual(reopen().evidence, corrected.evidence)
            from app.owned_music_api_r7 import _tab
            corrected.tabs = [["credits", "Credits", None, corrected.tracks[1][8][0][3]]]
            self.assertIn("Correction", _tab(corrected, 0, 0, 0)["text"])
            self.assertNotIn("Private test notes", _tab(corrected, 0, 0, 0)["text"])
            self.assertIn("Private test notes", _tab(corrected, 1, 1, 0)["text"])

    def test_recovered_files_decode_with_independent_pins(self):
        from app.services import music_recovery_r7 as recovery
        from app.services import vp3_reader_r7 as reader
        f = issue(seconds=1, states=("corrected",))
        a = f.open()
        listener = a.listener.hex()
        offered = recovery.Issued("vp3", "gift", "line1", 1, a.unit.hex(), listener)
        files = {"personal.vp3": f.media, "owner.vp3b": f.backup, "trust": f.snapshot,
                 "incident": b"synthetic incident history", "corrections": f.corrections,
                 "reader": Path(reader.__file__).read_bytes(),
                 "decoder": Path(av.codec.context.__file__).read_bytes()}
        members = tuple(sorted((k, len(raw), digest(raw).hex()) for k, raw in files.items()))
        m = recovery.Manifest(offered, 1, members)
        with tempfile.TemporaryDirectory() as target:
            path = Path(target).resolve()/"private-r7"/"music"
            path.mkdir(parents=True)
            key = rand(32)
            def open_kit():
                return recovery.MusicKit(path, listener, key, authorize=lambda x: x == m,
                                         owner=lambda user, local: user == listener and local == "test")
            self.assertFalse(open_kit().retain(m, files, initialize=True)["local_playback"])
            def verify(secret):
                proof = recovery.OfflineKitReader(trust=Trust(f.root, f.snapshot), unlock_secret=secret,
                                                  installed_reader_sha256=digest(files["reader"]).hex(),
                                                  installed_decoder_sha256=digest(files["decoder"]).hex())
                return open_kit().review(m, installation="test", reader=proof)
            self.assertRaises(ValueError, verify, b"wrong")
            valid = verify(f.password)
            self.assertTrue(valid["local_playback"] and valid["file_verified"])
            self.assertFalse(valid["remote_grants"] or valid["backup_verified"] or valid["available_offline"])

    def test_damage_localized(self):
        f = issue()
        f.media = f.media[:f.offset]+rand(8)+f.media[f.offset+8:]
        a = f.open()
        self.assertIn(a.audio(0).name, a.damaged)
        self.assertRaises(ValueError, next, a.pcm(1))
        self.assertIn("Private", a._small(a.assets[a.tracks[1][8][0][3]]))


class OutputTest(unittest.TestCase):
    def test_failed_stream_close_still_retires_listener(self):
        from app.services.owned_music_r7 import Player
        play = Player()
        self.addCleanup(play.close)
        old = issue(seconds=1).open()
        ticket = play.install(old, "")["ticket"]
        play.act(ticket, "seek", 321)
        with patch.object(old.stream, "close", side_effect=OSError("temporary stream error")):
            with self.assertRaises(OSError):
                play.act(ticket, "close")
        old.stream.close()
        self.assertEqual(play.status(), {"state": "empty", "ticket": ""})
        self.assertIsNone(play.album)
        self.assertFalse(play.positions)
        fresh = play.install(issue(seconds=1).open(), "")
        self.assertNotEqual(fresh["ticket"], ticket)
        self.assertEqual(fresh["sample"], 0)
        with self.assertRaisesRegex(ValueError, "stale"):
            play.act(ticket, "close")

    def test_stuck_decoder_stops_without_spawning_replacements(self):
        from threading import Event
        from app.services.owned_music_r7 import Player
        entered, resume = Event(), Event()
        opened = []
        play = Player(lambda *_: opened.append(True))
        self.addCleanup(play.close)
        album = issue(seconds=1).open()
        source = album.pcm
        ticket = play.install(album, "")["ticket"]

        def stalled(track, sample):
            entered.set()
            resume.wait(5)
            yield from source(track, sample)

        with patch.object(album, "pcm", stalled), patch.object(play._ahead, "wait_seconds", .12):
            try:
                play.act(ticket, "play")
                self.assertTrue(entered.wait(1))
                worker = play._ahead.worker
                for attempt in range(2):
                    consumer = play.thread
                    if consumer:
                        consumer.join(1)
                        self.assertFalse(consumer.is_alive())
                    status = play.status()
                    self.assertEqual(status["reason"], "output_uncertain")
                    self.assertFalse(status["requested"])
                    self.assertEqual(status["sample"], 0)
                    self.assertIs(play._ahead.worker, worker)
                    self.assertIsNone(play.decoder)
                    with self.assertRaisesRegex(ValueError, "choose_position"):
                        play.act(ticket, "play")
                    if attempt == 0:
                        play.act(ticket, "seek", 0)
                        play.act(ticket, "play")
            finally:
                resume.set()
            worker.join(1)
            self.assertFalse(worker.is_alive())
            self.assertFalse(play._ahead.frames)
            self.assertFalse(opened)

    def test_slow_decode_does_not_hold_controls_or_replay_after_seek(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from types import SimpleNamespace
        from app.services.owned_music_r7 import Player
        entered, resume = Event(), Event()
        frames = []
        output = SimpleNamespace(write=frames.append, close=lambda: None)
        play = Player(lambda *_: output)
        self.addCleanup(play.close)
        album = issue(seconds=1).open()
        source = album.pcm
        token = play.install(album, "")["ticket"]
        play.playing = True

        def delayed(track, sample):
            if not sample:
                entered.set()
                resume.wait(4)
            yield from source(track, sample)

        with patch.object(album, "pcm", delayed), ThreadPoolExecutor(2) as pool:
            pending = pool.submit(play.pump)
            try:
                self.assertTrue(entered.wait(2))
                pool.submit(play.hold, "mic").result(1)
                self.assertEqual(play.status()["sample"], 0)
                self.assertEqual(pool.submit(play.act, token, "seek", 3000).result(1)["sample"], 3000)
                self.assertFalse(pending.result(1))
                self.assertFalse(play.pump())
            finally:
                resume.set()
            self.assertEqual(frames, [])
            play.release("mic")
            self.assertTrue(play.pump())
            self.assertEqual(frames, [next(source(0, 3000))])

    def test_blocked_read_ahead_keeps_verified_frames_and_live_voice_gain(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from types import SimpleNamespace
        from app.services.owned_music_r7 import Player
        entered, resume = Event(), Event()
        frames = []
        output = SimpleNamespace(write=frames.append, close=lambda: None)
        play = Player(lambda *_: output)
        self.addCleanup(play.close)
        album = issue(seconds=1).open()
        source = album.pcm
        expected = list(source(0))
        play.install(album, "")
        play.playing = True

        def delayed(track, sample):
            for i, item in enumerate(source(track, sample)):
                if i == 8:
                    entered.set()
                    resume.wait(4)
                yield item

        with patch.object(album, "pcm", delayed), ThreadPoolExecutor(1) as pool:
            try:
                self.assertTrue(play.pump())
                self.assertTrue(entered.wait(2))
                play.voice(True)
                self.assertTrue(pool.submit(play.pump).result(1))
                play.voice(False)
                for _ in range(6):
                    self.assertTrue(pool.submit(play.pump).result(1))
                expected[1] = (np.frombuffer(expected[1], dtype="<i2")//5).astype("<i2").tobytes()
                self.assertEqual(frames, expected[:8])
                pending = pool.submit(play.pump)
                play.close()
                self.assertFalse(pending.result(1))
                self.assertEqual(play.status()["state"], "empty")
            finally:
                resume.set()
        self.assertEqual(frames, expected[:8])

    def test_waiting_audio_reads_before_next_large_tab_chunk(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        import time
        f = issue(seconds=1)
        book = f.open()
        entered, resume = Event(), Event()
        positions = []

        class Slow(io.BytesIO):
            def read(self, size):
                positions.append(self.tell())
                if len(positions) == 1:
                    entered.set()
                    resume.wait(4)
                return super().read(size)

        book.stream = Slow(f.media)
        with ThreadPoolExecutor(3) as pool:
            try:
                first = pool.submit(book._read, 10, 1)
                self.assertTrue(entered.wait(1))
                tab = pool.submit(book._read, 20, 1)
                sound = pool.submit(book._read, 30, 1, audio=True)
                deadline = time.monotonic()+1
                while time.monotonic() < deadline:
                    with book._cursor:
                        if book._audio_waiting:
                            break
                    time.sleep(.001)
                else:
                    self.fail("audio did not queue")
            finally:
                resume.set()
            for offset, task in ((10, first), (20, tab), (30, sound)):
                self.assertEqual(task.result(1), f.media[offset:offset+1])
        self.assertEqual(positions, [10, 30, 20])

    def test_selection_waits_for_one_frame_even_without_scheduler_yield(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        import time
        from types import SimpleNamespace
        from app.services import owned_music_r7 as music

        started = threading.Event()
        release = threading.Event()
        frames = []

        class PacingSink:
            def __init__(self, *_):
                pass

            def write(self, _):
                frames.append(play.index)
                started.set()
                if len(frames) == 1:
                    release.wait(3)
                time.sleep(.01)

            def close(self):
                pass

        play = music.Player(PacingSink)
        self.addCleanup(play.close)
        token = play.install(issue(seconds=2).open(), "")["ticket"]
        # A busy Windows runner can immediately schedule the same audio
        # thread again. The waiting command must still get the next turn.
        with patch.object(music, "time", SimpleNamespace(sleep=lambda _: None)), ThreadPoolExecutor(1) as pool:
            play.act(token, "play")
            try:
                self.assertTrue(started.wait(2))
                change = pool.submit(play.act, token, "select", 1)
                until = time.monotonic() + 2
                while time.monotonic() < until:
                    with play.lock._gate:
                        if play.lock._queue:
                            break
                    time.sleep(.001)
                else:
                    self.fail("Selection never queued")
            finally:
                release.set()
            self.assertEqual(change.result(1)["track"], 1)
            play.act(token, "pause")
            self.assertEqual(frames.count(0), 1)
            self.assertEqual(play.index, 1)
            self.assertTrue(play.status()["sample"] < play.status()["length"])

    def test_61_seconds_mic_call_duck_replay_and_device_loss(self):
        from app.services import device_audio
        from app.services.owned_music_r7 import Player
        from types import SimpleNamespace
        samples = bytearray()
        class TestSpeaker:
            def __init__(self, rate, channels):
                pass
            def write(self, data):
                samples.extend(data)
                return False
            def close(self):
                pass
        class TestMic:
            def __init__(self, **kwargs):
                pass
            def start(self):
                pass
            def stop(self):
                pass
            def close(self):
                pass

        album = issue(48000, 1, True, 63).open()
        expected = b"".join(album.pcm(0))
        play = Player(output=TestSpeaker)
        self.addCleanup(play.close)
        token = play.install(album, "")["ticket"]
        play.playing = True  # Deterministic output clock for this test.
        for _ in range(16):
            self.assertTrue(play.pump())
        with patch.object(device_audio, "_owned", play), \
                patch.object(device_audio, "_sounddevice", return_value=SimpleNamespace(RawInputStream=TestMic)):
            capture = device_audio.DeviceAudio()
            capture.start_capture()
            frozen = play.sample
            self.assertFalse(play.pump())
            capture.cancel_capture()
            self.assertEqual(play.sample, frozen)
            self.assertTrue(play.pump())
            capture.start_stream_capture(lambda *_: None)
            self.assertFalse(play.pump())
            capture.stop_stream_capture()
            self.assertTrue(play.pump())
        self.assertEqual(samples, expected[:len(samples)])
        start = len(samples)
        play.voice(True)
        play.pump()
        play.voice(False)
        quiet = np.frombuffer(expected[start:len(samples)], dtype="<i2")//5
        self.assertEqual(samples[start:], quiet.tobytes())
        start = len(samples)
        while play.sample < 61*48000:
            play.pump()
        # A replaced remote ticket and an independent controller going
        # offline cannot stop a local listener or switch the occurrence.
        self.assertRaises(ValueError, play.act, "other", "close")
        self.assertEqual(play.status()["state"], "playing")
        play.pump()
        self.assertEqual(samples[start:], expected[start:len(samples)])
        play.act(token, "seek", album.audio(0).samples-1)
        stale = play.epoch
        play.pump()
        self.assertRaises(ValueError, play.act, token, "seek", 177, epoch=stale)
        self.assertEqual(samples[-2:], expected[-2:])
        self.assertEqual((play.index, play.sample), (1, 0))
        self.assertEqual(len(play.positions), 2)
        play.act(token, "repeat", True)
        play.act(token, "seek", album.audio(1).samples-1)
        play.pump()
        self.assertEqual((play.index, play.sample), (1, 0))
        with patch.object(play.sink, "write", side_effect=OSError):
            play._run()
        self.assertEqual(play.status()["reason"], "output_uncertain")
        self.assertRaises(ValueError, play.act, token, "play")
        play.act(token, "close")
        new = play.install(issue(seconds=1).open(), "")["ticket"]
        self.assertNotEqual(token, new)
        self.assertRaises(ValueError, play.act, token, "seek", 1)
        self.assertEqual(play.sample, 0)

    def test_restored_index_and_renamed_upload(self):
        from app.services import homeserver_media_server as media, knowledge
        from app.services.private_media_policy import public_file, private_media_path
        from contextlib import closing
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            path = root/"ordinary.mp3"
            path.write_bytes(b"ordinary")
            self.assertTrue(public_file(path))
            for reserved in ("vp3-vault/test.mp3", "vp3-staging/clip.wav", "test.VP3U", "cover.vp3t.png"):
                self.assertTrue(private_media_path(reserved))
            with patch.object(media, "_ensure_app"), patch.object(media.homeserver_app_resources, "sqlite_path",
                    return_value=root/"fixture.db"), closing(media._connect()) as db:
                db.execute("INSERT INTO media_roots(root_id,label,root_path) VALUES('r','R',?)", (str(root),))
                db.execute("""INSERT INTO media_items(media_id,root_id,relative_path,file_name,title,media_type,
                              mime_type,extension,size_bytes,mtime_ns,scan_generation)
                              VALUES ('id','r','ordinary.mp3','ordinary.mp3','test','audio','audio/mpeg','.mp3',8,0,1)""")
                count = lambda: db.execute("SELECT count(*) FROM public_media_items").fetchone()[0]
                self.assertEqual(count(), 1)
                for signature in (b"VP3M", b"VP3B", b"VP3U"):
                    path.write_bytes(signature+bytes(4))
                    self.assertFalse(public_file(path))
                    self.assertEqual(count(), 0)
                    self.assertRaises(knowledge.KnowledgeImportError, knowledge.extract_text, "ordinary.txt",
                                      path.read_bytes())
                self.assertEqual(db.execute("SELECT count(*) FROM media_items").fetchone()[0], 1)

    def test_disconnected_or_disguised_source_preserves_public_queue_privately(self):
        from app.services import homeserver_media_server as media, homeserver_music_server as music
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root/"tracks"
            source.mkdir()
            file = source/"example.mp3"
            file.write_bytes(b"public-test")
            with patch.object(media, "_ensure_app"), patch.object(music, "_ensure_app"), \
                    patch.object(media, "_require_files_permission"), \
                    patch.object(media.homeserver_app_resources, "enforce_sqlite_quota"), \
                    patch.object(media.homeserver_app_resources, "sqlite_path", side_effect=lambda app, name: root/name):
                rid = media.add_root(str(source))["root"]["root_id"]
                self.assertEqual(media.scan(rid)["library_count"], 1)
                music.sync()
                mid = music.tracks()["tracks"][0]["media_id"]
                music.favorite(mid)
                music.queue_add(mid)
                source.rename(root/"offline")
                self.assertEqual(media.scan(rid)["library_count"], 1)
                self.assertEqual(music.sync()["tracks"], 0)
                self.assertFalse(music.queue()["queue"])
                (root/"offline").rename(source)
                media.scan(rid)
                self.assertTrue(music.queue()["queue"])
                file.write_bytes(b"VP3M-test")
                self.assertFalse(music.queue()["queue"])
                self.assertEqual(media.scan(rid)["library_count"], 0)
                self.assertEqual(music.sync()["tracks"], 0)
                self.assertEqual(music.favorites()["count"], 0)
                self.assertRaises(music.MusicServerError, music.playback, "play", mid)
                file.write_bytes(b"public-test")
                media.scan(rid)
                music.sync()
                self.assertEqual(music.favorites()["count"], 1)
                self.assertEqual(music.queue()["queue"][0]["media_id"], mid)

    def test_tab_does_not_block_playback_or_disclose_after_lock(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from app import owned_music_api_r7 as api
        self.addCleanup(api.player.close)
        album = issue(seconds=1).open()
        state = api.player.install(album, "")
        entered, resume = Event(), Event()
        command = dict(ticket=state["ticket"], action="tab", track=0, index=0, slide=0)
        tab = api._tab

        def slow(*args):
            ready = tab(*args)
            entered.set()
            self.assertTrue(resume.wait(3))
            return ready

        with patch.object(api, "_tab", slow), ThreadPoolExecutor(max_workers=2) as pool:
            result = pool.submit(api._dispatch, command)
            try:
                self.assertTrue(entered.wait(1))
                with self.assertRaisesRegex(ValueError, "loading"):
                    api._dispatch(command)
                self.assertEqual(pool.submit(api.player.status).result(1)["ticket"], state["ticket"])
                pool.submit(api.player.close).result(1)
            finally:
                resume.set()
            with self.assertRaisesRegex(ValueError, "stale"):
                result.result(1)

    def test_local_owner_api(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app import owned_music_api_r7 as api
        app = FastAPI()
        app.include_router(api.router)
        self.addCleanup(api.player.close)
        f = issue(seconds=1)
        origin = "http://127.0.0.1:4377"
        url = "/api/v1/control/owned-music-r7"
        payload = code(len(f.backup), 2)+f.password+f.backup+f.media
        headers = {"Origin": origin, "X-VP3-Local": "owned-music-r7", "Content-Type": "application/octet-stream"}
        # No owner profile is initialized by the test. Use the disposable cookie check.
        from types import SimpleNamespace
        fake = SimpleNamespace(owner_session_matches=lambda s: s == "owner")
        with patch.dict(sys.modules, {"app.security": fake}), TestClient(app, base_url=origin) as c:
            # Starlette test transport identifies itself as testclient.
            from starlette.requests import Request
            with patch.object(Request, "client", SimpleNamespace(host="127.0.0.1")):
                self.assertEqual(c.post(url+"/open", content=payload, headers=headers).status_code, 403)
                c.cookies.set("homeserver_owner", "owner")
                self.assertEqual(c.post(url+"/open", content=payload,
                    headers=headers | {"Origin": "https://third.invalid"}).status_code, 403)
                with patch.object(api, "QA_AUTHORITIES", ()):
                    self.assertEqual(c.post(url+"/open", content=payload, headers=headers).json()["error"],
                                     "trust_required")
                from dataclasses import replace
                with tempfile.TemporaryDirectory() as private, \
                        patch.object(api, "settings", replace(api.settings, data_dir=Path(private))), \
                        patch.object(api, "QA_AUTHORITIES", ((f.root, f.snapshot),)):
                    result = c.post(url+"/open", content=payload, headers=headers)
                    self.assertEqual(result.status_code, 200, result.text)
                    self.assertIn("no-store", result.headers["cache-control"])
                    token = result.json()["ticket"]
                    headers["Content-Type"] = "application/json"
                    view = c.post(url, headers=headers, json=dict(ticket=token, action="describe", track=0)).json()
                    self.assertEqual(len(view["tracks"]), 2)
                    line = c.post(url, headers=headers, json=dict(ticket=token, action="tab", track=0,
                                                                    index=0, slide=0)).json()
                    self.assertEqual(line["cues"][0][2], "<img src=x>")
                    self.assertNotIn(f.password.decode(), str(result.json()))
                    self.assertEqual(c.post(url, headers=headers, json=dict(ticket=token, action="close",
                                                                                  epoch=result.json()["epoch"], value=None)).json()["state"], "empty")


class PrivateRouteTest(unittest.TestCase):
    """In-memory PortAudio boundary. Never inspect or open real devices."""

    def setUp(self):
        from types import SimpleNamespace
        from app.services import device_audio
        from app.services.owned_music_r7 import Player
        self.devices = {i: dict(index=i, name=name, hostapi=1)
                        for i, name in ((31, "Earpiece"), (32, "Room"))}
        self.default = 31
        self.config = SimpleNamespace(output_device=None)
        self.opened, self.writes, self.aborted = [], [], []
        self.player = Player()
        self.token = self.player.install(issue(seconds=1).open(), "")["ticket"]
        for name, value in (("_sounddevice", self), ("config", self.config)):
            replacement = patch.object(device_audio, name, return_value=value)
            replacement.start()
            self.addCleanup(replacement.stop)
        self.addCleanup(self.player.close)

    def query_devices(self, selector, kind):
        self.assertEqual(kind, "output")
        return self.devices[self.default if selector is None else selector]

    def RawOutputStream(self, *, device, **options):
        from types import SimpleNamespace
        self.opened.append(device)
        stream = SimpleNamespace(device=device, start=lambda: None, stop=lambda: None, close=lambda: None,
                                 abort=lambda: self.aborted.append(device))
        stream.write = lambda data: self.writes.append(stream.device)
        return stream

    def test_first_output_pinned_before_waiting_for_decoder(self):
        from threading import Event
        entered, resume = Event(), Event()
        album = self.player.album
        source = album.pcm

        def delayed(*args):
            entered.set()
            resume.wait(5)
            yield from source(*args)

        with patch.object(album, "pcm", delayed):
            try:
                self.player.act(self.token, "play")
                worker = self.player.thread
                self.assertTrue(entered.wait(3))
                self.default = 32
            finally:
                resume.set()
            worker.join(4)
            self.assertFalse(worker.is_alive())
        self.assertEqual(self.opened, [])
        self.assertEqual(self.writes, [])
        self.assertEqual(self.player.reason, "output_uncertain")
        self.assertRaisesRegex(ValueError, "choose_position", self.player.act, self.token, "play")
        self.player.act(self.token, "seek", 0)
        self.player.playing = True
        self.assertTrue(self.player.pump())
        self.assertEqual(self.writes, [32])

    def test_active_change_or_disconnect_withdraws_control_before_next_frame(self):
        for mode in ("default", "disconnect", "ambiguous", "replaced", "fallback"):
            with self.subTest(mode=mode):
                self.devices[31] = dict(index=31, name="Earpiece", hostapi=1)
                self.default = 31
                self.player.act(self.token, "seek", 0)
                self.player.playing = True
                self.assertTrue(self.player.pump())
                sample = self.player.sample
                before = len(self.writes)
                session = self.player.controls.approve(self.player)
                if mode == "default":
                    self.default = 32
                elif mode == "disconnect":
                    del self.devices[31]
                elif mode == "ambiguous":
                    self.devices[31]["index"] = None
                elif mode == "replaced":
                    self.devices[31]["name"] = "Other"
                else:
                    self.player.sink.stream.device = 32
                self.assertFalse(self.player.pump())
                self.assertEqual(self.player.sample, sample)
                self.assertEqual(len(self.writes), before)
                self.assertEqual(self.aborted[-1], 31)
                self.assertIsNone(self.player.controls.active())
                for action in ("play", "seek", "select"):
                    data = dict(v=1, session=session, seq=1, action=action)
                    self.assertRaisesRegex(ValueError, "stale", self.player.controls.dispatch,
                                           self.player, data)
                self.assertRaisesRegex(ValueError, "choose_position", self.player.act, self.token, "play")
                self.assertEqual(self.player.reason, "output_uncertain")

    def test_unknown_route_refused_and_explicit_output_preserved(self):
        self.devices[31]["index"] = -1
        self.assertEqual(self.player.act(self.token, "play")["reason"], "output_uncertain")
        self.assertFalse(self.opened)
        self.assertFalse(self.writes)
        self.devices[31]["index"] = 31
        self.config.output_device = 31
        self.player.act(self.token, "seek", 0)
        self.player.playing = True
        self.assertTrue(self.player.pump())
        self.default = 32
        self.assertTrue(self.player.pump())
        self.assertEqual(self.writes, [31, 31])

    def test_remote_resume_cannot_move_paused_output(self):
        self.player.playing = True
        self.assertTrue(self.player.pump())
        controls = self.player.controls
        session = controls.approve(self.player)
        controls.dispatch(self.player, dict(v=1, session=session, seq=1, action="pause"))
        self.default = 32
        controls.dispatch(self.player, dict(v=1, session=session, seq=2, action="play"))
        self.assertIsNone(controls.active())
        self.assertEqual(self.player.reason, "output_uncertain")
        self.assertEqual(self.opened, [31])
        self.assertEqual(self.writes, [31])


class TransportTest(unittest.TestCase):
    def setUp(self):
        from app.services.owned_music_r7 import Player
        from app.services.owned_controls_r7 import Controls
        self.writes = []
        self.route = "earpiece"
        self.now = 0
        class Output:
            def __init__(sink, *args):
                sink.route = self.route
            def write(sink, data):
                self.writes.append((sink.route, len(data)))
                return False
            def close(sink):
                pass
        self.player = Player(Output)
        self.addCleanup(self.player.close)
        self.ctrl = Controls(clock=lambda: self.now)
        self.player.controls = self.ctrl
        self.token = self.player.install(issue(seconds=2).open(), "")["ticket"]
        with self.assertRaisesRegex(ValueError, "start_locally"):
            self.ctrl.approve(self.player)
        self.player.playing = True
        self.assertTrue(self.player.pump())
        self.session = self.ctrl.approve(self.player)

    def send(self, seq, action, **extra):
        with self.player.lock:
            command = {"v": 1, "session": self.session, "seq": seq, "action": action}
            return self.ctrl.dispatch(self.player, command | extra)

    def test_scoped_transport_and_listener_isolation(self):
        for action in ("unlock", "claim", "tab", "export", "remove", "volume", "reset", "repeat", "close"):
            self.assertRaises(ValueError, self.send, 1, action)
        for extra in ({"session": "other"}, {"v": 2}, {"v": True}, {"ticket": self.token}, {"keys": []}):
            self.assertRaises(ValueError, self.send, 1, "pause", **extra)
        self.assertRaises(ValueError, self.send, True, "pause")
        self.assertRaises(ValueError, self.send, 2, "pause")
        state = self.send(1, "pause")
        self.assertEqual(state, {"v": 1, "seq": 1, "playing": False})
        self.assertRaises(ValueError, self.send, 1, "next")
        self.assertRaises(ValueError, self.send, 2, "seek", ms=999000)
        self.send(2, "seek", ms=250)
        self.assertEqual(self.player.sample, 11025)
        self.send(3, "next")
        self.assertEqual((self.player.index, self.player.sample), (1, 0))
        self.send(4, "previous")
        self.assertEqual((self.player.index, self.player.sample), (0, 11025))
        self.send(5, "select", index=1)
        self.assertEqual(self.player.index, 1)
        self.assertTrue(self.send(6, "play")["playing"])
        self.player.act(self.token, "close")
        fresh = self.player.install(issue(seconds=1).open(), "")
        self.assertNotEqual(fresh["ticket"], self.token)
        self.assertEqual(fresh["sample"], 0)
        self.assertFalse(self.player.positions)
        self.assertRaises(ValueError, self.send, 7, "status")
        self.assertFalse(self.ctrl.active())

    def test_monotonic_expiry_and_disconnect_leave_local_music_running(self):
        for seq in range(1, 120):
            self.now = seq*30
            self.assertTrue(self.send(seq, "status")["playing"])
        self.now = 3600
        self.assertRaises(ValueError, self.send, 120, "pause")
        self.assertTrue(self.player.pump())
        fresh = self.ctrl.approve(self.player)
        self.assertNotEqual(fresh, self.session)
        self.assertRaises(ValueError, self.send, 1, "pause")
        self.session = fresh
        self.now += 60
        self.assertRaises(ValueError, self.send, 1, "pause")
        self.assertTrue(self.player.pump())
        self.session = self.ctrl.approve(self.player)
        self.player.hold("microphone")
        self.player.release("microphone")
        self.assertRaises(ValueError, self.send, 1, "pause")
        self.assertTrue(self.player.pump())

    def test_boundaries_and_invalid_controller_clock(self):
        self.assertTrue(self.send(1, "previous")["playing"])
        self.assertEqual(self.player.index, 0)
        self.assertRaises(ValueError, self.send, 2, "select", index=2)
        self.now = -1
        self.assertRaises(ValueError, self.send, 2, "pause")
        self.assertTrue(self.player.pump())
        self.now = float("nan")
        self.assertRaises(ValueError, self.ctrl.approve, self.player)
        self.assertTrue(self.player.pump())

    def test_pause_then_output_change_requires_local_choice(self):
        self.send(1, "pause")
        self.route = "room"
        self.player.playing = True
        self.assertFalse(self.player.pump())
        self.assertEqual(self.player.reason, "output_uncertain")
        self.assertEqual([w[0] for w in self.writes], ["earpiece"])
        self.assertRaises(ValueError, self.send, 2, "seek", ms=0)
        self.player.act(self.token, "seek", 0)
        self.player.playing = True
        self.assertTrue(self.player.pump())
        self.assertEqual(self.writes[-1][0], "room")

    def test_default_output_change_during_open_never_starts_stream(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from app.services import device_audio
        from app.services.owned_music_r7 import Speaker
        backend = Mock()
        backend.query_devices.side_effect = [{"index": 12}, {"index": 13}]
        with patch.object(device_audio, "config", return_value=SimpleNamespace(output_device=None)), \
             patch.object(device_audio, "_sounddevice", return_value=backend):
            self.assertRaisesRegex(ValueError, "output_changed", Speaker, 44100, 2)
        self.assertEqual(backend.RawOutputStream.call_args.kwargs["device"], 12)
        backend.RawOutputStream.return_value.close.assert_called_once()
        backend.RawOutputStream.return_value.start.assert_not_called()

    def test_optional_declarations_and_unknown_dependencies(self):
        from app.services.owned_controls_r7 import negotiate
        peer = dict(v=1, format="VP3M 1.0", requires=["session-only"], unknown=True)
        negotiate(peer)
        for extra in (dict(v=2), dict(format="1"), dict(requires=["wallet"]), dict(requires=None)):
            self.assertRaises(ValueError, negotiate, peer | extra)

    def test_control_endpoint_has_no_owner_commands(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from starlette.requests import Request
        from types import SimpleNamespace
        from app import owned_music_api_r7 as api
        import json
        app = FastAPI()
        app.include_router(api.router)
        origin = f"http://127.0.0.1:{api.settings.port}"
        url = "/api/v1/control/owned-music-r7/transport"
        headers = {"Origin": origin, "X-VP3-Local": "owned-music-r7", "Content-Type": "application/json"}
        fake = SimpleNamespace(owner_session_matches=lambda s: s == "owner")
        command = dict(v=1, session=self.session, seq=1, action="pause")
        with patch.object(api, "player", self.player), patch.dict(sys.modules, {"app.security": fake}), \
             patch.object(Request, "client", SimpleNamespace(host="127.0.0.1")), \
             TestClient(app, base_url=origin, headers=headers) as c:
            self.assertEqual(c.post(url, json=command).status_code, 403)
            c.cookies.set("homeserver_owner", "owner")
            caps = c.post(url.removesuffix("/transport"), json={"action": "capabilities"}).json()
            self.assertEqual((caps["v"], caps["maxControlBytes"], caps["max_session_seconds"]), (1, 16384, 3600))
            self.assertFalse(caps["persistent_grant"] or caps["protected_key_store"] or caps["local_unlock"])
            self.assertNotIn("close", caps["actions"])
            self.assertEqual(c.post(url, json=command, headers={"Origin": "https://other.invalid"}).status_code, 403)
            for raw in (json.dumps(command | {"action": "close"}), json.dumps(command | {"keys": "never"}),
                        '{"v":1,'+json.dumps(command)[1:], json.dumps(command).ljust(16385)):
                self.assertEqual(c.post(url, content=raw).json(), {"error": "unavailable"})
            self.assertTrue(self.player.playing)
            result = c.post(url, content=json.dumps(command).ljust(16384))
            self.assertFalse(result.json()["playing"])
            self.assertEqual(c.post(url, json=command).status_code, 409)
            self.assertNotIn(self.token, result.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
