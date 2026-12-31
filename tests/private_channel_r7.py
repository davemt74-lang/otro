"""Synthetic R7 grants, app release verification and end-to-end TLS on isolated sockets."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime,timedelta,timezone
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from unittest import TestCase,main
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import ec,ed25519
from cryptography.x509.oid import ExtendedKeyUsageOID,NameOID

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from app.services.private_access_r7 import (
    Authority, Scope, ReviewedBuild, Output, REMOTE, PROTOCOL, FILES, Locked, PURPOSE, digest, encode, decode
)
from app.services import private_channel_r7 as channel, private_store
from app.services.private_relay_r7 import relay_pair

SCOPE=Scope("account","profile","person","phoneA","person","main","phone")
OUTPUT=Output("active","person","phoneA","speakers",3)
CHAT={"operation":"turn1","text":"SYNTHETIC-PRIVATE-6775"}
CMD={"operation":"control1","command":"pause"}


def certificates(folder):
    # Disposable CA and independent server / trusted / non-enrolled keypairs.
    start=datetime.now(timezone.utc)
    def name(label):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,label)])
    def make(label,issuer,key,signer,ca=False):
        cert=(x509.CertificateBuilder().subject_name(name(label)).issuer_name(name(issuer))
              .public_key(key.public_key()).serial_number(x509.random_serial_number())
              .not_valid_before(start-timedelta(minutes=1)).not_valid_after(start+timedelta(hours=1))
              .add_extension(x509.BasicConstraints(ca=ca,path_length=None),critical=True)
              .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()),False)
              .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()),False)
              .add_extension(x509.KeyUsage(True,False,False,False,False,ca,ca,False,False),True))
        if not ca:
            use=ExtendedKeyUsageOID.SERVER_AUTH if label=="vp3-home.invalid" else ExtendedKeyUsageOID.CLIENT_AUTH
            cert=cert.add_extension(x509.ExtendedKeyUsage([use]),False).add_extension(
                    x509.SubjectAlternativeName([x509.DNSName(label)]),False)
        cert=cert.sign(signer,hashes.SHA256())
        public=folder/(label+".crt")
        public.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        if ca:
            return public
        secret=folder/(label+".key")
        secret.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,
                                             serialization.NoEncryption()))
        return channel.Endpoint(str(public),str(secret),str(root)),digest(cert.public_bytes(serialization.Encoding.DER))
    signer=ec.generate_private_key(ec.SECP256R1())
    root=make("test","test",signer,signer,True)
    return [make(n,"test",ec.generate_private_key(ec.SECP256R1()),signer)
            for n in ("vp3-home.invalid","approved.invalid","other.invalid")]


@contextmanager
def direct():
    a,b=socket.socketpair()
    with a,b:
        yield a,b,{}


class Fixtures(TestCase):
    @classmethod
    def setUpClass(cls):
        tmp=tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.base=Path(tmp.name).resolve()
        (cls.server,cls.home_pin),(cls.device,cls.pin),(cls.other,cls.otherpin)=certificates(cls.base)
        cls.assets={k:(ROOT/"private-client-r7"/k).read_bytes() for k in FILES}
        key=ed25519.Ed25519PrivateKey.generate()
        cls.manifest=encode(dict(client=PROTOCOL,build=3,revision=1,
                                 assets={k:digest(v) for k,v in cls.assets.items()}))
        cls.signature=key.sign(cls.manifest)
        cls.review=ReviewedBuild(key.public_key().public_bytes_raw(),3,digest(cls.manifest),int(time.time())+900,1)

    def setUp(self):
        directory=Path(tempfile.mkdtemp(dir=self.base))
        os.environ.update(HOME=str(directory),USERPROFILE=str(directory),LOCALAPPDATA=str(directory),
                          HOMESERVER_DATA_DIR=str(directory))
        from app.config import settings
        old=settings.data_dir
        object.__setattr__(settings,"data_dir",directory)
        self.addCleanup(object.__setattr__,settings,"data_dir",old)
        from app.private_storage_api import _local
        self.store=_local(True)
        self.played=[]
        self.ok=True
        self.offset=0
        self.policy=Authority("account",self.review,current=lambda g:self.ok,
                              clock=lambda:time.time()+self.offset,monotonic=lambda:time.monotonic()+self.offset,
                              player=lambda target,cmd:self.played.append((target,cmd)) is None)
        self.policy.select_output(OUTPUT)
        self.grant=self.issue()

    def issue(self,scope=SCOPE,**opts):
        return self.policy.issue(scope,**(dict(peer=self.pin,actions=REMOTE,writer=channel.writer_identity(),
                             seconds=120,level="local",output=OUTPUT)|opts))

    @contextmanager
    def connect(self, *, relay=False, expected=None, **changes):
        factory=relay_pair(pair_factory=socket.socketpair) if relay else direct()
        with factory as (left,right,report):
            thread=threading.Thread(target=channel.serve,args=(right,self.server,self.policy),daemon=True)
            thread.start()
            client=None
            try:
                client=channel.Client(left,**(dict(endpoint=self.device,home_pin=self.home_pin,
                     review=self.review,manifest=self.manifest,signature=self.signature,assets=self.assets,
                     expected=expected or {k:getattr(SCOPE,k) for k in ("account","person","device","profile")})|changes))
                yield client,report
            finally:
                if client:
                    client._shutdown()
                left.close()
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())

    def denied(self,**opts):
        with self.assertRaises(Locked):
            with self.connect(**opts):
                self.fail("client unlocked")


class ChannelTests(Fixtures):
    def test_direct_relay_retry_and_alerts(self):
        from app.services import private_incidents
        private_incidents.observe("storage","degraded",revision=1)
        with self.connect() as (c,_):
            self.assertEqual(asyncio.run(c.authorize())["client"],PROTOCOL)
            result=c.exchange("chat.save",CHAT)
            self.assertEqual(result["status"],"saved_locally")
            self.assertEqual(c.exchange("status.read",{})["zero_loss_certified"],False)
            msg=c.exchange("alerts.read",{})["items"][0]
            self.assertEqual(msg["state"],"degraded")
        with self.connect(relay=True) as (c,report):
            self.assertEqual(c.exchange("alerts.read",{})["items"],[msg])
            self.assertTrue(c.exchange("alerts.ack",{"delivery":msg["delivery"]})["acknowledged"])
            self.assertFalse(c.exchange("alerts.read",{})["items"])
            self.assertEqual(c.exchange("chat.save",CHAT),result)
            self.assertEqual(c.exchange("chat.read",{"operation":"turn1"})["text"],CHAT["text"])
            self.assertRaises(Locked,c.exchange,"chat.save",CHAT|{"text":"different"})
        self.assertEqual(self.store.status()["sequence"],1)
        self.assertEqual(set(report),{"client_bytes","home_bytes","reason"})
        self.assertGreater(report["client_bytes"],0)

    def test_matrix(self):
        for role in ("owner","phone","subject","guest","listener","recipient"):
            scope=replace(SCOPE,role=role)
            for action in ("storage.unlock","storage.restore","storage.replace","camera.enroll","recovery.verify"):
                self.assertFalse(scope.allows(action,PURPOSE[action]))
                self.assertEqual(scope.allows(action,PURPOSE[action],local=True),role=="owner")
            for action in PURPOSE:
                self.assertFalse(scope.allows(action,"unrelated"))
                self.assertFalse(replace(scope,subject="other").allows(action,PURPOSE[action]))
            self.assertEqual(scope.allows("music.read","playback"),role in ("listener","recipient","owner"))
            self.assertEqual(scope.allows("chat.save","conversation"),role in ("phone","owner"))
        for kwargs in (dict(account="wrong"),dict(person="other"),dict(role="guest"),dict(role="recipient")):
            self.assertRaises(Locked,self.issue,replace(SCOPE,**kwargs))
        self.assertRaises(Locked,self.issue,actions=frozenset({"storage.restore"}),output=None)
        self.assertRaises(Locked,self.issue,seconds=301)
        self.assertRaises(Locked,self.issue,output=replace(OUTPUT,listener="second"))
        self.assertRaises(Locked,self.issue,actions=frozenset({"alerts.ack"}),output=None)

    def test_changed_client_and_wrong_authority(self):
        self.denied(assets=self.assets|{"client.js":b"edited"})
        self.denied(signature=b"0"*64)
        self.denied(review=replace(self.review,build=4))
        self.denied(review=replace(self.review,expires=1))
        self.denied(review=replace(self.review,signer=b"0"*32))
        self.denied(home_pin=self.otherpin)
        self.denied(endpoint=self.other)
        self.denied(expected=dict(account="other",person="person",device="phoneA",profile="profile"))
        self.policy.reset()
        self.denied()

    def test_revoke_during_save(self):
        with self.connect() as (c,_):
            def interrupt(place,index):
                if place=="before_witness":
                    self.policy.revoke(SCOPE.device,"chat.save")
            with patch.object(private_store,"_boundary",side_effect=interrupt):
                self.assertRaises(Locked,c.exchange,"chat.save",CHAT)
        self.assertEqual(self.store.status()["sequence"],0)
        self.assertTrue(self.store.status()["write_available"])
        with self.connect() as (c,_):
            self.assertIn("status.read",asyncio.run(c.authorize())["actions"])
            self.assertNotIn("chat.save",asyncio.run(c.authorize())["actions"])
            self.assertRaises(Locked,c.exchange,"chat.save",CHAT)
        self.issue()
        with self.connect() as (c,_):
            self.assertEqual(c.exchange("chat.save",CHAT|{"operation":"new"})["revision"],1)

    def test_unapproved_fallback_and_profile_isolation(self):
        for level in ("protected","maximum"):
            grant=self.issue(level=level)
            with self.connect() as (c,_):
                actions=asyncio.run(c.authorize())["actions"]
                self.assertIn("chat.read",actions)
                self.assertNotIn("chat.save",actions)
                self.assertRaises(Locked,c.exchange,"chat.save",CHAT)
            # Even bypassing the normal client's refusal yields no local write.
            self.assertEqual(channel._chat(self.policy,grant,"chat.save",CHAT)["status"],"pending")
            self.issue(level=level,actions=frozenset({"chat.save"}),output=None)
            self.denied()
        self.assertEqual(self.store.status()["sequence"],0)
        self.issue()
        with self.connect() as (c,_):
            self.assertEqual(c.exchange("chat.save",CHAT)["revision"],1)
        self.issue(replace(SCOPE,profile="second"))
        with self.connect(expected=dict(account="account",person="person",device="phoneA",profile="second")) as (c,_):
            self.assertRaises(Locked,c.exchange,"chat.read",{"operation":"turn1"})
        self.issue()
        self.store.fence(generation=1,pause=True)
        self.denied()

    def test_idle_lease_expiry_reclaims_capacity_and_peer(self):
        def add(number, peer):
            return self.issue(replace(SCOPE,device=f"screen{number}"),peer=peer,
                              actions=frozenset({"status.read"}),output=None,seconds=5)
        self.assertRaises(Locked,add,2,self.pin)
        leases=[add(i,f"{i:064x}") for i in range(63)]
        self.assertRaises(Locked,add,64,f"{64:064x}")
        self.offset=6
        replacement=add(64,leases[0].peer)
        self.policy.check(replacement)
        self.policy.check(self.grant)
        self.assertRaises(Locked,add,65,self.pin)
        self.offset=0
        self.assertRaises(Locked,self.policy.check,leases[1])

    def test_disconnect_keeps_local_audio_until_listener_switch(self):
        target=replace(OUTPUT,session="second-session",listener="second")
        self.policy.controller_lost(self.grant)
        self.denied()
        active=self.issue()
        self.policy.controller_lost(self.grant)
        self.policy.check(active,"playback.control")
        with self.connect() as (c,_):
            self.ok=False
            self.assertRaises(Locked,c.exchange,"playback.control",CMD)
        self.ok=True
        self.policy.reset()
        self.assertEqual(self.policy._output,OUTPUT)
        self.assertFalse(self.played)
        approved=self.issue()
        self.assertRaises(Locked,self.policy.change_listener,target,stop_and_lock=lambda _:False)
        self.assertRaises(Locked,self.policy.check,approved)
        self.assertRaises(Locked,self.policy.select_output,target)
        stopped=[]
        self.policy.change_listener(target,stop_and_lock=lambda prior:stopped.append(prior) is None)
        self.assertEqual(stopped,[OUTPUT])
        self.assertRaises(Locked,self.issue)
        self.assertEqual(self.policy._output,target)

    def test_expiry_replay_and_listener_switch(self):
        with self.connect() as (c,_):
            self.assertTrue(c.exchange("playback.control",CMD)["accepted"])
            self.assertRaises(Locked,c.exchange,"playback.control",CMD)
        with self.connect(relay=True) as (c,_):
            self.assertRaises(Locked,c.exchange,"playback.control",CMD)
        with self.connect() as (c,_):
            self.policy.select_output(replace(OUTPUT,listener="changed"))
            self.assertRaises(Locked,c.exchange,"playback.control",CMD|{"operation":"new"})
        self.assertEqual(self.played,[(OUTPUT,"pause")])
        with self.connect() as (c,_):
            self.assertIn("chat.read",asyncio.run(c.authorize())["actions"])
            self.offset=121
            self.assertRaises(Locked,c.exchange,"chat.save",CHAT)
        self.offset=0
        self.denied()

    def test_wire_rejects_extra_fields_old_time_and_stale_sequences(self):
        for changes in (dict(seq=2),dict(revision=0),dict(at=int(time.time())-15),dict(extra="x"),
                        dict(action="storage.unlock"),dict(channel="other"),dict(session="old"),
                        dict(body=dict(CMD,output=vars(OUTPUT),title="forbidden")),
                        dict(body=dict(CMD,output=vars(OUTPUT),extra="a"*17000))):
            with self.connect() as (c,_):
                request=dict(seq=1,revision=self.grant.revision,session=self.grant.session,
                             channel=c._channel,at=int(time.time()),action="playback.control",
                             body=dict(CMD,output=vars(OUTPUT)))|changes
                channel._send(c._socket,request)
                with self.assertRaises((Locked,OSError)):
                    channel._receive(c._socket)
        self.assertFalse(self.played)
        for bad in (b'{"id":1,"id":2}',b'{"x":NaN}',b'[]',b'{"foo":1.0e+1000}'):
            self.assertRaises(Locked,decode,bad)

    def test_alert_permission_changed_before_acknowledgement(self):
        from app.services import private_incidents
        private_incidents.observe("storage","degraded",revision=1)
        with self.connect() as (c,_):
            first=c.exchange("alerts.read",{})["items"]
            original=private_incidents.acknowledge
            def revoke(*args,**options):
                self.policy.revoke(SCOPE.device,"alerts.ack")
                return original(*args,**options)
            with patch.object(private_incidents,"acknowledge",side_effect=revoke):
                self.assertRaises(Locked,c.exchange,"alerts.ack",{"delivery":first[0]["delivery"]})
        with self.connect() as (c,_):
            self.assertEqual(c.exchange("alerts.read",{})["items"],first)

    def test_disconnect_requires_explicit_new_channel(self):
        with self.connect() as (c,_):
            c._socket.close()
            self.assertRaises(Locked,c.exchange,"chat.save",CHAT)
        with self.connect(relay=True) as (c,_):
            self.ok=False
            self.assertRaises(Locked,c.exchange,"chat.save",CHAT)
        self.assertEqual(self.store.status()["sequence"],0)
        self.assertFalse(self.played)


if __name__=="__main__":
    main(verbosity=2)
