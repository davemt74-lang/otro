"""A single private PC output. No dependency on catalog, Chat or control leases."""
from __future__ import annotations

from collections import deque
from secrets import token_urlsafe
import threading
import time

from .vp3_reader_r7 import Album, integer, require
from .owned_controls_r7 import Controls


class Speaker:
    """Blocking PortAudio writes. Only a completed write advances the playhead."""
    @staticmethod
    def selected_route(backend=None):
        from .device_audio import _sounddevice, config
        if backend is None:
            backend = _sounddevice()
        item = backend.query_devices(config().output_device, kind="output")
        index = item.get("index")
        # An unresolved default or negative selector could follow a different
        # device between discovery and the first write. Never open a fallback.
        require(type(index) is int and index >= 0, "output_changed")
        return index, item.get("name"), item.get("hostapi")

    def __init__(self, rate, channels, *, expected_route=None):
        from .device_audio import _sounddevice
        self.backend = _sounddevice()
        self.route = self.selected_route(self.backend)
        require(expected_route is None or self.route == expected_route, "output_changed")
        self.stream = self.backend.RawOutputStream(samplerate=rate, channels=channels,
                                                    dtype="int16", device=self.route[0], blocksize=0)
        try:
            self._check_route()
            self.stream.start()
        except Exception:
            self.stream.close()
            raise

    def _check_route(self):
        require(self.selected_route(self.backend) == self.route
                and self.stream.device == self.route[0], "output_changed")

    def write(self, pcm):
        # Recheck each authenticated frame, including the first after start.
        self._check_route()
        return self.stream.write(pcm)

    def abort(self):
        try:
            self.stream.abort()  # Discard queued audio on loss of the selected route.
        finally:
            self.stream.close()

    def close(self):
        try:
            self.stream.stop()  # Drain queued samples before a microphone opens.
        finally:
            self.stream.close()


class _FrameLock:
    """Reentrant FIFO access to the player at audio-frame boundaries.

    A blocking output write owns its frame until it completes. A waiting
    selection, pause or microphone hold must run before the playback thread
    can take the next frame, even when the scheduler ignores sleep(0).
    """

    def __init__(self):
        self._gate = threading.Condition()
        self._owner = None
        self._depth = 0
        self._queue = deque()

    def __enter__(self):
        thread = threading.get_ident()
        with self._gate:
            if self._owner != thread:
                ticket = object()
                self._queue.append(ticket)
                try:
                    self._gate.wait_for(lambda: self._owner is None and self._queue[0] is ticket)
                except BaseException:
                    self._queue.remove(ticket)
                    self._gate.notify_all()
                    raise
                self._queue.popleft()
                self._owner = thread
            self._depth += 1
        return self

    def __exit__(self, *_):
        with self._gate:
            self._depth -= 1
            if not self._depth:
                self._owner = None
                self._gate.notify_all()


class _Ahead:
    """One bounded producer per player. It never owns the speaker or playhead.

    Twelve MPEG frames cover 288 ms at 48 kHz and use at most 54 KiB of
    stereo PCM. Every queued frame passed the authenticated reader. A seek
    replaces the iterator, so even a pending disk read cannot replay old PCM.
    """
    limit = 12
    # A decoder blocked in a driver cannot be safely killed. Bound the
    # consumer wait and reuse the same producer even after a manual retry.
    wait_seconds = 3.0

    def __init__(self):
        self.changed = threading.Condition()
        self.frames = deque()
        self.cursor = self.worker = None
        self.failed = False

    def reset(self, cursor=None):
        with self.changed:
            self.frames.clear()
            self.failed = False
            self.cursor = cursor
            if cursor is not None and self.worker is None:
                worker = threading.Thread(target=self._fill, name="owned-decode", daemon=True)
                worker.start()
                self.worker = worker
            self.changed.notify_all()

    def _fill(self):
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.cursor is None or self.failed or len(self.frames) < self.limit)
                cursor = self.cursor
                if cursor is None or self.failed:
                    self.worker = None
                    return
            # Disk reads, authenticated blocks, seek preroll and decoder work
            # must not delay a pause, listener lock or microphone takeover.
            try:
                block = next(cursor)
            except Exception:
                # End of stream is legal only after the last signed sample.
                block = None
            with self.changed:
                if self.cursor is cursor:
                    if not block:
                        self.failed = True
                    else:
                        self.frames.append(block)
                    self.changed.notify_all()

    def wait(self, cursor):
        with self.changed:
            return self.changed.wait_for(
                lambda: cursor is not self.cursor or bool(self.frames) or self.failed,
                timeout=self.wait_seconds)

    def take(self, cursor):
        with self.changed:
            require(self.cursor is cursor and self.frames, "decode_failed")
            block = self.frames.popleft()
            self.changed.notify_all()
            return block


