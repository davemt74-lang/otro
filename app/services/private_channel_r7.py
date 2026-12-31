"""R7 private route over an already connected stream.

The direct and relay adapters use the same mutually authenticated TLS channel.
There is no listener, URL input, public device command, credential bootstrap,
generic RPC or legacy bridge path. A deployment supplies separately reviewed
endpoint certificates and independently pinned client software.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
import secrets
import socket
import ssl
import struct
import threading
import time

from .private_access_r7 import (
    CONTROL_LIMIT, PROTOCOL, REMOTE, Locked, ReviewedBuild, decode, digest,
    encode, fields, require, valid_id,
)
from . import private_store as storage

_MAX = 65536
_HELLO = "view.authorize"
_SERVER = "vp3-home.invalid"


@dataclass(frozen=True)
class Endpoint:
    certificate: str
    key: str
    trust_root: str

    def wrap(self, stream, *, home):
        try:
            require(isinstance(stream,socket.socket) and not isinstance(stream,ssl.SSLSocket))
            stream.settimeout(8)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if home else ssl.PROTOCOL_TLS_CLIENT)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_3
            ctx.verify_mode = ssl.CERT_REQUIRED
            ctx.options |= ssl.OP_NO_COMPRESSION | ssl.OP_NO_TICKET
            if home:
                ctx.num_tickets = 0
            ctx.load_verify_locations(cafile=self.trust_root)
            ctx.load_cert_chain(self.certificate, self.key)
            ctx.set_alpn_protocols([PROTOCOL])
            secured = ctx.wrap_socket(stream, server_side=home,
                                      server_hostname=None if home else _SERVER)
            if secured.selected_alpn_protocol() != PROTOCOL or not secured.getpeercert(binary_form=True):
                secured.close()
                raise Locked()
            return secured
        except Exception:
            stream.close()
            raise Locked() from None


def _exact(stream, size, deadline):
    buf = bytearray()
    while len(buf) < size:
        wait = deadline - time.monotonic()
        require(wait > 0)
        stream.settimeout(wait)
        chunk = stream.recv(size-len(buf))
        require(chunk)
        buf.extend(chunk)
    return bytes(buf)


def _receive(stream, *, idle=12):
    prefix = _exact(stream,4,time.monotonic()+idle)
    size = struct.unpack("!I",prefix)[0]
    require(0 < size <= _MAX)
    return decode(_exact(stream,size,time.monotonic()+5))


def _send(stream, message):
    data = encode(message)
    require(len(data) <= _MAX)
    stream.settimeout(5)
    stream.sendall(struct.pack("!I",len(data))+data)


def _writer(store):
    with storage._open(store.control, recover=True) as db:
        state = store._state(db)
        require(not state["rehearsal"])
        return (state["vault"], state["generation"], state["permission"])


def writer_identity():
    from ..private_storage_api import _local
    store = _local()
    require(store is not None)
    return _writer(store)


def _commit_lease(authority, grant, action):
    @contextmanager
    def lease(writer):
        # Take the same lock used by revoke() until the store has finished
        # its final commit. A denial retires staged data without publishing it.
        with authority._lock:
            try:
                authority.check(grant,action)
                allowed = writer == grant.writer
            except Locked:
                allowed = False
            yield allowed
    return lease


def _chat(authority, grant, action, body):
    from ..private_storage_api import _local
    fields(body, "operation", *(("text",) if action=="chat.save" else ()))
    scope = grant.scope
    operation = body["operation"]
    require(valid_id(operation))
    store = _local()
    require(store is not None and _writer(store)==grant.writer)
    group = [scope.account,scope.profile,scope.person,scope.record]
    record = "turn_" + digest(encode([*group,operation]))
    authority.check(grant,action)
    if action == "chat.read":
        value, receipt = store.read(record,scope.profile,now=authority.now())
        data = value["data"]
        require(value["kind"]=="turn" and data["thread"]==scope.record and data["turn"]==operation
                and data["origin"]==digest(encode(group)))
        return dict(operation=operation,text=data["text"],revision=receipt["revision"])
    require(type(body["text"]) is str and 0 < len(body["text"]) <= 6000 and body["text"].strip())
    if grant.level not in ("local","protected"):
        return {"operation":operation,"status":"pending"}
    _, generation, permission = grant.writer
    receipt = store.save(operation=record, record=record, kind="turn", profile=scope.profile,
                         actor=store.owner, generation=generation, permission=permission, prior=0,
                         data={"thread":scope.record, "turn":operation,"text":body["text"],
                               "origin":digest(encode(group)), "author":scope.person,
                               "device":scope.device},
                         required_level=grant.level, deadline=time.monotonic()+7.5,
                         commit_guard=_commit_lease(authority,grant,action))
    expected = "saved_protected" if grant.level == "protected" else "saved_locally"
    if receipt["status"] != expected:
        return {"operation":operation,"status":"pending"}
    return dict(operation=operation,status=expected,revision=receipt["revision"])


def _run(authority, grant, name, body):
    authority.check(grant, name)
    require(type(body) is dict and writer_identity()==grant.writer)
    scope = grant.scope
    if name in ("chat.save","chat.read"):
        result = _chat(authority,grant,name,body)
    elif name == "playback.control":
        result = authority.command(grant,body)
    elif name == "status.read":
        from .protection_r7 import remote_summary
        fields(body)
        result = remote_summary()
        require(type(result["checked_at"]) is int and 0 <= authority.now()-result["checked_at"] < 20)
        fields(result,"state","level","copies","required","pending","checked_at",
               "proof_seconds","backup_age_seconds","zero_loss_certified")
    elif name in ("alerts.read","alerts.ack"):
        from . import private_incidents as alerts
        # Bind delivery identities to actor and profile, even on a shared device.
        key = digest(encode([scope.device,scope.person,scope.profile]))
        guard = _commit_lease(authority,grant,name)
        if name=="alerts.read":
            fields(body)
            result = {"items":alerts.pending_for(key,scope.account,commit_guard=guard)}
        else:
            fields(body,"delivery")
            require(valid_id(body["delivery"]))
            result = {"acknowledged":alerts.acknowledge(key,scope.account,body["delivery"],commit_guard=guard)}
    else:
        raise Locked()
    require(writer_identity()==grant.writer)
    authority.check(grant,name)
    return result


def _display(grant):
    from ..private_storage_api import _local
    store = _local()
    require(store is not None)
    with storage._open(store.control, recover=True) as db:
        state = store._state(db)
        require(not state["rehearsal"] and
                (state["vault"], state["generation"], state["permission"]) == grant.writer)
        return grant.display(writer_level=state["level"])


def serve(stream, endpoint, authority):
    """Serve one preauthorized socket, rejecting malformed/stale traffic without disclosure."""
    try:
        with endpoint.wrap(stream,home=True) as tls:
            peer = digest(tls.getpeercert(binary_form=True))
            hello = _receive(tls)
            fields(hello,"protocol","release")
            require(hello["protocol"] == PROTOCOL)
            grant = authority.resolve(peer, hello["release"])
            require(writer_identity() == grant.writer)
            channel = secrets.token_hex(24)
            description = {"channel":channel,"grant":_display(grant),
                           "output":vars(grant.output) if grant.output else None}
            with authority.commit(grant,None):
                _send(tls,description)
            for seq in range(1, 513):
                message = _receive(tls, idle=min(20,max(1,grant.expires-authority.now())))
                authority.check(grant)
                fields(message, "channel","session","revision","seq","at","action","body")
                name = message["action"]
                require(message["channel"]==channel and message["session"]==grant.session
                        and type(message["revision"]) is int and message["revision"]==grant.revision
                        and type(message["seq"]) is int and seq == message["seq"]
                        and type(message["at"]) is int and 0 <= authority.now()-message["at"] <= 10
                        and type(name) is str and (name in REMOTE or name==_HELLO)
                        and (name in ("chat.save","chat.read") or len(encode(message)) <= CONTROL_LIMIT))
                if name == _HELLO:
                    fields(message["body"])
                    authority.check(grant)
                    require(writer_identity() == grant.writer)
                    result = _display(grant)
                else:
                    result = _run(authority, grant, name, message["body"])
                with authority.commit(grant,None if name==_HELLO else name):
                    _send(tls,{"channel":channel,"seq":seq,"result":result})
    except Exception:
        # The remote peer observes a closed channel. Do not log provider
        # exceptions, validation details, message bodies or private metadata.
        return False
    return True


class Client:
    """Client connection used exclusively by the independent, verified display host."""

    def __init__(self, stream, endpoint, *, home_pin, review: ReviewedBuild, manifest, signature, assets,
                 expected: dict, clock=time.time):
        self._mutex = threading.Lock()
        self._clock = clock
        self._seq = 0
        self._socket = None
        try:
            fields(expected,"account","person","device","profile")
            self.assets = review.verify(assets,manifest,signature,now=int(clock()))
            self._review = review
            self._socket = endpoint.wrap(stream,home=False)
            require(digest(self._socket.getpeercert(binary_form=True))==home_pin)
            _send(self._socket,{"protocol":PROTOCOL,"release":review.manifest})
            info = _receive(self._socket)
            fields(info,"channel","grant","output")
            grant = info["grant"]
            fields(grant,"account","profile","person","device","revision","expires","actions","client","session")
            now = int(self._clock())
            require(valid_id(info["channel"]) and grant["client"]==PROTOCOL and valid_id(grant["session"])
                    and type(grant["revision"]) is int and grant["revision"]>0
                    and type(grant["expires"]) is int and now < grant["expires"] <= min(review.expires,now+300)
                    and type(grant["actions"]) is list and frozenset(grant["actions"]) <= REMOTE
                    and all(valid_id(v) and grant[k]==v for k,v in expected.items()))
            self._channel,self._grant,self._output = info["channel"],grant,info["output"]
        except Exception:
            self._shutdown()
            stream.close()
            raise Locked() from None

    def _shutdown(self):
        if self._socket is not None:
            self._socket.close()
            self._socket = None

    def exchange(self, name, body):
        with self._mutex:
            try:
                require(self._socket is not None and type(body) is dict)
                now = int(self._clock())
                require(now < self._grant["expires"] and (name == _HELLO or name in self._grant["actions"]))
                if name == "playback.control":
                    fields(body,"operation","command")
                    body = dict(body,output=self._output)
                self._seq += 1
                request = {"channel":self._channel, "session":self._grant["session"],
                           "revision":self._grant["revision"],"seq":self._seq,"at":now,"action":name,"body":body}
                require(name in ("chat.save","chat.read") or len(encode(request)) <= CONTROL_LIMIT)
                _send(self._socket,request)
                frame = _receive(self._socket, idle=16 if name == "chat.save" else 12)
                fields(frame,"channel","seq","result")
                require(frame["channel"]==self._channel and frame["seq"]==self._seq
                        and type(frame["result"]) is dict and now <= int(self._clock()) < self._grant["expires"])
                if name==_HELLO:
                    require(frame["result"]==self._grant)
                return frame["result"]
            except Exception:
                self._shutdown()
                raise Locked() from None

    async def authorize(self):
        return await asyncio.to_thread(self.exchange,_HELLO,{})

    async def request(self,action,body):
        return await asyncio.to_thread(self.exchange,action,body)

    async def close(self):
        await asyncio.to_thread(self._shutdown)
