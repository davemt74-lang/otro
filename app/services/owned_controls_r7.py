"""Volatile transport authority. Call only from an authenticated owner bridge.

This is a separate application channel. Device pairing, owner keys, the
browser cookie and the player's local ticket never travel over its wire.
"""
from __future__ import annotations

from math import isfinite
from secrets import token_hex
import time

from .vp3_reader_r7 import integer, require

MAX_CONTROL = 16 * 1024
MAX_SESSION_SECONDS = 3600
IDLE_SECONDS = 60
ACTIONS = ("status", "play", "pause", "next", "previous", "seek", "select")
FORMATS = ("VP3M 1.0", "VP3M 1.1")
FEATURES = ("occurrence", "bounded-seek", "session-only")


def negotiate(peer):
    # Ignore optional declarations. Reject unknown dependencies before
    # allocating a session or accepting a single controller command.
    require(type(peer) is dict and integer(peer.get("v")) == 1, "unsupported")
    needs = peer.get("requires")
    require(peer.get("format") in FORMATS and type(needs) is list and
            len(needs) <= len(FEATURES) and all(item in FEATURES for item in needs), "unsupported")


class Controls:
    """One selected PC output, one unlocked source, one temporary controller.

    All methods run on the player's frame lock. Revoking the channel never
    changes the local playhead, ticket, access rights or owner playback.
    """
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.revoke()

    def revoke(self):
        self.session = None
        self.expires = self.idle = self.previous = 0
        self.sequence = 0

    def active(self):
        if self.session:
            now = self.clock()
            if not self.previous <= now < min(self.expires, self.idle):
                self.revoke()
            else:
                self.previous = now
        return self.session

    def approve(self, player):
        require(not self.active(), "controls_active")
        # A controller must never be the first process to open a speaker.
        require(player.album and player.playing and player.sink and not player.holds
                and not player.reason, "start_locally")
        now = self.clock()
        require(isfinite(now), "stale")
        self.previous = now
        self.session = token_hex(16)
        self.sequence = 0
        self.expires = now + MAX_SESSION_SECONDS
        self.idle = now + IDLE_SECONDS
        return self.session

    def dispatch(self, player, data):
        require(type(data) is dict and self.active() and data.get("session") == self.session, "stale")
        require(integer(data.get("v")) == 1 and integer(data.get("seq")) == self.sequence+1, "stale")
        action = data.get("action")
        require(action in ACTIONS, "unsupported")
        extra = {"seek": {"ms"}, "select": {"index"}}.get(action, set())
        require(set(data) == {"v", "session", "seq", "action"} | extra)
        require(player.album and not player.holds and not player.reason, "stale")
        value = None
        if action == "seek":
            audio = player.album.audio(player.index)
            end = audio.samples*1000//audio.detail[0]
            value = integer(data["ms"], 0, end-1)*audio.detail[0]//1000
            require(value < audio.samples)
        elif action in ("previous", "next", "select"):
            value = integer(data["index"]) if action == "select" else player.index + (1 if action == "next" else -1)
            if action != "select" and not 0 <= value < len(player.album.tracks):
                action = "status"
            else:
                integer(value, 0, len(player.album.tracks)-1)
                action = "select"
        self.sequence += 1
        self.idle = self.previous+IDLE_SECONDS
        try:
            if action != "status":
                player.act(player.ticket, action, value)
            state = player.status()
        except Exception:
            # Never allow retries against a partially applied command.
            self.revoke()
            raise
        return {"v": 1, "seq": self.sequence, "playing": state["state"] == "playing"}
