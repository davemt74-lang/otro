"""Background, account-bound workspace replicas. Native data remains authoritative.

A replica is readable offline; it never becomes an execution queue or a second
schedule runner. Network traffic and optional errors cannot block bridge polling.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import tempfile
import re
import threading
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit
from typing import Any

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .workspace_sync_fields_r7 import CLOUD_FIELDS, HOME_FIELDS, KNOWLEDGE_KINDS, NESTED_FIELDS

from ..config import settings as app_settings
from ..database import db
from .https_bridge_session import SESSION_LOCK, load_https_session
from .remote_identity import load_or_create_remote_identity

CONTRACT = 'vp3.workspace-sync.v1'
PUSH_FORMAT = 'vp3.workspace-sealed.v2'
CHUNK_BYTES = 65536
ASSET_CHUNK_BYTES = 1048576
MAX_BYTES = 64 * 1024 * 1024
DATASETS = ('profile','contacts','crm','knowledge','transcriptions','calendar','schedules','meetings',
            'products','orders','agents','chats','notifications','music','workspace_other','artist_workspace')
OUTBOUND = ('contacts','knowledge','transcriptions','calendar','schedules','meetings','agents','chats','notifications')
_SECRET = re.compile(r'password|secret|token|credential|ciphertext|api_key|private_key|authorization|cookie|session_key|invite_key|download_key|encrypted|_enc$|bearer|signed_url|jwt|nonce|embedding|descriptor|voice_signature|raw_audio|face_samples', re.I)
_STOP = threading.Event()
_WAKE = threading.Event()
_THREAD: threading.Thread | None = None
_RUN_LOCK = threading.Lock()
_LIFECYCLE_LOCK = threading.Lock()
_ASSET_VERIFIED: dict[str,tuple[int,int]] = {}


class WorkspaceSyncError(RuntimeError):
    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def settings() -> dict:
    with db() as connection:
        row = connection.execute('SELECT * FROM workspace_sync_settings WHERE id=1').fetchone()
    value = dict(row)
    value['enabled'] = bool(value['enabled'])
    return value


def set_enabled(enabled: bool) -> dict:
    # The same lock orders opt-out against a final replica commit/upload.
    with SESSION_LOCK, db() as connection:
        connection.execute('UPDATE workspace_sync_settings SET enabled=?,updated_at=? WHERE id=1',(int(enabled),now()))
    _WAKE.set()
    return status()


def status() -> dict:
    from . import workspace_actions
    state = settings()
    with db() as connection:
        rows = connection.execute('SELECT dataset,record_count,synced_at FROM workspace_sync_snapshots WHERE peer_id=? ORDER BY dataset',(state['peer_id'],)).fetchall()
        deliveries = connection.execute('SELECT dataset,synced_at FROM workspace_sync_delivery WHERE peer_id=?',(state['peer_id'],)).fetchall()
    session = load_https_session()
    paired = session is not None
    verified = bool(session and state['session_hash']==hashlib.sha256(session['session_token'].encode()).hexdigest())
    return {'contract':CONTRACT,'enabled':state['enabled'],'paired':paired,
            'state':'paused' if not state['enabled'] else ('not_paired' if not paired else ('retrying' if state['last_error'] else ('synced' if verified and state['last_success_at'] else 'waiting'))),
            'last_attempt_at':state['last_attempt_at'],'last_success_at':state['last_success_at'] if verified else None,
            'last_error':state['last_error'],'cloud_datasets':[dict(row) for row in rows] if verified else [],
            'homeserver_datasets':[dict(row) for row in deliveries] if verified else [],
            'supported_datasets':list(DATASETS),'source_authority_preserved':True,'copied_schedules_execute':False,
            'edits':workspace_actions.status()}


def _safe(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for key, child in value.items():
            if _SECRET.search(str(key)) or key in ('source_path','root_path','device_path','stored_name'):
                continue
            if isinstance(child, str) and (str(key).endswith('_json') or key=='metadata'):
                try:
                    decoded = json.loads(child)
                    if isinstance(decoded, (dict,list)):
                        child = json.dumps(_safe(decoded),ensure_ascii=False,separators=(',',':'))
                except (ValueError, TypeError):
                    pass
            out[key] = _safe(child)
        return out
    if isinstance(value, list):
        return [_safe(child) for child in value]
    return value


def _authority() -> dict:
    from . import app_scopes, knowledge_collections
    with db() as connection:
        row=connection.execute("SELECT id FROM paired_apps WHERE app_key='vp3' AND status='active'").fetchone()
        if row is None:
            return {'active':False,'permissions':[],'scope':{}}
        permissions=connection.execute('SELECT permission FROM app_permissions WHERE paired_app_id=? AND allowed=1 ORDER BY permission',(row['id'],)).fetchall()
    return {'active':True,'permissions':[item['permission'] for item in permissions],'scope':app_scopes.get_scope(row['id']),'app_id':row['id'],'collection_scope':knowledge_collections.app_collection_scope(row['id'])}


def _authority_hash() -> str:
    return hashlib.sha256(json.dumps(_authority(),sort_keys=True,separators=(',',':')).encode()).hexdigest()


def _public_predicate(connection, table: str) -> str:
    columns={row['name'] for row in connection.execute(f'PRAGMA table_info({table})')}
    filters=[f'COALESCE({key},0)=0' for key in ('is_private','local_only','home_only','transient_context') if key in columns]
    filters.extend(f'{key}=1' for key in ('cloud_share','cloud_allowed') if key in columns)
    if 'storage_destination' in columns:
        filters.append("storage_destination='cloud'")
    return ' AND '.join(filters) or '1=1'


def _project_home(dataset: str, table: str, data: dict) -> dict:
    result={}
    for key in HOME_FIELDS[dataset][table]:
        if key not in data:
            continue
        value=data[key]
        if key=='action_json':
            # The existing feed projection needs a bounded public activity digest.
            if data.get('source_key')!='vp3.feed' or not isinstance(value,str):
                continue
            try:
                action=json.loads(value)
            except ValueError:
                continue
            if not isinstance(action,dict) or action.get('app_key')!='vp3.feed' or not re.fullmatch('[a-f0-9]{64}',str(action.get('receipt'))):
                continue
            value=json.dumps({k:action[k] for k in NESTED_FIELDS[key] if k in action and isinstance(action[k],(str,bool))},ensure_ascii=False,separators=(',',':'))
        elif key in NESTED_FIELDS:
            if not isinstance(value,list):
                continue
            value=[{k:row[k] for k in NESTED_FIELDS[key] if k in row and isinstance(row[k],(str,int,float,bool,type(None)))}
                   for row in value if isinstance(row,dict)]
        elif not isinstance(value,(str,int,float,bool,type(None))):
            continue
        result[key]=value
    return result


def _shared_transcripts(connection):
    # Text and timing only. Never load speaker labels, correction history, evidence or biometrics.
    predicate=_public_predicate(connection,'local_transcription_sessions')
    rows=connection.execute("SELECT id,title,status,started_at,ended_at,segment_count FROM local_transcription_sessions "
                            f"WHERE cloud_share=1 AND status='completed' AND {predicate} ORDER BY id")
    for row in rows:
        segments=connection.execute('SELECT s.id,s.text,s.started_ms,a.ended_ms,s.created_at FROM local_transcription_segments s '
                                    'LEFT JOIN local_transcription_segment_attribution a ON a.segment_id=s.id '
                                    'WHERE s.session_id=? ORDER BY s.rowid',(row['id'],))
        yield {**row,'cloud_shared':True,'segments':[dict(segment) for segment in segments]}


def _home_records(connection,dataset,authority):
    if dataset not in HOME_FIELDS:
        return
    if dataset=='transcriptions':
        for payload in _shared_transcripts(connection):
            yield 'local_transcription_sessions',payload['id'],payload
        return
    if dataset in ('chats','meetings'):
        shared="source_app_key='owner' AND NOT EXISTS(SELECT 1 FROM conversation_context_settings c WHERE c.conversation_id=conversations.id AND c.cloud_allowed<>1)"
        shared+=' AND '+_public_predicate(connection,'conversations')
        owners=f"SELECT id FROM conversations WHERE {shared}"
        if dataset=='meetings':
            # json_extract projects only the approved fields. A private conversation also hides its derived card.
            def card_column(name):
                allowed="('array')" if name in NESTED_FIELDS else "('text','integer','real')"
                return (f"CASE WHEN json_type(metadata_json,'$.{name}') IN {allowed} "
                        f"THEN json_extract(metadata_json,'$.{name}') END AS {name}")
            fields=','.join(card_column(k) for k in HOME_FIELDS['meetings']['meeting_cards'] if k!='created_at')
            predicate=_public_predicate(connection,'conversation_messages')
            query=(f"SELECT id,created_at,{fields} FROM conversation_messages WHERE source_app_key='owner' "
                   f"AND conversation_id IN ({owners}) AND model='vp3-meeting-intelligence' AND json_valid(metadata_json) AND {predicate}")
            for row in connection.execute(query):
                card=dict(row)
                if card.get('card_type')!='meeting':
                    continue
                for key in NESTED_FIELDS.keys() & card.keys():
                    if isinstance(card[key],str):
                        try:
                            card[key]=json.loads(card[key])
                        except ValueError:
                            card.pop(key)
                yield 'meeting_cards',row['id'],card
            return
        owners+= " AND NOT EXISTS (SELECT 1 FROM conversation_messages m WHERE m.conversation_id=conversations.id AND m.model='vp3-meeting-intelligence')"
    from . import knowledge_collection_policy
    allowed_items=set()
    allowed_collections=set()
    for table,fields in HOME_FIELDS[dataset].items():
        # The pre-existing project acknowledgments are computed below, never discovered as SQL sources.
        if table in ('browser_capture_receipts_r5','knowledge_action_receipts_r8','knowledge_refresh_receipts_r7'):
            continue
        columns={row['name'] for row in connection.execute(f'PRAGMA table_info({table})')}
        if not columns:
            continue
        selected=','.join(
            "CASE WHEN source_key='vp3.feed' THEN action_json END AS action_json" if name=='action_json' else name
            for name in fields if name in columns)
        predicate=_public_predicate(connection,table)
        if table=='conversations':
            predicate+=f' AND id IN ({owners})'
        if table=='conversation_messages':
            predicate+=f" AND conversation_id IN ({owners}) AND source_app_key='owner' AND role IN ('user','assistant')"
        if table=='knowledge_items':
            predicate+=f' AND kind IN {KNOWLEDGE_KINDS}'
            # Authorize by identifier before selecting any title or document content.
            candidates=[dict(row) for row in connection.execute(f'SELECT id,kind FROM knowledge_items WHERE {predicate}')]
            allowed_items={item['id'] for item in knowledge_collection_policy.filter_items_for_app(authority['app_id'],candidates)}
            if not allowed_items:
                continue
            predicate+=' AND id IN ('+','.join(str(int(i)) for i in allowed_items)+')'
        if table=='knowledge_collections':
            keys=knowledge_collection_policy.allowed_collection_keys(authority['app_id'])
            allowed_collections={row['id'] for row in connection.execute(f'SELECT id,collection_key FROM knowledge_collections WHERE {predicate}')
                                 if keys is None or row['collection_key'] in keys}
            if not allowed_collections:
                continue
            predicate+=' AND id IN ('+','.join(str(int(i)) for i in allowed_collections)+')'
        for row in connection.execute(f'SELECT {selected} FROM {table} WHERE {predicate}'):
            if table=='knowledge_collection_items' and (row['knowledge_item_id'] not in allowed_items or row['collection_id'] not in allowed_collections):
                continue
            data=dict(row)
            yield table,data.get('id'),data


def local_snapshot(dataset: str) -> dict:
    authority=_authority()
    fingerprint=hashlib.sha256(json.dumps(authority,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    required={'contacts':{'contacts.read'},'knowledge':{'knowledge.search'},'transcriptions':{'knowledge.search'},'calendar':{'events.read','tasks.read'},'schedules':{'awareness.read'},'meetings':{'knowledge.search'},'agents':{'memory.read'},'chats':{'agent.chat'},'notifications':{'notifications.read'}}
    allowed=authority['active'] and authority['scope'].get('cloud_allowed',False) and required.get(dataset,set()).issubset(set(authority['permissions']))
    if dataset in ('transcriptions','meetings'):
        from . import app_scopes
        allowed=allowed and app_scopes.knowledge_kind_allowed(authority['scope'],'transcript' if dataset=='transcriptions' else 'meeting')
    records=[]
    if allowed and settings()['enabled']:
        with db() as connection:
            connection.execute('BEGIN')
            for table,source_id,row in _home_records(connection,dataset,authority):
                data=_project_home(dataset,table,row)
                if source_id is None:
                    source_id=hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()
                records.append({'table':table,'source_id':str(source_id),'data':data})
        if dataset=='chats':
            from . import project_knowledge_r5,project_knowledge_r7,knowledge_actions_r8
            for source,table in ((project_knowledge_r5,'browser_capture_receipts_r5'),
                                 (project_knowledge_r7,'knowledge_refresh_receipts_r7'),
                                 (knowledge_actions_r8,'knowledge_action_receipts_r8')):
                for receipt in source.receipts():
                    data=_project_home(dataset,table,receipt['data'])
                    records.append({'table':table,'source_id':receipt['source_id'],'data':data})
    records.sort(key=lambda row:(row['table'],row['source_id']))
    body=json.dumps({'contract':CONTRACT,'source':'homeserver','dataset':dataset,'records':records},ensure_ascii=False,sort_keys=True,separators=(',',':')).encode('utf-8')
    if len(body)>MAX_BYTES:
        raise WorkspaceSyncError('Workspace dataset exceeds transfer capacity; previous copy preserved.')
    return {'body':body,'revision':hashlib.sha256(body).hexdigest(),'record_count':len(records),'byte_count':len(body),'authority_fingerprint':fingerprint}


def _unique_object(pairs):
    result={}
    for key,value in pairs:
        if key in result:
            raise WorkspaceSyncError('Duplicate workspace property.')
        result[key]=value
    return result


def _check_json_field(table, key, value):
    if value is None:
        return
    try:
        nested=json.loads(value,object_pairs_hook=_unique_object)
    except (TypeError,ValueError) as exc:
        raise WorkspaceSyncError('Invalid workspace property.') from exc
    if key=='tags_json' and isinstance(nested,list) and len(nested)<=20 and all(isinstance(tag,str) and len(tag)<=40 for tag in nested):
        return
    if key=='metadata_json' and isinstance(nested,dict):
        if table=='agent_memory_items' and nested in ({},{'source_kind':'knowledge_action_r8'}):
            return
        options=nested.get('options',{})
        if table=='agent_commerce_products_v800' and nested.keys()<={'sku','options'} and isinstance(nested.get('sku',''),str) and isinstance(options,dict) and options.keys()<={'color'} and isinstance(options.get('color',''),str):
            return
    raise WorkspaceSyncError('Unapproved workspace metadata.')


def _validate_snapshot(raw: bytes, dataset: str, revision: str) -> dict:
    if dataset not in CLOUD_FIELDS or len(raw)>MAX_BYTES or hashlib.sha256(raw).hexdigest()!=revision:
        raise WorkspaceSyncError('Workspace checksum mismatch; previous copy preserved.')
    try:
        data=json.loads(raw,object_pairs_hook=_unique_object)
    except (ValueError,UnicodeDecodeError) as exc:
        raise WorkspaceSyncError('Invalid workspace document.') from exc
    envelope={'contract','source','dataset','projection_version','records','available_tables','unavailable_tables','files'}
    if (not isinstance(data,dict) or data.keys()-envelope or data.get('contract')!=CONTRACT or data.get('source')!='cloud'
            or data.get('dataset')!=dataset or not isinstance(data.get('records'),list) or data.get('projection_version',1) not in (1,2)):
        raise WorkspaceSyncError('Invalid workspace snapshot.')
    tables=CLOUD_FIELDS[dataset]
    for field in ('available_tables','unavailable_tables'):
        if not isinstance(data.get(field,[]),list) or any(not isinstance(t,str) or t not in tables for t in data.get(field,[])):
            raise WorkspaceSyncError('Unapproved workspace source.')
    seen={}
    for row in data['records']:
        if (not isinstance(row,dict) or row.keys()-{'table','source_id','data','record_revision'} or not isinstance(row.get('table'),str)
                or row['table'] not in tables or not isinstance(row.get('source_id'),str) or not re.fullmatch(r'[a-zA-Z0-9._:-]{1,190}',row['source_id'])
                or not isinstance(row.get('data'),dict) or row['data'].keys()-set(tables[row['table']])
                or ('record_revision' in row and not re.fullmatch('[0-9a-f]{64}',str(row['record_revision'])))):
            raise WorkspaceSyncError('Unapproved workspace record.')
        key=row['table']+':'+row['source_id']
        if key in seen:
            raise WorkspaceSyncError('Duplicate workspace record.')
        seen[key]=row
        for name,value in row['data'].items():
            if isinstance(value,(list,dict)) or (name.endswith('_path') and re.search(r'\.vp3(?:$|[?#])',str(value),re.I)):
                raise WorkspaceSyncError('Invalid workspace field.')
            if name.endswith('_json'):
                _check_json_field(row['table'],name,value)
        if row['table']=='knowledge_items' and str(row['data'].get('file_type','')).lower() in ('coding_canvas','private_transcript','face','grant','receipt','vp3'):
            raise WorkspaceSyncError('Unsupported knowledge source.')
    if not isinstance(data.get('files',[]),list):
        raise WorkspaceSyncError('Invalid attachment manifest.')
    for asset in data.get('files',[]):
        fields={'asset_id','record_key','field','name','path','sha256','size_bytes','modified_at'}
        if (not isinstance(asset,dict) or asset.keys()-fields or any(isinstance(v,(list,dict)) for v in asset.values())
                or asset.get('record_key') not in seen or not isinstance(asset.get('name'),str)
                or re.search(r'\.vp3(?:$|[?#])',asset['name'],re.I) or not isinstance(asset.get('field'),str)
                or not re.fullmatch('[0-9a-f]{64}',str(asset.get('asset_id'))) or not re.fullmatch('[0-9a-f]{64}',str(asset.get('sha256')))
                or type(asset.get('size_bytes')) is not int or not 0<=asset['size_bytes']<=4*1024**3):
            raise WorkspaceSyncError('Invalid workspace file.')
        row=seen[asset['record_key']]
        field=asset['field']
        if (field not in tables[row['table']] or not field.endswith('_path')
                or ('path' in asset and asset['path']!=row['data'].get(field))
                or (data.get('projection_version')==2 and (not row['data'].get(field)
                    or asset['asset_id']!=hashlib.sha256((asset['record_key']+':'+field).encode()).hexdigest()))):
            raise WorkspaceSyncError('Unapproved workspace attachment.')
    return data


def apply_snapshot(peer_id: str, dataset: str, raw: bytes, revision: str, *, expected_revision: str | None=None) -> None:
    if dataset not in DATASETS:
        raise WorkspaceSyncError('Unknown workspace dataset.')
    data=_validate_snapshot(raw,dataset,revision)
    with db() as connection:
        connection.execute('BEGIN IMMEDIATE')
        if expected_revision is not None:
            before=connection.execute('SELECT revision FROM workspace_sync_snapshots WHERE peer_id=? AND dataset=?',(peer_id,dataset)).fetchone()
            if (before['revision'] if before else '')!=expected_revision:
                raise WorkspaceSyncError('Workspace replica changed during download.',409)
        connection.execute('INSERT INTO workspace_sync_snapshots(peer_id,dataset,revision,body_json,record_count,synced_at) VALUES(?,?,?,?,?,?) '
                           'ON CONFLICT(peer_id,dataset) DO UPDATE SET revision=excluded.revision,body_json=excluded.body_json,record_count=excluded.record_count,synced_at=excluded.synced_at',
                           (peer_id,dataset,revision,raw.decode('utf-8'),len(data['records']),now()))


def asset_dir() -> Path:
    return app_settings.data_dir / 'workspace-assets'


def _download_assets(client: httpx.Client, session: dict, dataset: str, raw: bytes, revision: str) -> None:
    payload=_validate_snapshot(raw,dataset,revision)
    files=payload.get('files',[])
    if not isinstance(files,list):
        raise WorkspaceSyncError('Invalid attachment manifest.')
    directory=asset_dir();directory.mkdir(parents=True,exist_ok=True)
    for asset in files:
        if not isinstance(asset,dict) or not isinstance(asset.get('sha256'),str) or not re.fullmatch('[a-f0-9]{64}',asset['sha256']) or not isinstance(asset.get('asset_id'),str) or not re.fullmatch('[a-f0-9]{64}',asset['asset_id']) or type(asset.get('size_bytes')) is not int or not 0<=asset['size_bytes']<=4*1024**3:
            raise WorkspaceSyncError('Invalid attachment identity.')
        target=directory / asset['sha256']
        size=asset['size_bytes']
        if target.is_file() and target.stat().st_size==size:
            stat=target.stat();identity=(stat.st_size,stat.st_mtime_ns)
            if _ASSET_VERIFIED.get(asset['sha256'])==identity:
                continue
            with target.open('rb') as handle:
                if hashlib.file_digest(handle,'sha256').hexdigest()==asset['sha256']:
                    _ASSET_VERIFIED[asset['sha256']]=identity
                    continue
        descriptor,staged=tempfile.mkstemp(prefix='transfer-',dir=directory)
        digest=hashlib.sha256()
        try:
            with os.fdopen(descriptor,'wb') as handle:
                for offset in range(0,size,ASSET_CHUNK_BYTES) if size else [0]:
                    result=_request(client,session,{'action':'asset','dataset':dataset,'revision':revision,'asset_id':asset['asset_id'],'offset':offset})
                    if result.get('asset_id')!=asset['asset_id'] or result.get('sha256')!=asset['sha256'] or result.get('revision')!=revision or result.get('offset')!=offset or result.get('total_bytes')!=size:
                        raise WorkspaceSyncError('Attachment transfer identity changed.')
                    try:chunk=base64.b64decode(result['chunk'],validate=True)
                    except (ValueError,TypeError,KeyError) as exc:raise WorkspaceSyncError('Invalid attachment chunk.') from exc
                    if len(chunk)!=min(ASSET_CHUNK_BYTES,size-offset):
                        raise WorkspaceSyncError('Attachment chunk size mismatch.')
                    handle.write(chunk);digest.update(chunk)
                handle.flush();os.fsync(handle.fileno())
            if digest.hexdigest()!=asset['sha256']:
                raise WorkspaceSyncError('Attachment checksum mismatch; previous file preserved.')
            with SESSION_LOCK:
                if not _binding_active(session):
                    raise WorkspaceSyncError('Pairing changed before attachment commit.')
                os.replace(staged,target)
                stat=target.stat();_ASSET_VERIFIED[asset['sha256']]=(stat.st_size,stat.st_mtime_ns)
        finally:
            Path(staged).unlink(missing_ok=True)


def asset(sha256: str) -> tuple[Path,str]:
    if not re.fullmatch('[a-f0-9]{64}',sha256):
        raise WorkspaceSyncError('Invalid attachment identity.')
    state=settings();session=load_https_session()
    authority=_authority()
    if not session or not authority['active'] or not authority['scope'].get('cloud_allowed',False) or state['session_hash']!=hashlib.sha256(session['session_token'].encode()).hexdigest():
        raise WorkspaceSyncError('Attachment unavailable for the current pairing.')
    with db() as connection:
        rows=connection.execute('SELECT body_json,revision,dataset FROM workspace_sync_snapshots WHERE peer_id=?',(state['peer_id'],)).fetchall()
    for row in rows:
        for item in _validate_snapshot(row['body_json'].encode(),row['dataset'],row['revision']).get('files',[]):
            if item.get('sha256')==sha256:
                path=asset_dir()/sha256
                if path.is_file():
                    return path,Path(item.get('name') or 'attachment').name
    raise WorkspaceSyncError('Attachment unavailable.')


def _prune_assets(peer: str) -> None:
    referenced=set()
    with db() as connection:
        rows=connection.execute('SELECT body_json,revision,dataset FROM workspace_sync_snapshots WHERE peer_id=?',(peer,)).fetchall()
    for row in rows:
        referenced.update(asset['sha256'] for asset in _validate_snapshot(row['body_json'].encode(),row['dataset'],row['revision']).get('files',[]))
    directory=asset_dir()
    if directory.is_dir():
        for path in directory.iterdir():
            if path.is_file() and re.fullmatch('[a-f0-9]{64}',path.name) and path.name not in referenced:
                path.unlink(missing_ok=True);_ASSET_VERIFIED.pop(path.name,None)


def _binding_active(session: dict) -> bool:
    authority=_authority()
    return not _STOP.is_set() and settings()['enabled'] and load_https_session()==session and authority['active'] and authority['scope'].get('cloud_allowed',False)


def _request(client: httpx.Client, session: dict, body: dict) -> dict:
    if not _binding_active(session):
        raise WorkspaceSyncError('Workspace connection changed; retry with the current pairing.')
    url=urljoin(session['endpoint'],'homeserver-workspace-sync-v1.php')
    # Derive from the already validated relay directory; never accept a remote URL override.
    a,b=urlsplit(session['endpoint']),urlsplit(url)
    if (a.scheme,a.netloc)!=(b.scheme,b.netloc):
        raise WorkspaceSyncError('Workspace endpoint is invalid.')
    device=load_or_create_remote_identity()['device_id']
    response=client.post(url,json=body,headers={'Authorization':'Bearer '+session['session_token'],
      'X-VP3-HOMESERVER-SESSION':session['session_token'],'X-HomeServer-Device':device})
    if response.status_code==404:
        raise WorkspaceSyncError('Update VP3 Cloud to enable workspace sync.')
    if not response.is_success:
        raise WorkspaceSyncError(f'Workspace sync unavailable ({response.status_code}); previous copy preserved.',response.status_code)
    if len(response.content)>1500000:
        raise WorkspaceSyncError('Workspace response exceeds transfer limits.',503)
    data=response.json()
    if not isinstance(data,dict) or data.get('ok') is not True or data.get('contract')!=CONTRACT:
        raise WorkspaceSyncError('Invalid workspace sync response.',503)
    return data


def _pending_peer(peer):
    # Existing transport ledger, separate from confirmed deliveries. Real peer
    # IDs always start with the endpoint URL scheme. Keep the schema restorable.
    return 'pending-v2|'+peer


def _push(client, session, dataset, snapshot, catalog, peer):
    expected=next((row['revision'] for row in catalog.get('homeserver',[]) if isinstance(row,dict) and row.get('dataset')==dataset),'')
    if expected==snapshot['revision']:
        return
    if not isinstance(expected,str) or (expected and not re.fullmatch('[a-f0-9]{64}',expected)):
        raise WorkspaceSyncError('Invalid Cloud revision.')
    with db() as connection:
        known={row['revision'] for row in connection.execute(
            'SELECT revision FROM workspace_sync_delivery WHERE peer_id IN (?,?) AND dataset=?',
            (peer,_pending_peer(peer),dataset))}
    if expected and expected not in known and (known or catalog.get('push_format')):
        raise WorkspaceSyncError('Cloud replica changed independently. Previous copies preserved.',409)
    payload=snapshot['body']
    manifest={'action':'push','dataset':dataset,'revision':snapshot['revision'],'total_bytes':len(payload),'expected_revision':expected}
    seal=None
    if catalog.get('push_format')==PUSH_FORMAT:
        manifest['push_format']=PUSH_FORMAT
        key=os.urandom(32)
        nonce=os.urandom(12)
        aad='|'.join((PUSH_FORMAT,catalog['account_id'],dataset,expected,snapshot['revision'],str(len(payload)))).encode()
        encrypted=AESGCM(key).encrypt(nonce,payload,aad)
        payload=encrypted[:-16]
        seal=base64.b64encode(key+nonce+encrypted[-16:]).decode('ascii')
    elif catalog.get('push_format') or len(payload)>CHUNK_BYTES:
        raise WorkspaceSyncError('Update Cloud for protected multipart workspace sync. Previous copy preserved.',409)
    for offset in range(0,len(payload),CHUNK_BYTES):
        if snapshot['authority_fingerprint']!=_authority_hash():
            raise WorkspaceSyncError('Workspace permissions changed; restarting synchronization.')
        packet={**manifest,'offset':offset,'chunk':base64.b64encode(payload[offset:offset+CHUNK_BYTES]).decode('ascii')}
        if offset+CHUNK_BYTES>=len(payload):
            # Recheck the exact shared set after any interruption or sharing change,
            # including a revoked transcript or a changed conversation setting.
            if local_snapshot(dataset)['revision']!=snapshot['revision']:
                raise WorkspaceSyncError('Workspace content changed during upload. Retrying.')
            if seal:
                packet['seal']=seal
            # If Cloud commits but the network loses its reply, the next catalog
            # can prove it acknowledged our upload even if local content changed.
            with SESSION_LOCK:
                if not _binding_active(session):
                    raise WorkspaceSyncError('Workspace connection changed before delivery.')
                with db() as connection:
                    connection.execute('INSERT OR REPLACE INTO workspace_sync_delivery(peer_id,dataset,revision,synced_at) VALUES(?,?,?,?)',
                                       (_pending_peer(peer),dataset,snapshot['revision'],now()))
        result=_request(client,session,packet)
        if result.get('revision')!=snapshot['revision']:
            raise WorkspaceSyncError('Workspace receipt identity mismatch.')
    if result.get('committed') is not True:
        raise WorkspaceSyncError('Cloud has not acknowledged the complete workspace dataset.')


def sync_once(client: httpx.Client | None = None) -> dict:
    if not _RUN_LOCK.acquire(blocking=False):
        return {'busy':True}
    own_client=client is None
    try:
        session=load_https_session()
        if not session or not settings()['enabled']:
            return {'skipped':True}
        with db() as connection:
            connection.execute('UPDATE workspace_sync_settings SET last_attempt_at=? WHERE id=1',(now(),))
        if client is None:
            client=httpx.Client(timeout=12.0,follow_redirects=False)
        catalog=_request(client,session,{'action':'catalog'})
        account=catalog.get('account_id')
        if not isinstance(account,str) or not re.fullmatch(r'[1-9][0-9]{0,19}',account) or catalog.get('datasets')!=list(DATASETS):
            raise WorkspaceSyncError('Cloud workspace catalog is incompatible.')
        origin=urlsplit(session['endpoint'])
        peer=f'{origin.scheme}://{origin.netloc}|{account}'
        with SESSION_LOCK:
            if not _binding_active(session):
                raise WorkspaceSyncError('Workspace pairing changed.')
            with db() as connection:
                state=settings()
                if state['peer_id']!=peer:
                    # New account never sees the previous account's offline workspace.
                    connection.execute('DELETE FROM workspace_sync_snapshots')
                    connection.execute('DELETE FROM workspace_sync_delivery')
                    connection.execute('UPDATE workspace_sync_settings SET peer_id=?,last_success_at=NULL WHERE id=1',(peer,))
                connection.execute('UPDATE workspace_sync_settings SET session_hash=? WHERE id=1',(hashlib.sha256(session['session_token'].encode()).hexdigest(),))
        from . import workspace_actions
        workspace_actions.deliver(client,session)
        from . import participant_memory_sync
        participant_memory_sync.deliver(client,session,peer)
        for dataset in DATASETS:
            manifest=_request(client,session,{'action':'prepare','dataset':dataset})
            revision=manifest.get('revision');total=manifest.get('byte_count')
            if not isinstance(revision,str) or not re.fullmatch('[a-f0-9]{64}',revision) or type(total) is not int or not 1<=total<=MAX_BYTES:
                raise WorkspaceSyncError('Invalid workspace manifest.')
            with db() as connection:
                before=connection.execute('SELECT revision,body_json FROM workspace_sync_snapshots WHERE peer_id=? AND dataset=?',(peer,dataset)).fetchone()
            if before is None or before['revision']!=revision:
                raw=bytearray()
                for offset in range(0,total,CHUNK_BYTES):
                    result=_request(client,session,{'action':'pull','dataset':dataset,'revision':revision,'offset':offset})
                    if result.get('revision')!=revision or result.get('offset')!=offset or result.get('total_bytes')!=total:
                        raise WorkspaceSyncError('Workspace transfer identity changed.')
                    try:
                        chunk=base64.b64decode(result['chunk'],validate=True)
                    except (KeyError,ValueError,TypeError) as exc:
                        raise WorkspaceSyncError('Invalid workspace chunk.') from exc
                    if len(chunk)!=min(CHUNK_BYTES,total-offset):
                        raise WorkspaceSyncError('Workspace chunk size mismatch.')
                    raw.extend(chunk)
                with SESSION_LOCK:
                    if not _binding_active(session):
                        raise WorkspaceSyncError('Workspace pairing changed before commit.')
                _download_assets(client,session,dataset,bytes(raw),revision)
                with SESSION_LOCK:
                    if not _binding_active(session):
                        raise WorkspaceSyncError('Pairing changed before dataset commit.')
                    apply_snapshot(peer,dataset,bytes(raw),revision,expected_revision=before['revision'] if before else '')
            else:
                _download_assets(client,session,dataset,before['body_json'].encode('utf-8'),revision)
                with SESSION_LOCK:
                    if not _binding_active(session):
                        raise WorkspaceSyncError('Workspace pairing changed.')
                    with db() as connection:
                        connection.execute('UPDATE workspace_sync_snapshots SET synced_at=? WHERE peer_id=? AND dataset=?',(now(),peer,dataset))
            workspace_actions.reconcile(peer,dataset,json.loads(bytes(raw).decode('utf-8') if before is None or before['revision']!=revision else before['body_json']))
            if dataset in OUTBOUND:
                snapshot=local_snapshot(dataset)
                _push(client,session,dataset,snapshot,catalog,peer)
                with SESSION_LOCK:
                    if not _binding_active(session):
                        raise WorkspaceSyncError('Workspace pairing changed before receipt.')
                    with db() as connection:
                        connection.execute('DELETE FROM workspace_sync_delivery WHERE peer_id=? AND dataset=?',(_pending_peer(peer),dataset))
                        connection.execute('INSERT INTO workspace_sync_delivery(peer_id,dataset,revision,synced_at) VALUES(?,?,?,?) '
                          'ON CONFLICT(peer_id,dataset) DO UPDATE SET revision=excluded.revision,synced_at=excluded.synced_at',(peer,dataset,snapshot['revision'],now()))
        _prune_assets(peer)
        with SESSION_LOCK:
            if not _binding_active(session):
                raise WorkspaceSyncError('Workspace pairing changed before completion.')
            with db() as connection:
                connection.execute("UPDATE workspace_sync_settings SET last_success_at=?,last_error='' WHERE id=1",(now(),))
        return {'ok':True,'dataset_count':len(DATASETS)}
    except Exception as exc:
        # Avoid secret-bearing provider/network exception messages in UI or reports.
        message=str(exc) if isinstance(exc,WorkspaceSyncError) else 'Workspace sync temporarily unavailable; retrying automatically.'
        try:
            with db() as connection:
                connection.execute('UPDATE workspace_sync_settings SET last_error=? WHERE id=1',(message,))
        except Exception:
            pass  # A damaged/unavailable DB must not terminate the independent retry worker.
        return {'ok':False,'error':message}
    finally:
        if own_client and client is not None:
            client.close()
        _RUN_LOCK.release()


def records(dataset: str, query: str='', offset: int=0, limit: int=50, *, detail_key: str='') -> dict:
    if dataset not in DATASETS:
        raise WorkspaceSyncError('Unknown workspace dataset.')
    state=settings()
    session=load_https_session()
    authority=_authority()
    if not session or not authority['active'] or not authority['scope'].get('cloud_allowed',False) or state['session_hash']!=hashlib.sha256(session['session_token'].encode()).hexdigest():
        return {'items':[],'count':0,'dataset':dataset,'source':'cloud','offline':True,'state':'not_paired'}
    with db() as connection:
        row=connection.execute('SELECT body_json,revision,synced_at FROM workspace_sync_snapshots WHERE peer_id=? AND dataset=?',(state['peer_id'],dataset)).fetchone()
    payload=_validate_snapshot(row['body_json'].encode(),dataset,row['revision']) if row else {}
    items=payload.get('records',[])
    files=payload.get('files',[])
    if detail_key:
        items=[item for item in items if item['table']+':'+item['source_id']==detail_key]
    if query:
        items=[item for item in items if query.casefold() in json.dumps(item['data'],ensure_ascii=False).casefold()]
    page=items[max(0,offset):max(0,offset)+max(1,min(limit,100))]
    if not detail_key:
        page=[{'table':item['table'],'source_id':item['source_id'],'title':str(next((item['data'][key] for key in ('title','name','display_name','workspace_name','folder_name','subject','order_number','email') if item['data'].get(key)),item['source_id']))[:240],
               'preview':str(next((item['data'][key] for key in ('description','content_text','content','message','text','summary','notes') if item['data'].get(key)),''))[:300],
               'updated_at':item['data'].get('updated_at') or item['data'].get('created_at')} for item in page]
    selected_keys={item['table']+':'+item['source_id'] for item in page}
    attachments=[{'name':file['name'],'sha256':file['sha256'],'size_bytes':file['size_bytes'],'record_key':file['record_key']} for file in files if file['record_key'] in selected_keys]
    return {'items':page,'attachments':attachments,'count':len(items),'dataset':dataset,
            'source':'cloud','read_only':True,'synced_at':row['synced_at'] if row else None,'offline':True}


def _run() -> None:
    retry=5
    while not _STOP.is_set():
        outcome=sync_once()
        interval=60 if outcome.get('ok') or outcome.get('skipped') else retry
        retry=5 if outcome.get('ok') else min(retry*2,300)
        _WAKE.wait(interval)
        _WAKE.clear()


def start() -> None:
    global _THREAD
    with _LIFECYCLE_LOCK:
        if _THREAD and _THREAD.is_alive():
            return
        _STOP.clear();_WAKE.clear()
        _THREAD=threading.Thread(target=_run,name='homeserver-workspace-sync',daemon=True)
        _THREAD.start()


def stop() -> None:
    _STOP.set();_WAKE.set()
    thread=_THREAD
    if thread and thread is not threading.current_thread():
        thread.join(timeout=2.0)


def wake() -> None:
    _WAKE.set()
