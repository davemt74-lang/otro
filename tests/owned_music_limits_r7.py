"""Disposable signed VP3M media at the exact 64 / 256 MiB staging boundaries.

Generated digital silence only. Run separately with at least 600 MiB temp
space. Never takes a path to customer data or a user-supplied signing key.
"""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from owned_music_r7 import BLOCK, canonical, code, digest, issue

MIB = 1 << 20


def boundary(target):
    """Create a real, bounded MP3 plus a short opaque optional extension."""
    def prepare(body, children, storage, chunks, extensions):
        # MPEG-1 Layer III stereo, 320 kb/s at 48 kHz. Empty side information,
        # no reservoir and zero spectral data are silence. 960 bytes per frame.
        frame = b"\xff\xfb\xe4\0"+bytes(956)
        audio = body[8][0]
        source = frame*((BLOCK//len(frame))+2)
        chunks.pop(0)
        tails = sum(len(v)+16 for v in chunks)
        # Only a few distinct rotations of this silent frame are needed.
        cached = {}
        count = (target-65536-2048)//960
        while True:
            length = count*960
            blocks = []
            hashes = []
            for pos in range(0, length, BLOCK):
                key = (pos % 960, min(BLOCK, length-pos))
                if key not in cached:
                    data = source[key[0]:key[0]+key[1]]
                    cached[key] = (data, digest(data))
                part, fingerprint = cached[key]
                blocks.append(part)
                hashes.append(fingerprint)
            audio[2:] = [length, bytes(32), [48000, 2, count, 0, 0,
                          [[i, i*960] for i in range(0, count, 400)]]]
            storage[0][2:] = [length, hashes]
            dummy = ["edition", bytes(16), body, bytes(64)]
            extensions[:] = [["qa", bytes(256)]]
            index = canonical([1, bytes(16), bytes(16), children, dummy, storage, extensions])
            total = 65536+128+len(index)+tails+length+len(blocks)*16
            pad = 256+target-total
            if 256 <= pad <= 4096:
                break
            count += (pad-1200)//960
        hasher = hashlib.sha256()
        for part in blocks:
            hasher.update(part)
        audio[3] = hasher.digest()
        chunks[:0] = blocks
        extensions[0][1] = bytes(pad)
    sample = issue(seconds=1, prepare=prepare)
    if len(sample.media) != target:
        raise AssertionError("incorrect fixture length")
    return sample


class Upload:
    def __init__(self, sample, port, limit, extra=0):
        self.sample, self.limit, self.sent = sample, limit, 0
        self.client = SimpleNamespace(host="127.0.0.1")
        self.cookies = {"homeserver_owner": "test"}
        host = f"127.0.0.1:{port}"
        self.headers = {"host": host, "origin": "http://"+host, "x-vp3-local": "owned-music-r7",
                        "content-type": "application/octet-stream",
                        "content-length": str(45+len(sample.backup)+len(sample.media)+extra)}

    async def stream(self):
        prefix = code(len(self.sample.backup), 2)+self.sample.password+self.sample.backup
        for b in prefix:
            yield bytes([b])
        while self.sent < self.limit:
            first = self.sent
            self.sent = min(self.sent+MIB, self.limit)
            yield self.sample.media[first:self.sent]
        if self.limit < len(self.sample.media):
            raise ConnectionAbortedError("test-only interruption")


class Boundaries(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, size):
        from app import owned_music_api_r7 as api
        sample = boundary(size)
        player = api.player
        self.addCleanup(player.close)
        original = digest(sample.media)
        owner = SimpleNamespace(owner_session_matches=lambda val: val == "test")
        with patch.dict(sys.modules, {"app.security": owner}), patch.object(api, "PINNED_ROOT", sample.root), \
                patch.object(api, "TRUST_SNAPSHOT", sample.snapshot):
            request = Upload(sample, api.settings.port, size-1)
            self.assertEqual((await api.open_copy(request)).status_code, 409)
            self.assertEqual(request.sent, size-1)
            self.assertEqual(player.status()["state"], "empty")
            self.assertFalse(api._loading.locked())
            if size == 256*MIB:
                oversized = Upload(sample, api.settings.port, size, extra=1)
                self.assertEqual((await api.open_copy(oversized)).status_code, 409)
                self.assertEqual(oversized.sent, 0)
            request = Upload(sample, api.settings.port, size)
            response = await api.open_copy(request)
            self.assertEqual(response.status_code, 200, response.body)
            self.assertEqual(request.sent, size)
            album = player.album
            self.assertFalse(album.damaged)
            for sample_at in (0, 400*1152+4, album.audio(0).samples-1):
                pcm = next(album.pcm(1, sample_at))
                self.assertTrue(pcm and not any(pcm))
            self.assertEqual(len(pcm), 4)
            retry = Upload(sample, api.settings.port, size)
            self.assertEqual((await api.open_copy(retry)).status_code, 409)
            self.assertEqual(retry.sent, 0)
            self.assertIs(player.album, album)
            self.assertEqual(digest(sample.media), original)
            player.close()
            self.assertTrue(album.stream.closed)

    async def test_64_mib(self):
        await self.exercise(64*MIB)

    async def test_256_mib(self):
        await self.exercise(256*MIB)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as workspace, patch.dict(os.environ, {"HOMESERVER_DATA_DIR": workspace}):
        unittest.main(verbosity=2)
