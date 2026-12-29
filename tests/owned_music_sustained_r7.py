"""Fifteen-minute .vp3 software clock, voice, workload and restore regression.

Only a disposable owner directory and locally encoded non-musical test markers
are used. A simulated sink measures packet delivery, never physical sound.
Run from the HomeServer checkout with python -B tests/owned_music_sustained_r7.py.
"""
import io
import json
import os
import sys
import tempfile
import threading
import time
import wave
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

def run(root, seconds):
    os.environ['HOMESERVER_DATA_DIR'] = str(root)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from owned_music_r7 import issue
    from private_recovery_r7 import Recovery, turn
    from app.services.owned_music_r7 import player
    from app.services import device_audio, workload_r7 as work
    import numpy as np
    clock = time.perf_counter
    late_times = []
    dispatch_times = []
    hold_times = []
    max_ahead = [0]
    trial = issue(48000, 2, True, 12)
    album = trial.open()
    ref = b''.join(album.pcm(0))
    reduced = (np.frombuffer(ref, dtype='<i2') // 5).astype('<i2').tobytes()
    assert ref != reduced and len(ref) > 2000000
    report = dict(deferred_media=0, deferred_restore=0, packets=0, bytes=0, expected_mismatches=0, holds=0, voice_blocks=0, loops=0, call_callbacks=0, blocked_old_tickets=0, late_over_100ms=0, peak_late_ms=0, writes=0, rebuilds=0, verified_attachments=0, polls=0, spare_bytes_peak=0, peak_control_latency_ms=0, background_decodes=0)
    errors = []
    stop = threading.Event()

    def message(state):
        item = dict(state=state, elapsed=round(clock() - start, 3), simulated_sink=True, thermal_sensor=None, CPU_s=round(time.process_time(), 3), **report)
        if state in ('passed', 'missed'):

            def summary(a):
                v = sorted(a)
                return {k: round(v[min(len(v) - 1, int(len(v) * p))], 3) for k, p in (('p50', 0.5), ('p95', 0.95), ('p99', 0.99), ('max', 1))}
            item.update(audio_late_ms=summary(late_times), control_ms=summary(dispatch_times), mic_hold_ms=summary(hold_times), max_buffer_frames=max_ahead[0])
        item.update(utc=time.time())
        print(json.dumps(item), flush=True)

    class TimedSink:
        """Check each frame at delivery. Limit catch-up to 50 ms after any long gap."""

        def __init__(self, rate, channels):
            assert (rate, channels) == (48000, 2)
            self.target = clock()

        def write(self, frame):
            pos = report['bytes'] % len(ref)
            want = (reduced if player.voices else ref)[pos:pos + len(frame)]
            if frame != want:
                report['expected_mismatches'] += 1
                raise AssertionError('signal differs')
            assert player.sample * 4 == pos and (not player.holds)
            if player.voices:
                report['voice_blocks'] += 1
            late = max(0, clock() - self.target)
            late_times.append(late * 1000)
            max_ahead[0] = max(max_ahead[0], len(player._ahead.frames))
            if late > 0.1:
                report['late_over_100ms'] += 1
                print(json.dumps(dict(event='late', arrival=clock(), delay=late, process_cpu=time.process_time(), packet=report['packets'], holds=report['holds'], rebuilds=report['rebuilds'])), file=sys.stderr, flush=True)
            report['peak_late_ms'] = max(report['peak_late_ms'], round(1000 * late, 2))
            self.target = max(clock() - 0.05, self.target) + len(frame) / 192000
            time.sleep(max(0, self.target - clock()))
            report['packets'] += 1
            report['bytes'] += len(frame)
            report['loops'] = report['bytes'] // len(ref)
            return False

        def close(self):
            pass

    class Mic:

        def __init__(self, callback, **kwargs):
            self.callback = callback

        def start(self):
            self.callback(bytes(4096), 2048, None, False)

        def stop(self):
            pass

        def abort(self):
            pass

        def close(self):
            pass

    class Voice:

        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

        def write(self, pcm):
            time.sleep(0.55)

        def stop(self):
            pass

        def abort(self):
            pass

        def close(self):
            pass

    def interrupted():
        """Verify holds and live voice attenuation using simulated local audio devices."""
        audio = device_audio.DeviceAudio()
        data = io.BytesIO()
        with wave.open(data, 'wb') as w:
            w.setparams((1, 2, 16000, 0, 'NONE', ''))
            w.writeframes(bytes(17600))

        def frame(pcm, overflow):
            assert not overflow and (not any(pcm))
            report['call_callbacks'] += 1
        with patch.object(device_audio, '_sounddevice', return_value=SimpleNamespace(RawInputStream=Mic, RawOutputStream=Voice)):
            for index in range(15):
                if stop.wait(max(0, start + 3 + index * 60 - clock())):
                    return
                tick = clock()
                audio.start_stream_capture(frame)
                hold_times.append(1000 * (clock() - tick))
                held = player.status()
                assert held['reason'] == 'microphone'
                time.sleep(0.6)
                assert player.status()['sample'] == held['sample']
                audio.stop_stream_capture()
                report['holds'] += 1
                audio.play_wav(data.getvalue())
                tick = clock()
                audio.start_capture()
                hold_times.append(1000 * (clock() - tick))
                sample = player.status()['sample']
                time.sleep(0.25)
                assert player.status()['sample'] == sample
                audio.cancel_capture()
                report['holds'] += 1
                try:
                    player.act('expired', 'close')
                except ValueError:
                    report['blocked_old_tickets'] += 1
                else:
                    raise AssertionError

    def check_deferred(kind, reason):
        """Check the real admission path without starting an installer or model."""
        try:
            with work.reserve(kind, memory=0, disk=0):
                raise AssertionError('unexpected admission')
        except work.Deferred as e:
            assert str(e) == reason, str(e)

    def load():
        """Withhold one member and rebuild the disposable store on a preapproved spare."""
        for i in range(15):
            if stop.wait(max(0, start + 2.4 + i * 60 - clock())):
                return
            with tempfile.TemporaryDirectory(dir=root) as tmp:
                for kind in ('install', 'fit', 'preview', 'worker'):
                    check_deferred(kind, 'music_active')
                    report['deferred_media'] += 1
                r = Recovery()
                r.root = Path(tmp)
                st, nodes, recovery = r.setup_store(r.root)
                assets = {}
                for j in range(12):
                    key = 'blob' + str(j)
                    payload = os.urandom(131072)
                    req = turn(operation=key, record=key, files={'attachment': payload})
                    assert st.save(**req)['revision'] == 1
                    assert st.save(**req)['revision'] == 1
                    report['writes'] += 1
                    assets[key] = sha256(payload).digest()
                nodes[1].rename(r.root / 'gone')
                with work.reserve('recovery', memory=0, disk=0) as check:
                    check_deferred('preview', 'recovery_active')
                    report['deferred_restore'] += 1
                    check()
                    assert recovery.step()['phase'] == 'degraded'
                for n in range(21):
                    row = recovery.step(limit=2)
                    if row['phase'] == 'verified':
                        break
                    time.sleep(0.065)
                assert row['phase'] == 'verified' and row['confirmed_losses'] == 0
                report['rebuilds'] += 1
                report['spare_bytes_peak'] = max(report['spare_bytes_peak'], sum((f.stat().st_size for f in (r.root / 'spare').iterdir() if f.is_file())))
                import base64
                for name, value in assets.items():
                    item, receipt = st.read(name, 'me', now=int(time.time()))
                    assert receipt['revision'] == 1 and sha256(base64.b64decode(item['files']['attachment'])).digest() == value
                    report['verified_attachments'] += 1
                for _ in range(3):
                    assert b''.join(trial.open().pcm(1)) == ref
                    report['background_decodes'] += 1

    def tab_load():
        from app.owned_music_api_r7 import _dispatch
        report['verified_tabs'] = 0
        while not stop.wait(0.19):
            index = report['verified_tabs'] % 2
            result = _dispatch(dict(ticket=ticket, action='tab', track=index, index=0, slide=0))
            if index == 0:
                assert result['cues'][0][2] == '<img src=x>'
            else:
                assert result['text'].startswith('Private test')
            report['verified_tabs'] += 1

    def perform(task):
        try:
            task()
        except Exception as exc:
            import traceback
            traceback.print_exc()
            errors.append(str(exc))
            stop.set()
    source_pcm = album.pcm
    report['stalls_injected'] = 0

    def delayed(track, position=0):
        """Delay the decoder beyond the previously observed 166 ms stall once per loop."""
        for index, packet in enumerate(source_pcm(track, position)):
            if index == 80:
                report['stalls_injected'] += 1
                time.sleep(0.18)
            yield packet
    album.pcm = delayed
    player.output = TimedSink
    ticket = player.install(album, '')['ticket']
    player.act(ticket, 'repeat', True)
    start = clock()
    player.act(ticket, 'play')
    workers = [threading.Thread(target=perform, args=(fn,), daemon=True) for fn in (interrupted, load, tab_load)]
    for t in workers:
        t.start()
    message('running')
    next_log = 6
    try:
        while clock() - start < seconds and (not stop.wait(0.24)):
            t = clock()
            view = player.status()
            dispatch_times.append(1000 * (clock() - t))
            assert view['requested'] and view['underruns'] == 0 and (view['ticket'] == ticket), view.get('reason')
            report['polls'] += 1
            report['peak_control_latency_ms'] = max(report['peak_control_latency_ms'], round((clock() - t) * 1000, 2))
            if t - start >= next_log:
                message('running')
                next_log = 60 if next_log == 6 else next_log + 60
    finally:
        stop.set()
        for t in workers:
            t.join(4)
        player.close()
    assert all((not t.is_alive() for t in workers))
    if errors:
        raise RuntimeError(errors)
    assert report['expected_mismatches'] == 0 and report['rebuilds'] >= 1 and (report['holds'] >= 2) and (report['voice_blocks'] > 0)
    if seconds == 900:
        assert report['rebuilds'] == 15 and report['holds'] == 30 and (report['call_callbacks'] == 15)
    assert report['verified_tabs'] >= min(1000, seconds * 2)
    assert 8 <= max_ahead[0] <= 12
    assert report['stalls_injected'] >= report['loops'] >= 1
    assert report['deferred_media'] == report['rebuilds'] * 4
    assert report['deferred_restore'] == report['rebuilds']
    assert report['verified_attachments'] == report['writes'] == 12 * report['rebuilds']
    assert report['call_callbacks'] == report['blocked_old_tickets'] == report['rebuilds']
    # The heavy lane becomes eligible again only after player.close().
    with work.reserve('preview', memory=0, disk=0) as check:
        check()
    good = max(late_times) <= 100 and max(hold_times) <= 150 and (max(dispatch_times) <= 150)
    message('passed' if good else 'missed')
    assert good, 'Late packet or excessive control latency'
if __name__ == '__main__':
    if not __debug__:
        raise RuntimeError('Assertions must be enabled')
    seconds = 900 if len(sys.argv) == 1 else int(sys.argv[1])
    if seconds not in (20, 900):
        raise ValueError('Choose 20 for smoke or 900 for full qualification')
    with tempfile.TemporaryDirectory() as workspace:
        run(Path(workspace).resolve(), seconds)
