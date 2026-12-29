"""Opt-in compatibility probe for the standalone Tracky2 checkout reviewed in R5.

VP3_TRACKY2=/path/to/clean/tracky2 python -B tests/room_tracky2_r7.py
Requires Node 22.13+ and the reviewed GLB. Only synthetic fixtures cross this test
boundary. This is a characterization of the standalone components, not a bridge,
browser storage test or permission to export private rooms.
"""
import json
import os
from pathlib import Path
import subprocess
import unittest

from room_layout_r7 import asset_file, studio_layout

HEAD = "b95981036f2e09c917ea702273632aae6d81bc83"
PROBE = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {runInNewContext} from 'node:vm';
import {createAgentRoom} from './agent-mode.js';
import {AGENT_HISTORY_KEY} from './src/agent-conversation.js';
import {buildRecallProjection,searchRecall} from './src/session-recall-core.js';
import {roomObservation,RoomEventLedger} from './src/room-event-core.js';
import {createSessionIdentity,buildSessionIdentityTimeline,sessionIdentityExport} from './src/session-identity-core.js';
import {changeForResourceServer,planResourceSync} from './src/resource-sync-core.js';
import {normalizeLiveRuntimeSnapshot} from './src/live-certification-core.js';
import {buildFinalCertificationReport} from './src/final-certification-core.js';

let input='';
for await(const chunk of process.stdin) input+=chunk;
const {stage,saved,draft,storedRows}=JSON.parse(input);
const marker='privateStudioCanary84', diag='tracky2-v0151g-live-certification-snapshot';
const clean=value=>assert(!JSON.stringify(value).includes(marker));
const contains=value=>assert(JSON.stringify(value).includes(marker));

// Exercise the actual change/clear handlers and in-memory buffer, with a fresh
// process per restart. Only disposable store contents survive each boot.
const storage=new Map(saved), nodes=new Map();
const node=()=>Object.assign(new EventTarget(),{
  value:'',checked:false,options:[],append(){},replaceChildren(){},closest(){return null}
});
function element(id){if(!nodes.has(id)) nodes.set(id,node());return nodes.get(id)}
globalThis.window=Object.assign(new EventTarget(),{confirm:()=>true});
globalThis.document=Object.assign(new EventTarget(),{
  getElementById:element,querySelector:()=>null,createElement:node,body:node()
});
globalThis.requestAnimationFrame=callback=>callback();
globalThis.fetch=async()=>{throw Error('fixture offline')};
window.localStorage=globalThis.localStorage={
  getItem:key=>storage.get(key)??null,setItem:(key,value)=>storage.set(key,value),
  removeItem:key=>storage.delete(key)
};
const agent=createAgentRoom({participants:()=>[]});
agent.init();
const save=element('agentSaveHistory');
function toggle(enabled){save.checked=enabled;save.dispatchEvent(new Event('change'))}
if(stage==='first'){
  assert(!save.checked);
  toggle(true);
  assert(agent.proactiveSpeak('Synthetic public entry'));
  toggle(false);
  assert(agent.proactiveSpeak('Synthetic buffered entry'));
  assert(storage.get(AGENT_HISTORY_KEY).includes('public entry'));
  assert(!storage.get(AGENT_HISTORY_KEY).includes('buffered entry'));
  assert.equal(agent.getHistory().length,2);
  toggle(true);
  assert(storage.get(AGENT_HISTORY_KEY).includes('buffered entry'));
  toggle(false);
}else{
  assert.equal(JSON.parse(storage.get(diag)).runtimeEpochId,'test');
  if(stage==='clear'){
    assert(save.checked);
    assert.equal(agent.getHistory().length,2);
    element('agentClearHistory').dispatchEvent(new Event('click'));
    assert(storage.has(diag));
  }
  assert(!storage.has(AGENT_HISTORY_KEY));
  assert.equal(agent.getHistory().length,0);
}
const session=createSessionIdentity({id:'fixture'},100);

