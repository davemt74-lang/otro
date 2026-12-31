"""R7 H2.2 privacy, transfer interruption, stale restore, and ordered catalog regression."""
import base64
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def digest(value):
    return hashlib.sha256(value).hexdigest()


def denied(fn):
    try:
        fn()
    except sync.WorkspaceSyncError:
        return
    raise AssertionError('Unexpected transfer')


with tempfile.TemporaryDirectory(prefix='r7-workspace-') as folder:
    os.environ['HOMESERVER_DATA_DIR'] = folder
    from app.database import db, initialize_database
    from app.services import local_transcription_sessions as transcripts, workspace_sync as sync
    from app.services.https_bridge_session import save_https_session, load_https_session

    initialize_database()
    sentinel = 'PRIVATE_NEVER_TRANSFER_R7'
    token = 'a' * 64
    peer = 'http://127.0.0.1|1'
    save_https_session('http://127.0.0.1/api/homeserver-https-poll-v1300.php', token)
    session = load_https_session()
    assert tuple(sync.CLOUD_FIELDS) == sync.DATASETS
    assert tuple(sync.HOME_FIELDS) == sync.OUTBOUND
    with db() as c:
        app = c.execute("INSERT INTO paired_apps(app_key,name,token_hash,status) VALUES('vp3','Cloud',?,'active')", ('f' * 64,)).lastrowid
        for permission in ('knowledge.search', 'contacts.read', 'events.read', 'tasks.read', 'awareness.read',
                           'memory.read', 'agent.chat', 'notifications.read'):
            c.execute('INSERT INTO app_permissions(paired_app_id,permission,allowed) VALUES(?,?,1)', (app, permission))
        c.execute('UPDATE workspace_sync_settings SET peer_id=?,session_hash=? WHERE id=1', (peer, digest(token.encode())))
        c.execute('CREATE TABLE future_sources(id INTEGER PRIMARY KEY,owner_user_id INTEGER,content TEXT)')
        c.execute('INSERT INTO future_sources VALUES(1,1,?)', (sentinel,))
        c.execute('ALTER TABLE contacts ADD COLUMN future_data TEXT')
        c.execute('ALTER TABLE contacts ADD COLUMN local_only INTEGER DEFAULT 0')
        c.execute("INSERT INTO contacts(display_name,notes,future_data) VALUES('Approved contact','visible',?)", (sentinel,))
        c.execute('INSERT INTO contacts(display_name,local_only) VALUES(?,1)', (sentinel,))
        c.execute("INSERT INTO knowledge_items(title,content,metadata_json) VALUES('Public document','published',?)",
                  (json.dumps({'future': sentinel}),))
        c.execute('INSERT INTO knowledge_items(title,content,metadata_json) VALUES(?,?,?)',
                  (sentinel,'ordinary',json.dumps({'assets':[{'original_name':'dispatch.private'}]})))
        for title, content in (('copy.VP3U.mp3',sentinel), ('private-r7/receipt.dat',sentinel),
                               ('backup%252Evp3b',sentinel), (sentinel,'VP3B_data'),
                               (sentinel,json.dumps({'listenerSecret':sentinel}))):
            c.execute('INSERT INTO knowledge_items(title,content) VALUES(?,?)', (title, content))
        for kind in ('receipt', 'grant', 'transcript', 'face', 'future_kind'):
            c.execute('INSERT INTO knowledge_items(title,kind,content) VALUES(?,?,?)', (sentinel, kind, sentinel))
        for key, title in (('local', sentinel), ('meeting', 'Meeting'), ('visible', 'Public conversation')):
            c.execute("INSERT INTO conversations(id,title,source_app_key) VALUES(?,?,'owner')", (key, title))
        c.execute("INSERT INTO conversation_context_settings(conversation_id,cloud_allowed) VALUES('local',0)")
        for key, role, content, model, metadata in (
            ('local', 'assistant', sentinel, 'regular', {}),
            ('visible', 'assistant', 'shared answer', 'regular', {'new_context': sentinel}),
            ('visible', 'tool', sentinel, 'regular', {}),
            ('meeting', 'assistant', sentinel, 'vp3-meeting-intelligence',
             {'card_type': 'meeting', 'summary': {'private': sentinel}, 'future_field': sentinel,
              'actions': [{'action': 'Approved action', 'private': sentinel}]})
        ):
            c.execute("INSERT INTO conversation_messages(conversation_id,role,content,source_app_key,model,metadata_json) VALUES(?,?,?,'owner',?,?)",
                      (key, role, content, model, json.dumps(metadata)))
    private = transcripts.start(sentinel, cloud_sync=False)['session']['id']
    transcripts.append(private, sentinel, 'f' * 32)
    transcripts.stop(private)
    shared = transcripts.start('Shared')['session']['id']
    for i in range(20):
        transcripts.append(shared, 'Public segment ' + 'x' * 3900, f'{i:032x}')
    segment = transcripts.stop(shared)['session']['segments'][0]['id']
    outgoing = {ds: sync.local_snapshot(ds)['body'] for ds in sync.DATASETS}
    assert sentinel.encode() not in b''.join(outgoing.values())
    assert b'Approved contact' in outgoing['contacts'] and b'published' in outgoing['knowledge']
    assert b'shared answer' in outgoing['chats'] and b'Approved action' in outgoing['meetings']
    assert b'Public segment' in outgoing['transcriptions']
    sync.set_enabled(False)
    assert all(not json.loads(sync.local_snapshot(ds)['body'])['records'] for ds in sync.OUTBOUND)
    sync.set_enabled(True)

    # Correction during transfer revokes sharing before the release key leaves this machine.
    packets = []
    catalog = {'account_id': '1', 'push_format': sync.PUSH_FORMAT, 'homeserver': []}

    # No multipart downgrade to a peer that can only stage raw bytes.
    denied(lambda: sync._push(None, session, 'transcriptions', sync.local_snapshot('transcriptions'),
                              {'account_id': '1', 'homeserver': []}, peer))

    def interrupt(request):
        packet = json.loads(request.content)
        packets.append(packet)
        if len(packets) == 1:
            transcripts.correct_speaker(shared, segment, sentinel)
        assert 'seal' not in packet and b'Public segment' not in base64.b64decode(packet['chunk'])
        return httpx.Response(200, json={'contract': sync.CONTRACT, 'ok': True, 'revision': packet['revision'], 'committed': False})

    with httpx.Client(transport=httpx.MockTransport(interrupt)) as client:
        denied(lambda: sync._push(client, session, 'transcriptions', sync.local_snapshot('transcriptions'), catalog, peer))
    assert packets and not json.loads(sync.local_snapshot('transcriptions')['body'])['records']
    transcripts.share_with_cloud(shared, True)
    shared_body = sync.local_snapshot('transcriptions')['body']
    assert b'Public segment' in shared_body and sentinel.encode() not in shared_body
    assert b'speaker' not in shared_body and b'attribution' not in shared_body

    # Protect a newer Cloud replica from a stale restored client. Recognize our own lost receipt.
    remote = {**catalog, 'homeserver': [{'dataset': 'contacts', 'revision': '9' * 64}]}
    denied(lambda: sync._push(None, session, 'contacts', sync.local_snapshot('contacts'), remote, peer))
    before = sync.local_snapshot('contacts')

    def lose_reply(request):
        raise httpx.ReadTimeout('lost receipt', request=request)

    with httpx.Client(transport=httpx.MockTransport(lose_reply)) as client:
        try:
            sync._push(client, session, 'contacts', before, catalog, peer)
        except httpx.ReadTimeout:
            pass
        else:
            raise AssertionError('Lost reply was reported as confirmed')
    with db() as c:
        c.execute("UPDATE contacts SET notes='changed' WHERE local_only=0")
    remote['homeserver'][0]['revision'] = before['revision']

    def receive(request):
        packet = json.loads(request.content)
        assert packet['expected_revision'] == before['revision']
        return httpx.Response(200, json={'contract': sync.CONTRACT, 'ok': True, 'revision': packet['revision'], 'committed': True})

    with httpx.Client(transport=httpx.MockTransport(receive)) as client:
        sync._push(client, session, 'contacts', sync.local_snapshot('contacts'), remote, peer)

    # No malformed Cloud response populates the content cache, original files or their backup.
    envelope = {'contract': sync.CONTRACT, 'source': 'cloud', 'dataset': 'contacts', 'records': []}
    legacy = json.dumps(envelope).encode()
    sync.apply_snapshot(peer, 'contacts', legacy, digest(legacy))
    for bad in ({'table': 'future', 'data': {'name': sentinel}},
                {'table': 'crm_contacts', 'data': {'future': sentinel}},
                {'table': 'crm_contacts', 'data': {'name': 'copy.VP3U.mp3'}},
                {'table': 'crm_contacts', 'data': {'name': 'private-r7/receipt.dat'}},
                {'table': 'crm_contacts', 'data': {'name': 'VP3B_recovery'}},
                {'table': 'crm_contacts', 'data': {'name': {'nested': sentinel}}},
                {'table': 'crm_contacts', 'data': {}, 'future': sentinel},
                {'table': 'knowledge_items', 'data': {'title': sentinel}}):
        raw = json.dumps({**envelope, 'records': [{**bad, 'source_id': '1'}]}).encode()
        denied(lambda: sync.apply_snapshot(peer, 'contacts', raw, digest(raw)))
        denied(lambda: sync._download_assets(None, session, 'contacts', raw, digest(raw)))
    denied(lambda: sync.apply_snapshot(peer, 'contacts', legacy, digest(legacy), expected_revision='c' * 64))
    assert not sync.asset_dir().exists()
    with db() as c, closing(sqlite3.connect(Path(folder) / 'backup.sqlite')) as backup:
        c.backup(backup)
        for store in (c, backup):
            assert store.execute('SELECT body_json FROM workspace_sync_snapshots').fetchone()[0] == legacy.decode()
            assert sentinel not in str([tuple(row) for row in store.execute('SELECT * FROM workspace_sync_delivery')])
    # Restored and resumed staging files are inspected before trusting their digest.
    local = Path(folder) / 'innocent.wav'
    for value in (b'VP3M', b'VP3B', b'VP3P', b'VP3U', b'VP3L', b'VP3T', b'\x84\x65trust', b'a'*43):
        local.write_bytes(value)
        assert not sync.transfers.verified(local, digest(value), len(value))
    local.write_bytes(b'RIFF')
    assert sync.transfers.verified(local, digest(b'RIFF'), 4)
    print('PASS R7 workspace allowlists, opt-out, nested metadata, correction mid-transfer, stale restore, lost receipt and backup inspection')
