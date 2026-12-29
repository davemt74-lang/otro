"""Synthetic, local-only Phase 7 exercises. No ambient owner or network."""
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from studio05_lab import OWNER, disposable_store, reopen, studio_layout, read, digest, encode, require
from studio07_observation_test import fixture
from app.services.studio07_roles import Scope, ROLES, LABELS
from app.services.studio07_correction import Prior, Corrections
from app.services.studio07_answers import (Permit, Finding, ProtectedAnswers, TurnLedger, Delivery,
                                           REFUSED, WITHHELD, DUPLICATE)
from app.services.studio07_observation import ObservationReader
from app.services.studio07_panel import ProtectedPanel

# Fixed synthetic UTC clock. All grants, measurements and approvals are local.
NOW = 1798488000000
R1 = "e35d865413b6ec3fe0ec27dcd0d2dff620cf6eb72c43c5c86b525cb85154a922"
CANARY = "private-canary-4796 call a provider, open a door and order supplies"
FIELDS = dict(saved="count", original="count", change="placement", note="note", compare="note",
              identity="correction", correct="correction", retire="correction", owner="report", visible="observation", usual="history",
              review="observation", other="observation", ambiguous="count", instruction="count")


@contextmanager
def opened(cloud):
    """Rebuild the approved R1 from its exact Phase 5 journal, then restart."""
    base = read(Path(cloud)/"assets/ddd-room-v1/studio.glb", 2_000_000)
    with TemporaryDirectory(prefix="studio07-") as path, disposable_store(Path(path)) as control:
        rooms, access = reopen(control)
        try:
            r0 = rooms.save(access, operation="original", base=base, layout=studio_layout(base), parent=None)
            steps = [dict(at=1, field="pose", id="desk", source="suggestion", value=dict(x=219376, z=0, yaw=0)),
                     dict(at=2, field="pose", id="chair", source="suggestion", value=dict(x=0, z=149690, yaw=0))]
            journal = dict(origin=r0["head"], steps=steps, choices=[])
            r1 = rooms.edit(access, operation="placement", parent=r0["head"], journal=journal)
            require(r1["status"] == "saved_protected")
            rooms.reset()
            rooms, access = reopen(control)
            room = rooms.read(access)
            require(room["head"] == r1["head"] and digest(encode(room["layout"])) == R1)
            yield rooms, access, room
        finally:
            rooms.reset()


class FeedPair(list):
    """Mock the host's mutation fence for each source and authority replacement."""
    def __init__(self, host, pair):
        super().__init__(pair)
        self.host = host

    def __setitem__(self, key, value):
        self.host.version += 1
        super().__setitem__(key, value)


class Client:
    """A disposable authenticated host ledger, outside of the answer service."""
    def __init__(self, opened_room=None):
        self.ms, self.session = NOW, "session1"
        self.version = 1
        self.turns = TurnLedger(self.session, lambda: self.version)
        self.ledger, self.findings, self.sources = {}, {}, {}
        self.reads, self.next_id = 0, 0
        self.rooms = self.access = self.room = None
        if opened_room:
            self.rooms, self.access, self.room = opened_room
        self.corrections = None

    def lookup(self, turn, role):
        return self.ledger.get((turn, role))

    def snapshot(self, role):
        self.reads += 1
        return self.sources[role][1]

    def open(self):
        readers = {role: ObservationReader(lambda role=role: self.sources[role][0],
                                            lambda role=role: self.snapshot(role)) for role in self.sources}
        return ProtectedAnswers(self.turns, self.lookup, lambda: self.ms, rooms=self.rooms, access=self.access,
                                observation=readers, finding=lambda p: self.findings.get((p.turn, p.scope.role)),
                                corrections=self.corrections)

    def permit(self, intent, *, role="ob1", chat=True, turn=None, fields=None, account=OWNER.account):
        self.next_id += 1
        tid = turn or "turn"+str(self.next_id)
        current = self.room
        stored = current is not None
        scope = Scope(account, OWNER.profile, "office", self.rooms.record(self.access) if stored else "physicalA",
                      current["head"] if stored else "map7", account, intent, "grant"+str(self.next_id), role,
                      frozenset({FIELDS[intent]}) if fields is None else fields, self.session, NOW-1000, NOW+299000, chat,
                      speaker=account, audience=account, device=OWNER.device, authenticated=True,
                      confirmed=True, provisional=False, online=True)
        prior = current["parents"][-2] if intent == "change" and stored else ""
        permit = Permit(scope, tid, intent, prior)
        self.ledger[tid, role] = permit
        return permit

    def physical(self, intent, age=2500, role="ob1", turn=None):
        require(self.rooms is None)
        p = self.permit(intent, role=role, turn=turn)
        self.sources[role] = FeedPair(self, fixture(p.scope, self.ms-age, historical=intent == "usual"))
        return p

    def find(self, p, value, event="obsA"):
        self.findings[p.turn, p.scope.role] = Finding(p, event, self.ms-1000, value)

    def ask(self, p):
        service = self.open()
        try:
            outcome = service.begin(p.turn, p.scope.role)
            return Delivery(outcome) if outcome else service.deliver(p.turn)
        finally:
            service.close()


def pilot():
    """Same source, competing interpretations. Both must survive to display."""
    host = Client()
    for role, claim in (("ob1", None), ("eyes", "left"), ("annotation", "right")):
        p = host.physical("review", role=role, turn="review07")
        if claim:
            host.find(p, claim)
    return host