class Player:
    """Use-once session. This process owns progress, including during a page refresh."""
    def __init__(self, output=Speaker):
        self.output = output
        self.controls = Controls()
        self.output_route = None
        self.lock = _FrameLock()
        self._ahead = _Ahead()
        self._consumer = threading.Lock()
        self.album = self.sink = self.decoder = self.thread = None
        self.ticket = ""
        self.holds = set()
        self.voices = 0
        self.playing = self.repeat = False
        self.reason = None
        self.positions = {}
        self.epoch = 0
        self.index = 0
        self.underruns = 0

    def install(self, album: Album, expected):
        with self.lock:
            require(expected == self.ticket and not self.album, "close_first")
            self.controls.revoke()
            self.output_route = None
            self.epoch += 1
            self.album = album
            self.index = self.underruns = 0
            self.reason = None
            self.ticket = token_urlsafe(24)
            return self.status()

    def _key(self):
        return self.album.listener, self.album.unit, self.album.tracks[self.index][0]

    @property
    def sample(self):
        return self.positions.get(self._key(), 0)

    def _discard(self):
        self.decoder = None
        self._ahead.reset()

    def _drain(self):
        sink, self.sink = self.sink, None
        if sink:
            try:
                if self.reason == "output_uncertain" and hasattr(sink, "abort"):
                    sink.abort()
                else:
                    sink.close()
            except Exception:
                self.playing = False
                self.reason = "output_uncertain"
                self.controls.revoke()
                raise

    def close(self):
        with self.lock:
            self.controls.revoke()
            self.output_route = None
            self.playing = self.repeat = False
            try:
                self._drain()
            finally:
                self._discard()
                album, self.album = self.album, None
                self.positions.clear()
                self.ticket = ""
                self.index = self.underruns = 0
                self.reason = None
                # A failing temporary-file close must never leave a usable
                # listener ticket, active album or previous playhead behind.
                if album:
                    album.stream.close()

    def shutdown(self):
        try:
            self.close()
        except Exception:
            # An unavailable output must not prevent the remaining shutdown
            # sequence, including the private-store and backup workers.
            pass

    def hold(self, source):
        with self.lock:
            self.controls.revoke()
            self.holds.add(source)
            self._drain()

    def release(self, source):
        with self.lock:
            self.holds.discard(source)

    def voice(self, active):
        with self.lock:
            self.voices = max(0, self.voices+(1 if active else -1))

    def status(self):
        with self.lock:
            if not self.album:
                return {"state": "empty", "ticket": ""}
            a = self.album.audio(self.index)
            return dict(state="paused" if self.holds or not self.playing else "playing",
                        reason=self.reason or ("microphone" if self.holds else None),
                        track=self.index, sample=self.sample, rate=a.detail[0], length=a.samples, requested=self.playing,
                        ticket=self.ticket, epoch=self.epoch, repeat=self.repeat, underruns=self.underruns,
                        incomplete=bool(self.album.damaged), use_once=True,
                        controller=self.controls.active(),
                        can_allow=bool(self.playing and self.sink and not self.reason and not self.holds))

    def act(self, token, action, value=None, *, epoch=None):
        with self.lock:
            require(token and token == self.ticket and self.album, "stale")
            if epoch is not None and action not in ("close", "pause"):
                require(integer(epoch) == self.epoch, "view_changed")
            if action == "close":
                self.close()
            elif action == "pause":
                self.playing = False
                self._drain()
            elif action == "repeat":
                require(type(value) is bool)
                self.repeat = value
            elif action in ("seek", "select"):
                target = self.index if action == "seek" else integer(value, 0, len(self.album.tracks)-1)
                a = self.album.audio(target)
                require(a.name not in self.album.damaged, "damaged_track")
                if action == "seek":
                    integer(value, 0, a.samples-1)
                self._drain()
                if self.reason == "output_uncertain":
                    # The controller was withdrawn on loss of output. Only
                    # a fresh local position choice may accept a new route.
                    self.output_route = None
                self.index = target
                if action == "seek":
                    self.positions[self._key()] = value
                elif self.sample == a.samples:
                    self.positions[self._key()] = 0
                self._discard()
                self.reason = None
            elif action == "play":
                a = self.album.audio(self.index)
                require(a.name not in self.album.damaged, "damaged_track")
                require(self.sample < a.samples and self.reason != "output_uncertain", "choose_position")
                # Capture the owner's output choice before asynchronous decoding.
                # A paused or remotely resumed session must keep its old route.
                if self.output is Speaker:
                    try:
                        selected = Speaker.selected_route()
                        require(self.output_route is None or selected == self.output_route, "output_changed")
                        self.output_route = selected
                    except Exception:
                        self._stop_uncertain()
                        return self.status()
                self.playing, self.reason = True, None
                if not self.thread or not self.thread.is_alive():
                    self.thread = threading.Thread(target=self._run, name="owned-music", daemon=True)
                    self.thread.start()
            else:
                raise ValueError("unsupported")
            self.epoch += 1
            return self.status()

    def pump(self):
        """Wait outside the control lock. Commit one frame after rechecking intent."""
        with self._consumer:
            with self.lock:
                if not self.playing or self.holds:
                    return False
                if self.decoder is None:
                    try:
                        self.decoder = self.album.pcm(self.index, self.sample)
                        self._ahead.reset(self.decoder)
                    except Exception:
                        return self._stop_uncertain()
                cursor = self.decoder
            ready = self._ahead.wait(cursor)
            with self.lock:
                if self.decoder is not cursor or not self.playing or self.holds:
                    return False
                if not ready:
                    return self._stop_uncertain()
                try:
                    return self._commit(self._ahead.take(cursor))
                except Exception:
                    return self._stop_uncertain()

    def _stop_uncertain(self):
        # Never replay an uncertain write. Mark the fault before releasing
        # the frame lock to another listener or selection.
        self.playing = False
        self.controls.revoke()
        self._discard()
        self.reason = "output_uncertain"
        self.epoch += 1
        try:
            self._drain()
        except Exception:
            pass
        return False

    def _commit(self, data):
        a = self.album.audio(self.index)
        stride = a.detail[1]*2
        require(len(data) % stride == 0 and self.sample+len(data)//stride <= a.samples)
        if self.voices:
            import numpy as np
            data = (np.frombuffer(data, dtype="<i2")//5).astype("<i2").tobytes()
        if not self.sink:
            options = {"expected_route": self.output_route} if self.output is Speaker else {}
            self.sink = self.output(*a.detail[:2], **options)
            route = getattr(self.sink, "route", None)
            if self.output_route is not None:
                require(route == self.output_route, "output_changed")
            self.output_route = route
        if self.sink.write(data):
            self.underruns += 1
        self.positions[self._key()] = self.sample+len(data)//(a.detail[1]*2)
        if self.sample == a.samples:
            self.epoch += 1
            self._discard()
            if not self.repeat and self.index+1 == len(self.album.tracks):
                self.playing = False
                self._drain()
            else:
                nxt = self.index if self.repeat else self.index+1
                b = self.album.audio(nxt)
                if b.name in self.album.damaged:
                    self.controls.revoke()
                    self.playing = False
                    self.reason = "damaged_track"
                    self._drain()
                else:
                    if a.detail[:2] != b.detail[:2]:
                        self._drain()
                    self.index = nxt
                    self.positions[self._key()] = 0
        return True

    def _run(self):
        while True:
            with self.lock:
                if not self.playing:
                    self.thread = None
                    return
            # Blocking output already paces every frame. The FIFO lock
            # grants a waiting control the next turn without a second
            # scheduler yield after each successful write.
            if not self.pump():
                time.sleep(0.02)


player = Player()
