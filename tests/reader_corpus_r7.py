"""Format 1.0 synthetic publisher corpus. Never accepts a real file or trust root.

The reference here demuxes known plaintext markers, independently of Album's
packet parser and seek index. Both paths use libavcodec. This is neither a
second product reader nor an independent release approval.
"""
from dataclasses import replace
from hashlib import sha256
import io
import json
import unittest

import av
import numpy as np
from owned_music_r7 import issue, markers, new_id


def reference(rate, channels, vbr, seconds):
    encoded, meta = markers(rate, channels, vbr, seconds)
    with av.open(io.BytesIO(encoded), format="mp3") as source:
        frames = [f.to_ndarray() for f in source.decode(audio=0)]
    signal = np.concatenate(frames, axis=1).T
    assert signal.shape == (meta[2]*1152, channels)
    return np.clip(np.rint(signal[933:-712]*32768), -32768, 32767).astype("<i2").tobytes()


def edition(brand, count, rate=44100, channels=2, variable=False, seconds=1):
    expected = {}
    def edit(manifest, children, storage):
        manifest[5][0] = brand + " test edition"
        rows = manifest[6]
        template, child = rows[0], children[0]
        del rows[count:]
        del children[count:]
        for idx in range(2, count):
            row = list(template)
            row[0], row[4], row[8] = new_id(), idx+1, []
            rows.append(row)
            children.append([1, new_id(), *child[2:4], row[0], 3])
        if count == 1:
            # Retain the second tab and its asset even on the single.
            rows[0][8].append(["notes","Notes",None,manifest[8][1][0]])
            manifest[4] = "single"
            children.clear()
        expected["order"] = [v[0] for v in rows]
        manifest[9][0][5] = expected["order"]
        expected["unit"] = child[3]
    fixture = issue(rate, channels, variable, seconds, states=("corrected",), edit=edit)
    return fixture, expected


class ReaderCorpus(unittest.TestCase):
    def test_publisher_variants(self):
        for brand in ("vp3", "stoneward"):
            for count in (0, 1, 2, 40, 41):
                with self.subTest(brand=brand, count=count):
                    sample, expected = edition(brand, count)
                    if count in (0, 41):
                        self.assertRaises(ValueError, sample.open)
                    else:
                        album = sample.open()
                        self.assertEqual(album.release[0], brand+" test edition")
                        self.assertEqual(album.unit, expected["unit"])
                        self.assertEqual([t[0] for t in album.tracks], expected["order"])
                        self.assertEqual(len(set(expected["order"])), count)
                        self.assertFalse(album.evidence_gap or album.damaged)
                        for row in album.tracks:
                            self.assertEqual(album.evidence[row[0]][0]["credit"], "Correction")
                    self.record(brand, count, sample, "accept" if 1 <= count <= 40 else "reject")

    def test_cross_block_reference(self):
        for brand in ("vp3","stoneward"):
            for rate, channels, vbr in ((44100,1,False), (48000,2,True)):
                with self.subTest(brand=brand, rate=rate):
                    sample, expected = edition(brand, 2, rate, channels, vbr, seconds=16)
                    album = sample.open()
                    want = reference(rate, channels, vbr, 16)
                    stride = 2*channels
                    length = len(want)//stride
                    self.assertGreater(len(sample.media), 256*1024)
                    self.assertEqual(album.audio(0).samples, length)
                    self.assertEqual(b"".join(album.pcm(0)), want)
                    seek = [0, 1, 200*1152-934, 200*1152-933, 200*1152-932, length-1]
                    for pos in seek:
                        self.assertEqual(b"".join(album.pcm(1, pos)), want[pos*stride:])
                    self.assertRaises(ValueError, next, album.pcm(0, length))
                    self.assertEqual(sample.open().listener, album.listener)
                    self.record(brand, 2, sample, "decode", rate=rate, variable=vbr, samples=length,
                                pcm=sha256(want).hexdigest(), seeks=seek)

    def test_invalid_variants(self):
        for brand in ("vp3", "stoneward"):
            sample, _ = edition(brand, 2)
            with self.assertRaisesRegex(ValueError, "claim_needed"):
                replace(sample, media=sample.media[:-65536]).open()
            other, _ = edition(brand, 2)
            with self.assertRaisesRegex(ValueError, "locked"):
                replace(sample, backup=other.backup, password=other.password).open()
            with self.assertRaises(ValueError):
                replace(sample, media=sample.media[:-1]).open()
            broken = replace(sample, corrections=sample.corrections[:-1]).open()
            self.assertTrue(broken.evidence_gap)
            self.assertEqual(next(broken.pcm(0)), next(sample.open().pcm(0)))
            self.record(brand, 2, sample, "factory, recipient, truncation and correction controls")

    def record(self, brand, count, sample, result, **extra):
        print(json.dumps(dict(corpus=1, synthetic=True, brand=brand, occurrences=count,
                              sha256=sha256(sample.media).hexdigest(), outcome=result, **extra)),
              flush=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