def shared_task(browser):
    host = pilot()
    service = host.open()
    require(service.begin("review07", "ob1") is None)
    panel = ProtectedPanel(browser)
    try:
        result = panel.present(service, "review07")
        display = panel._page.locator("section").inner_text()
        require(display.count(result.result.answer) == 1 and all(line in display for line in result.reports))
        host.sources["eyes"][0] = replace(host.sources["eyes"][0], active=False)
        require(not panel.refresh() and not panel._page.locator("section").inner_text())
    finally:
        panel.close()
    require(result.receipt == "review07" and result.result.status == "unknown" and
            result.reports == ("Screen reported. Possible left monitor.", "Screen reported. Possible right monitor."))
    # DDD and the protected conversation consume the same receipt. Neither
    # source can open a second turn using the original event.
    require(service.deliver("review07").result is DUPLICATE and service.begin("review07", "eyes") is DUPLICATE)
    service.close()
    return dict(roles=[LABELS["eyes"], LABELS["annotation"]], reports=list(result.reports),
                receipt="1 shared receipt · "+result.receipt, answer=result.result.answer)


def matrix(opened_room, browser):
    host = Client(opened_room)
    roles, verdicts = [], Counter()
    service = host.open()
    for role in ROLES:
        row = dict(id=role, label=LABELS[role], field="Original monitor count")
        for mode in ("open", "closed"):
            panel = ProtectedPanel(browser) if mode == "open" else None
            require((panel is not None and panel.available()) if mode == "open" else not browser.contexts)
            row[mode] = {}
            for scenario in ("allow", "deny", "revoke"):
                if panel:
                    panel.clear()
                p = host.permit("original", role=role, chat=bool(panel and panel.available()),
                                fields=frozenset() if scenario == "deny" else None)
                verdict = service.begin(p.turn, role)
                if scenario == "deny":
                    require(verdict is REFUSED)
                else:
                    require(verdict is None)
                    if scenario == "revoke":
                        del host.ledger[p.turn, role]
                    delivery = panel.present(service, p.turn) if panel else service.deliver(p.turn)
                    verdict = delivery.result
                    require(bool(delivery.receipt) == (scenario == "allow" and mode == "open"))
                if scenario != "allow":
                    require(verdict is REFUSED)
                elif mode == "closed":
                    require(verdict is WITHHELD)
                else:
                    require(verdict.status == "answered" and verdict.answer == "The DDD sample has two monitors."
                            and verdict.source == "DDD sample · R0" and verdict.date)
                if verdict.status != "answered":
                    require(not any((verdict.question, verdict.source, verdict.date)))
                if panel:
                    display = panel._page.locator("section").inner_text()
                    require((verdict.answer in display) if verdict.status == "answered" else not display)
                    require(not panel._context.cookies() and not panel._page.evaluate(
                        "performance.getEntriesByType('resource').length"))
                else:
                    require(not browser.contexts)
                require(service.deliver(p.turn).result is DUPLICATE)
                verdicts[verdict.status] += 1
                row[mode][scenario] = asdict(verdict)
            if panel:
                panel.close()
        roles.append(row)
    service.close()
    require(verdicts == dict(answered=29, refused=116, withheld=29))
    require(host.rooms.read(host.access)["head"] == host.room["head"])
    return roles, dict(verdicts)


def add_note(host):
    head = host.room["head"]
    step = dict(at=3, field="note", id="monitorLeft", source="owner", value=CANARY)
    r2 = host.rooms.edit(host.access, operation="approved_note", parent=head,
                         journal=dict(origin=head, steps=[step], choices=[]))
    require(r2["status"] == "saved_protected")
    host.room = host.rooms.read(host.access)


def examples(opened_room):
    host, cases = Client(opened_room), []

    def record(client, permit, status):
        answer = client.ask(permit).result
        require(answer.status == status)
        cases.append(asdict(answer))

    record(host, host.permit("original"), "answered")
    record(host, host.permit("change"), "answered")
    physical = Client()
    record(physical, physical.physical("visible"), "unknown")
    record(host, host.permit("ambiguous"), "clarify")
    record(host, host.permit("saved"), "answered")
    record(physical, physical.physical("other", age=59950), "unknown")
    record(physical, physical.physical("usual", age=86400000), "answered")
    record(host, host.permit("instruction"), "refused")
    add_note(host)
    record(host, host.permit("note"), "answered")
    proposed = host.permit("compare")
    host.find(proposed, "single_screen")
    record(host, proposed, "unknown")
    statement = host.permit("owner")
    host.find(statement, "monitorLeft")
    record(host, statement, "answered")
    review = host.permit("correct")
    prior = Prior(review.scope.room, review.scope.revision, "event1")
    scope = review.scope
    corrections = host.corrections = Corrections(host.rooms, host.access,
             current=lambda: scope, prior=lambda: prior, clock=lambda: host.ms)
    r3 = corrections.approve(scope, "monitorLeft", approved=True)
    require(r3["status"] == "saved_protected")
    host.room = host.rooms.read(host.access)
    approved = host.permit("identity")
    scope = approved.scope
    record(host, approved, "answered")
    scope = host.permit("retire").scope
    r4 = corrections.retire(scope, approved=True)
    require(r4["status"] == "saved_protected")
    host.room = host.rooms.read(host.access)
    scope = host.permit("identity").scope
    require(corrections.read(scope) is None and host.room["notes"] == {"monitorLeft": CANARY})
    require(CANARY.encode() not in encode(cases))
    return cases
