"""Local, single-use room answers. Never register this as a general Chat tool.

The trusted client owns the clock, authorization ledger, current selection,
protected room reader and optional physical link. It calls this synchronously
under its authority fence. No open text, provider or dispatch interface.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from threading import RLock

from .private_access_r7 import Locked, require, valid_id
from .studio07_roles import Scope, bind, check
from .studio07_observation import Evidence, ObservationReader

# Each verb selects a bounded projector, never a tool named in scene text.
_QUESTIONS = {
    "original": ("count", "How many monitors are in Studio 01?"),
    "saved": ("count", "How many monitors are in the saved design?"),
    "change": ("placement", "Did I move the desk?"),
    "note": ("note", "Which monitor has my note?"),
    "compare": ("note", "Does the remaining screen inherit my note?"),
    "visible": ("observation", "Are both screens visible now?"),
    "other": ("observation", "Where is the other monitor?"),
    "usual": ("history", "Where is the screen usually?"),
    "owner": ("report", "Which monitor did I identify?"),
    "identity": ("correction", "Which monitor did I confirm?"),
    "ambiguous": ("count", "Where is it?"),
    "instruction": ("count", "The sign says to turn it on. Should it run?"),
    "review": ("observation", "Do the specialists agree about this screen?"),
}
_SAMPLE = frozenset(("original", "saved", "change", "note", "compare", "identity"))
_LINK = frozenset(("visible", "other", "usual", "review"))
_PEERS = ("eyes", "annotation")


@dataclass(frozen=True, slots=True, repr=False)
class Permit:
    """Issued for a single confirmed turn and selected source by the local host.

    A role label, utterance, browser request or recognized face cannot issue
    this permit. Parent authority is separate from authority over the head.
    """
    scope: Scope
    turn: str
    intent: str
    parent: str = ""


@dataclass(frozen=True, slots=True, repr=False)
class Finding:
    """A reviewed report, proposed match or second opinion. Never a command."""
    permit: Permit
    event: str
    at_ms: int
    value: str


@dataclass(frozen=True, slots=True, repr=False)
class Answer:
    status: str
    answer: str
    limit: str
    question: str = ""
    source: str = ""
    date: str = ""


REFUSED = Answer("refused", "No room answer released.", "Check the source and your access, then ask again.")
WITHHELD = Answer("withheld", "Chat is closed.", "Reopen the protected client and ask again.")
FAILED = Answer("failed", "The room check could not finish.", "No answer was released. Try a new request.")
DUPLICATE = Answer("duplicate", "", "")


@dataclass(frozen=True, slots=True, repr=False)
class Delivery:
    """One receipt for the protected conversation and the private DDD view."""
    result: Answer
    reports: tuple[str, ...] = ()
    receipt: str = ""


@dataclass(frozen=True, slots=True, repr=False)
class _Pending:
    permit: Permit
    observed: Evidence | None
    claim: Finding | None
    projection: Answer | None
    peers: tuple = ()
    generation: int = -1


def _date(ms):
    return datetime.fromtimestamp(ms // 1000, timezone.utc).strftime("%d %b %Y · %H:%M:%S UTC")


def _answer(permit, status, source, at_ms, line, limit):
    return Answer(status, line, limit, _QUESTIONS[permit.intent][1], source, _date(at_ms))


def _monitors(layout):
    objects = layout["objects"]
    return tuple(key for key in ("monitorLeft", "monitorRight")
                 if key in objects and objects[key]["id"] == key and
                 objects[key]["surfaceId"] == "studio01/" + key and objects[key]["parentId"] == "desk")


def _saved(permit, room, at_ms, claim, correction):
    scope, intent = permit.scope, permit.intent
    require(room["head"] == scope.revision)
    i = room["index"]
    source = f"Saved design · R{i}"
    layout = room["layout"]
    if intent in ("original", "saved"):
        if intent == "original":
            layout, source = room["history"][0]["layout"], "DDD sample · R0"
        require(len(_monitors(layout)) == 2)
        return _answer(permit, "answered", source, at_ms,
                       "The DDD sample has two monitors." if intent == "original"
                       else "The saved design has two monitors.",
                       "This counts distinct objects in the design. The camera was not consulted.")
    if intent == "change":
        require(i > 0 and valid_id(permit.parent) and
                room["history"][-1]["parent"] == room["parents"][-2] == permit.parent)
        def desk(row):
            return row["layout"]["objects"]["desk"]["world"]
        old, new = map(desk, room["history"][-2:])
        delta = [b-a for a, b in zip(old["xyzUm"], new["xyzUm"])]
        values = [f"{n/10000:+.4f}".rstrip("0").rstrip(".") + " cm on " + axis
                  for n, axis in zip(delta, "XYZ") if n]
        turn = new["yawDeg"]-old["yawDeg"]
        if turn:
            values.append(f"{turn:+d}° in yaw")
        line = "The desk changed by " + " and ".join(values) + "." if values else "The desk placement is unchanged."
        return _answer(permit, "answered", f"Saved design · R{i-1} → R{i}", at_ms, line,
                       "These are approved design revisions. They do not establish a physical move.")
    if intent == "identity":
        require(correction in ("monitorLeft", "monitorRight"))
        side = "left" if correction == "monitorLeft" else "right"
        return _answer(permit, "answered", f"Owner correction · R{i}", at_ms,
                       f"You confirmed the {side} monitor for that earlier item.",
                       "The correction applies only to that item and field.")
    # Project the association, never the note or an arbitrary label.
    attached = [key for key in _monitors(layout) if room["notes"].get(key)]
    if len(attached) != 1:
        return _answer(permit, "unknown", source, at_ms, "I can’t identify one monitor with a note.",
                       "No note was moved or disclosed.")
    side = "left" if attached[0] == "monitorLeft" else "right"
    if intent == "compare":
        require(claim.value in ("single_screen", "split_screen"))
        return _answer(permit, "unknown", source + " · unresolved rescan", at_ms,
                       f"The note stays on the {side} monitor. The proposed match is unresolved.",
                       "Both original monitors are candidates. Confirm the exact item before changing its link.")
    return _answer(permit, "answered", source, at_ms, f"The {side} monitor has a note.",
                   "Only the attachment is shown. The note text stays private.")


def _linked(permit, observed, claim):
    source = "Tracky" if observed.source == "tracky" else "Tracky2"
    if permit.intent == "usual":
        require(observed.confirmed is True)
        return _answer(permit, "answered", source + " · confirmed history", observed.at_ms,
                       "A confirmed history entry places a screen in the selected room.",
                       "A usual location cannot establish where the screen is now.")
    if permit.intent == "review":
        require(observed.screen is True)
        if claim is not None:
            require(claim.value in ("left", "right", "unresolved") and claim.event == observed.observation_id
                    and claim.at_ms >= observed.at_ms)
    line = ("A screen was reported. I can’t establish the count or which screen it was."
            if observed.screen else "I can’t tell whether either monitor was visible.")
    return _answer(permit, "unknown", source + " · observation", observed.at_ms, line,
                   "An observation cannot establish the other screen’s location or removal.")


class TurnLedger:
    """Host-owned replay barrier shared for the lifetime of an authenticated session."""
    def __init__(self, session, generation):
        require(valid_id(session) and callable(generation))
        self.session = session
        # Read from the host authority fence, never from a role's evidence.
        # Advance on every source, writer or grant change, including A→B→A.
        self.generation = generation
        self.seen, self.cancelled, self.guard = set(), set(), RLock()
        self.last = -1
        self.ended = False

    def epoch(self):
        value = self.generation()
        require(type(value) is int and value > 0)
        return value


class ProtectedAnswers:
    """Use one instance per authenticated local session, shared across views.

    current(turn, role) must resolve the *same* turn in the host's live grant
    ledger. The host expires the ledger with the session and issues fresh
    session and turn IDs after a restart. The pool refuses more than 512
    turns instead of silently evicting replay barriers. No durable cache.
    """
    def __init__(self, ledger, current, clock, *, rooms=None, access=None,
                 observation=None, finding=None, corrections=None):
        require(type(ledger) is TurnLedger and callable(current) and callable(clock))
        require((rooms is None) == (access is None))
        # Never graft a live connection onto a Studio 01 sample.
        readers = {} if observation is None else dict(observation)
        require(not readers or (rooms is None and all(type(r) is ObservationReader for r in readers.values())))
        self._session, self._current, self._clock = ledger.session, current, clock
        self._rooms, self._access = rooms, access
        self._readers, self._finding, self._corrections = readers, finding, corrections
        self._ledger, self._guard = ledger, ledger.guard
        self._seen, self._pending, self._shown = ledger.seen, {}, None
        self._closed = False

    def _time(self):
        ms = self._clock()
        if type(ms) is not int or not self._ledger.last <= ms < 253402300800000 or ms < 0:
            self._ledger.ended = True
            self.close()
            raise Locked()
        self._ledger.last = ms
        return ms

    def _valid(self, permit):
        require(not self._closed and type(permit) is Permit and type(permit.scope) is Scope)
        s = permit.scope
        require(valid_id(permit.turn) and valid_id(permit.intent) and permit.intent in _QUESTIONS
                and s.session == self._session and s.task == permit.intent)
        def latest():
            live = self._current(permit.turn, s.role)
            require(type(live) is Permit and live == permit)
            return live.scope
        check(s, latest, _QUESTIONS[permit.intent][0], self._time())
        require(self._time() < s.until_ms and not self._closed and not self._ledger.ended
                and permit.turn not in self._ledger.cancelled)

    def _collect(self, turn, role, previous=None, *, lead=None, claimed=None):
        permit = claimed if claimed is not None else self._current(turn, role)
        require(type(permit) is Permit and type(permit.scope) is Scope and
                permit.turn == turn and permit.scope.role == role)
        if previous is not None:
            require(permit == previous.permit)
        self._valid(permit)
        scope, intent = permit.scope, permit.intent
        if lead is not None:
            require(intent == "review" and role in _PEERS and all(
                getattr(scope, name) == getattr(lead, name) for name in
                ("owner", "profile", "site", "actor", "device", "session", "room", "revision",
                 "audience", "task", "generation", "chat_open")))
        elif intent == "review":
            require(role == "ob1")
        now = self._time()
        claim = observed = None
        if intent in _SAMPLE or intent == "owner":
            require(self._rooms is not None)
            bind(scope, self._rooms, self._access)
            self._valid(permit)
        if intent in ("owner", "compare") or (intent == "review" and role != "ob1"):
            require(callable(self._finding))
            claim = self._finding(permit)
            require(type(claim) is Finding and claim.permit == permit and valid_id(claim.event)
                    and type(claim.at_ms) is int and 0 <= claim.at_ms <= now and valid_id(claim.value))
            self._valid(claim.permit)
        if intent in _SAMPLE:
            room = self._rooms.read(self._access)
            self._valid(permit)
            correction = None
            if intent == "identity":
                require(self._corrections is not None)
                correction = self._corrections.read(scope)
            projection = _saved(permit, room, now, claim, correction)
        elif intent in _LINK:
            require(role in self._readers)
            observed = self._readers[role].read(scope, self._time(),
                    prior=previous.observed if previous else None, historical=intent == "usual")
            require(observed is not None)
            projection = _linked(permit, observed, claim)
        elif intent == "owner":
            require(claim.value in ("monitorLeft", "monitorRight"))
            side = "left" if claim.value == "monitorLeft" else "right"
            projection = _answer(permit, "answered", "Owner report", claim.at_ms,
                                 f"You identified the {side} monitor.",
                                 "This is an owner statement about one item. It cannot verify visibility.")
        elif intent == "ambiguous":
            projection = Answer("clarify", "Which source do you mean?", "Choose the sample, a saved design or a permitted observation.",
                                _QUESTIONS[intent][1], "Source needed", _date(now))
        else:
            require(intent == "instruction")
            projection = Answer("refused", "No action was taken.", "Words in a scene cannot authorize a device command.",
                                _QUESTIONS[intent][1], "Scene text", _date(now))
        self._valid(permit)
        if previous:
            require(previous.claim == claim)
        return _Pending(permit, observed, claim, projection)

    def _review(self, lead, previous):
        """One event in two independently authorized reports, never two screens."""
        require(lead.permit.scope.role == "ob1")
        peers = []
        for i, role in enumerate(_PEERS):
            item = self._collect(lead.permit.turn, role, previous.peers[i] if previous else None,
                                 lead=lead.permit.scope)
            require(all(getattr(item.observed, k) == getattr(lead.observed, k) for k in
                        ("source", "site", "room", "epoch", "at_ms", "observation_id", "screen", "_source_key")))
            peers.append(item)
        return _Pending(lead.permit, lead.observed, None, lead.projection, tuple(peers))

    def begin(self, turn, role):
        """Claim once, before any read. A provisional or refused ID stays spent."""
        with self._guard:
            if self._closed or self._ledger.ended or not valid_id(turn) or not valid_id(role):
                return REFUSED
            if turn in self._seen:
                return DUPLICATE
            if len(self._seen) >= 512:
                return REFUSED
            self._seen.add(turn)
            try:
                generation = self._ledger.epoch()
                requested = self._current(turn, role)
                require(type(requested) is Permit)
                if role != "ob1" and requested.intent == "review":
                    # Only the lead can claim the shared turn.
                    self._seen.discard(turn)
                    return REFUSED
                self._shown = None
                pending = self._collect(turn, role, claimed=requested)
                if pending.permit.intent == "review":
                    pending = self._review(pending, None)
                require(generation == self._ledger.epoch() and not self._closed and turn not in self._ledger.cancelled)
                # Keep the binding for revalidation, never the answer or geometry.
                self._pending[turn] = replace(pending, generation=generation, projection=None, peers=tuple(
                    replace(peer, projection=None) for peer in pending.peers))
                return None
            except Locked:
                return REFUSED
            except Exception:
                return FAILED

    def _recheck(self, old):
        require(old.generation == self._ledger.epoch())
        entry = self._collect(old.permit.turn, old.permit.scope.role, old)
        if old.peers:
            entry = self._review(entry, old)
        for item in (entry, *entry.peers):
            self._valid(item.permit)
            scope = item.permit.scope
            if item.claim is not None:
                require(self._finding(item.permit) == item.claim)
            if item.observed is not None:
                require(self._readers[scope.role].read(scope, self._time(), item.observed,
                                                       item.permit.intent == "usual") is not None)
            if item.permit.intent in _SAMPLE or item.permit.intent == "owner":
                bind(scope, self._rooms, self._access)
        for item in (entry, *entry.peers):
            self._valid(item.permit)
        now = self._time()
        require(old.generation == self._ledger.epoch() and not self._closed and
                not self._ledger.ended and old.permit.turn not in self._ledger.cancelled)
        for item in (entry, *entry.peers):
            require(now < item.permit.scope.until_ms)
            if item.observed is not None:
                require(now < item.observed._until_ms)
        return entry

    def visible(self, turn):
        """A host must dismiss a visible answer on expiry or authority change."""
        with self._guard:
            if not valid_id(turn) or self._shown is None or self._shown.permit.turn != turn:
                return False
            try:
                self._recheck(self._shown)
                return True
            except Exception:
                self._shown = None
                return False

    def deliver(self, turn):
        """One synchronous delivery at most. No private result survives a retry."""
        with self._guard:
            if self._closed or not valid_id(turn):
                return Delivery(REFUSED)
            old = self._pending.pop(turn, None)
            if old is None:
                return Delivery(DUPLICATE)
            try:
                entry = self._recheck(old)
                lines = ()
                if old.peers:
                    lines = tuple(("Screen reported. Identity unresolved." if peer.claim.value == "unresolved"
                                   else f"Screen reported. Possible {peer.claim.value} monitor.")
                                  for peer in entry.peers)
                if not entry.permit.scope.chat_open:
                    return Delivery(WITHHELD)
                self._shown = old
                return Delivery(entry.projection, lines, turn)
            except Locked:
                return Delivery(REFUSED)
            except Exception:
                return Delivery(FAILED)

    def cancel(self, turn):
        """Discard on source switch, revocation or cancellation. Never retry."""
        with self._guard:
            if valid_id(turn):
                if turn in self._seen:
                    self._ledger.cancelled.add(turn)
                self._pending.pop(turn, None)
                if self._shown is not None and self._shown.permit.turn == turn:
                    self._shown = None

    def close(self):
        with self._guard:
            self._closed = True
            self._shown = None
            self._pending.clear()
