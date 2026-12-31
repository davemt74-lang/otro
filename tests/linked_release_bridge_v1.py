"""Exercise the actual native HTTPS exchange; replace only transport and session edges."""
from __future__ import annotations
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
with tempfile.TemporaryDirectory() as directory:
    os.environ['HOMESERVER_DATA_DIR']=directory
    from app.services import remote_bridge as bridge, linked_release, gnm_jobs_r7
    worker=bridge.RemoteBridgeWorker();sent=[]
    class Response:
        status_code=200
        def json(self):return {'ok':True,'requests':[]}
    class Client:
        def post(self,url,**kwargs):sent.append((url,kwargs));return Response()
    report={'state':'unverified','reason':'build_identity_unavailable','provenance':'paired_device_report','signature_verified':False,'runtime_health_verified':False}
    pending=[{'request_id':'receipt','ok':True}]
    gnm={'gnm_install_r7':{'version':'fixture','verified':{}}}
    with patch.object(gnm_jobs_r7,'capability',return_value=gnm),patch.object(linked_release,'report',return_value=report),patch.object(bridge,'https_session_matches',return_value=True):
        bridge._RELOAD_EVENT.clear()
        worker._receive_https_exchange(Client(),'https://cloud.invalid/poll',{'Authorization':'Bearer fixture-secret'},'fixture-token',{'version':'2.4','linked_release':{'PRIVATE_FAKE':True}},pending)
    body=sent[0][1]['json']
    assert body['capabilities']['gnm_install_r7']==gnm['gnm_install_r7']
    assert body['capabilities']['linked_release']==report,'Only actual runtime identity enters the existing pairing'
    assert body['capabilities']['version']=='2.4' and body['results']==[], 'Native capabilities and acknowledgement semantics are preserved'
    # body[results] intentionally references the existing acknowledgement list:
    # the production method clears it after successful transport validation.
    assert not pending and worker._https_pending_exchange['ok'] is True
    assert 'fixture-secret' not in str(body) and 'fixture-token' not in str(body)
    assert sent[0][1]['headers']['Authorization']=='Bearer fixture-secret'
    assert report['state']=='unverified' and body['capabilities']['linked_release']['runtime_health_verified'] is False
    with patch.object(linked_release,'report') as identity_report,patch.object(bridge,'https_session_matches',return_value=True):
        worker._receive_https_exchange(Client(),'https://cloud.invalid/poll',{'Authorization':'Bearer fixture-secret'},'fixture-token',{},[])
        identity_report.assert_not_called()
    assert sent[-1][1]['json']['capabilities']=={}, 'Failed optional feature projection retains its empty capability contract'
print('LINKED_RELEASE_BRIDGE_V1=PASS 9 checks')
