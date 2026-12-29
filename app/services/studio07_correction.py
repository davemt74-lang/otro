"""Owner-reviewed identity correction for the two synthetic Studio monitors.

A trusted local controller supplies the exact event reference under review.
Only a visible, previously empty label and its ordinary R7 journal are saved.
The operation binds the reference without copying observed data into the room.
Reading a label or reverting an edit cannot establish an identity correction.
"""
from dataclasses import dataclass

from .private_access_r7 import Locked, digest, encode, require, valid_id
from .room_edits_r7 import field_value
from .room_store_r7 import _operation
from .studio07_roles import bind, check


_LABELS = {"monitorLeft": "Left monitor", "monitorRight": "Right monitor"}


@dataclass(frozen=True, slots=True, repr=False)
class Prior:
    room: str
    revision: str
    event: str
    item: str = "screen"
    field: str = "identity"


def _validate(prior):
    require(type(prior) is Prior and all(valid_id(getattr(prior, key)) for key in Prior.__slots__)
            and prior.item == "screen" and prior.field == "identity")


class Corrections:
    """No remote entry point. All callbacks are local, read-only authority checks.

    Construct at review time. A fresh 'correct' or 'retire' grant applies
    only to that exact owner decision. To read after a save, obtain a fresh
    'identity' scope for the new head. Reconcile held writes through R7.
    """

    def __init__(self, rooms, access, *, current, prior, clock):
        self._rooms, self._access = rooms, access
        self._current, self._prior, self._clock = current, prior, clock
        self._last = -1
        try:
            self._anchor = prior()
            _validate(self._anchor)
        except Exception:
            raise Locked() from None

    def _authorized(self, scope):
        at = self._clock()
        check(scope, self._current, "correction", at)
        require(scope.role == "ob1" and scope.chat_open and at >= self._last)
        self._last = at
        prior = self._prior()
        _validate(prior)
        require(prior == self._anchor and scope.room == prior.room)
        return at

    def _review(self, scope, task):
        self._authorized(scope)
        require(scope.task == task)
        bind(scope, self._rooms, self._access)
        state, current = self._rooms._view(self._access, "room.read")
        require(state["level"] == "protected" and state["rehearsal"] is False
                and current["head"] == scope.revision)
        room = self._rooms.read(self._access)
        require(room["head"] == scope.revision)
        self._authorized(scope)
        return room

    def _key(self, target, parent, retire):
        p = self._anchor
        return "correction_" + digest(encode([
            "studio01.identity.v1", p.room, p.revision, p.event, p.item, p.field,
            self._access.scope.device, self._access.writer, target, parent, retire,
        ]))

    def _active(self, room):
        last = room["history"][-1]
        if last["parent"] != self._anchor.revision or last["device"] != self._access.scope.device:
            return None
        for target, label in _LABELS.items():
            if last["operation"] != _operation(self._key(target, last["parent"], False)):
                continue
            journal = last.get("editor")
            require(journal and journal["origin"] == last["parent"] and not journal["choices"]
                    and len(journal["steps"]) == 1)
            step = journal["steps"][0]
            require(step["source"] == "owner" and step["id"] == target and step["field"] == "label"
                    and step["value"] == field_value(room["document"], target, "label") == label)
            return target
        return None

    def read(self, scope):
        """Resolve only the currently approved head. No searches or state writes."""
        try:
            result = self._active(self._review(scope, "identity"))
            bind(scope, self._rooms, self._access)
            self._authorized(scope)
            return result
        except Exception:
            raise Locked() from None

    def approve(self, scope, target, *, approved):
        require(approved is True and type(target) is str and target in _LABELS)
        return self._save(scope, target)

    def retire(self, scope, *, approved):
        require(approved is True)
        return self._save(scope, None)

    def _save(self, scope, target):
        try:
            retire = target is None
            room = self._review(scope, "retire" if retire else "correct")
            if retire:
                target = self._active(room)
                require(target is not None)
            else:
                require(room["head"] == self._anchor.revision)
                require(field_value(room["document"], target, "label") == "")
            require(not field_value(room["document"], target, "lock"))
            require(self._rooms._allowed(self._access, "room.save"))
            step = dict(id=target, field="label", value="" if retire else _LABELS[target],
                        source="revert" if retire else "owner", at=self._authorized(scope))
            journal = dict(origin=scope.revision, steps=[step], choices=[])
            op = self._key(target, scope.revision, retire)

            def still_valid():
                # Called inside the writer lease. Do not open another read
                # transaction while R7 checks the writer, save grant and parent.
                try:
                    self._authorized(scope)
                    return self._rooms._allowed(self._access, "room.read")
                except Exception:
                    return False

            # The same room editor path as Phase 5, with an additional
            # revocation check at the R7 witness commit boundary.
            receipt = self._rooms._write(self._access, op, scope.revision, None, None, None, False,
                                         editor=journal, still_valid=still_valid)
            self._authorized(scope)
            return receipt
        except Exception:
            raise Locked() from None