// The ROOM opt-in and write queue are inline in a non-importable browser entry
// point. Exercise those unchanged blocks at the pinned revision, substituting
// only the surrounding UI, side effects and IndexedDB storage boundary.
const runtime=readFileSync('vertical-motion.js','utf8');
function block(start,end){
  const a=runtime.indexOf(start), b=runtime.indexOf(end,a);
  assert(a>=0 && b>a);
  return runtime.slice(a,b);
}
const durable=new Map(storedRows), ledger=new RoomEventLedger();
const roomToggle=element('roomSaveObservations'), roomClear=element('roomClearObservations');
let clearClick;
roomClear.addEventListener=(event,handler)=>{assert.equal(event,'click');clearClick=handler};
const noop=()=>{};
const status={snapshot:()=>({epochId:'test',draft})};
const room={
  window, document, roomLedger:ledger, roomHistory:[], roomPrivacyEpoch:0,
  roomWrites:Promise.resolve(), state:{mode:'agent'}, storageHealth:{optionalPersistence:true},
  currentRoomIdentity:()=>({id:'public-room'}), roomObservation,
  listRoomObservations:async()=>[...durable.values()],
  saveRoomObservation:async event=>durable.set(event.id,event),
  clearRoomObservations:async()=>durable.clear(), loadSituationalAwareness:noop,
  clearSituationalAwareness:noop, persistSituationalAwareness:noop, refreshRoutineInsights:noop,
  renderRoomObservations:noop, renderRoutineInsights:noop, noteAutonomyCertificationObservation:noop,
  updateUnifiedCognitiveState:noop, updatePrimaryAttention:noop, situationalEventFromRoomEvent:noop,
  updateRoomHandoffFromObservation:noop, updateRoutineDeviation:noop, considerCognitiveObservation:noop,
  normalizeLiveRuntimeSnapshot, conversationOwnershipTracker:status, roomMediaContinuity:status,
  proactiveGovernor:status, providerRecoveryCoordinator:status, restartReconnectCoordinator:status,
  devicePerformanceGovernor:status, renderV015CertificationStatus:noop,
  v0151LongSessionStabilityMonitor:{certify:()=>({snapshot:{}})}
};
runInNewContext([
  block('const LIVE_CERTIFICATION_SNAPSHOT_KEY=', 'function renderAgentBrain('),
  block('function addRoomObservation(', 'function logRoomMessage('),
  block('function persistCurrentRoomSnapshot()', 'function cancelCameraRecovery('),
  block("const roomOptIn=document.getElementById('roomSaveObservations')", 'const hour=new Date().getHours()')
].join('\n'),room);
await new Promise(resolve=>setImmediate(resolve));
function observe(enabled){roomToggle.checked=enabled;roomToggle.dispatchEvent(new Event('change'))}
function record(id){
  return room.addRoomObservation(roomObservation({
    id,sessionId:session.id,category:'activity',message:id,roomId:'public-room',draft
  }));
}
if(stage==='first'){
  assert(roomToggle.checked); // Defaults on, independent of AGENT history.
  record('queued');
  observe(false);
  await room.roomWrites;
  assert.equal(durable.size,0); // A pending write lost its epoch.
  assert(!save.checked && !roomToggle.checked);
  room.publishLiveCertificationSnapshot();
  assert.equal(JSON.parse(storage.get(diag)).runtimeEpochId,'test');
  record('while-off');
  assert.equal(ledger.entries().length,2);
  observe(true);
  await room.roomWrites;
  assert(durable.has('queued') && durable.has('while-off'));
}else if(stage==='clear'){
  assert.equal(ledger.entries().length,2);
  record('pending-delete');
  await clearClick();
  assert.equal(durable.size,0);
  assert(storage.has(diag));
}else{
  assert.equal(ledger.entries().length,0);
  observe(false);
  observe(true);
  await room.roomWrites;
  assert.equal(durable.size,0);
}
clean([...durable]);

function outputs(label){
  const event=roomObservation({id:'event',at:110,sessionId:session.id,
    category:'activity',message:label,roomId:label,draft});
  assert(event);
  const data={session,agentHistory:agent.getHistory(),roomEvents:[event],draft};
  const recall=buildRecallProjection(data);
  const exported=sessionIdentityExport(buildSessionIdentityTimeline(data),session);
  const local={id:'local-room',roomName:label,draft};
  const plan=planResourceSync({type:'scene',local});
  const change=changeForResourceServer(plan.action,{type:'scene',local,changeId:'fixture'});
  const snapshot=normalizeLiveRuntimeSnapshot({mediaIdentity:label,draft});
  const report=buildFinalCertificationReport({notes:label,draft});
  return [searchRecall(recall,label),exported,change,snapshot,report];
}
const normal=outputs('publicStudio');
assert(normal[0].length && normal[1].itemCount && normal[2].operation==='upsert');
clean([normal,agent.getHistory(),[...storage]]);
// Positive controls. A future bridge copying a label into recognized fields
// would expose it. Never publish the intentionally tainted results.
for(const surface of outputs(marker)) contains(surface);
process.stdout.write(JSON.stringify([[...storage],[...durable]]));
"""


@unittest.skipUnless(os.getenv("VP3_TRACKY2"), "Set VP3_TRACKY2 for the standalone component probe")
class Tracky2Isolation(unittest.TestCase):
    def test_history_restart_recall_export_and_diagnostic_controls(self):
        checkout = Path(os.environ["VP3_TRACKY2"]).resolve()
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=checkout, text=True).strip()
        self.assertEqual(git("rev-parse", "HEAD"), HEAD)
        self.assertEqual(git("status", "--porcelain"), "")
        draft = dict(notes={"monitorRight": "privateStudioCanary84"},
                     layout=studio_layout(asset_file().read_bytes(), shift_um=200_000))
        saved, rows = [], []
        for stage in ("first", "clear", "restart"):
            data = dict(stage=stage, saved=saved, storedRows=rows, draft=None if stage == "restart" else draft)
            saved, rows = json.loads(subprocess.check_output(
                ["node", "--permission", "--allow-fs-read=.", "--input-type=module", "-e", PROBE],
                cwd=checkout, input=json.dumps(data), text=True, timeout=30))
        self.assertEqual(git("status", "--porcelain"), "")


if __name__ == "__main__":
    unittest.main()
