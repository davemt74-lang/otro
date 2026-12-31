// A disposable host provides local assets and fake capabilities only.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
const {chromium}=createRequire(import.meta.url)(process.env.VP3_PLAYWRIGHT_MODULE||'playwright');
const origin='https://vp3-private.invalid', entry=origin+'/index.html';
const files=new Map(['index.html','client.js','client.css'].map(name=>[name,
  readFileSync(new URL('../private-client-r7/'+name,import.meta.url),'utf8')]));
assert.doesNotMatch(files.get('index.html'),/<script\b|<form\b/i);
assert.doesNotMatch(files.get('client.js'),/\b(fetch|postMessage|localStorage|sessionStorage|indexedDB|XMLHttpRequest|WebSocket|BroadcastChannel|console)\b/);
const browser=await chromium.launch({headless:true,executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH||undefined});
const outside=[],errors=[],logs=[];
const all=['chat.save','chat.read','status.read','alerts.read','alerts.ack','playback.control'];
const message='PRIVATE_CANARY <img src=x onerror=alert(1)>';
try{
 const context=await browser.newContext({viewport:{width:1100,height:860},offline:true});
 let opaque=false;
 await context.route('**/*',route=>{
  const request=route.request(),url=new URL(request.url()),file=url.pathname.slice(1);
  if(![origin,'https://cloud.invalid'].includes(url.origin)||request.method()!=='GET'||!files.has(file)){
   outside.push(request.url());return route.abort();
  }
  const headers={'cache-control':'no-store','access-control-allow-origin':'null','referrer-policy':'no-referrer',
   'permissions-policy':'camera=(), microphone=(), geolocation=(), display-capture=()'};
  if(file==='index.html')headers['content-security-policy']="frame-ancestors 'none'"+(opaque?"; sandbox allow-scripts":"");
  return route.fulfill({headers,body:files.get(file),contentType:file==='index.html'?'text/html':file==='client.js'?'text/javascript':'text/css'});
 });
 const page=await context.newPage();
 page.setDefaultTimeout(4800);
 page.on('pageerror',error=>errors.push(String(error)));
 page.on('console',item=>logs.push(item.text()));
 const locked=async()=>{
  assert.ok(await page.locator('#client').isHidden());
  assert.ok(await page.locator('#locked').isVisible());
  assert.doesNotMatch(await page.locator('body').textContent(),/PRIVATE_CANARY|SECRET_ERROR/);
 };
 const fixture=async({permissions=all,fault='',sandbox=false,path=entry}={})=>{
  opaque=sandbox;
  await page.goto(path);
  await locked();
  return page.evaluate(async({permissions,fault})=>{
   const {mountPrivateClient}=await import('/client.js');
   const now=()=>Math.floor(Date.now()/1000);
   const state=window.fixture={calls:[],closed:0,cancelled:0,mode:'',authority:{
    account:'A',profile:'P',person:'Owner',device:'desktop_1',session:'session-7',revision:3,
    actions:permissions,expires:now()+300,client:'vp3.private.r7'}};
   if(fault==='release')state.authority.client='old';
   if(fault==='expired')state.authority.expires=now()-1;
   if(fault==='overlong')state.authority.expires=now()+3600;
   if(fault==='invalidId')state.authority.session='_invalid';
   if(fault==='brief')state.authority.expires=now()+2;
   if(fault==='incomplete')delete state.authority.profile;
   if(fault==='worker'||fault==='registered'){
    const worker=Object.assign(new EventTarget(),{controller:fault==='worker'?{}:null,
      getRegistrations:async()=>fault==='registered'?[{}]:[]});
    Object.defineProperty(navigator,'serviceWorker',{value:worker});
   }
   if(fault==='workerDenied')Object.defineProperty(navigator,'serviceWorker',{get(){throw new DOMException('','SecurityError')}});
   const host={
    authorize:async()=>{state.auths=(state.auths||0)+1;return state.authority},
    subscribe:lock=>{state.lock=lock;return ()=>{state.cancelled++}},
    close:()=>state.closed++,
    request:async(action,body)=>{
     state.calls.push({action,body});
     if(state.mode==='timeout')throw Error('SECRET_ERROR');
     if(state.mode==='hold')await new Promise(resolve=>state.complete=resolve);
     if(state.mode==='change')state.authority.revision++;
     if(action==='chat.save'){
      state.text=body.text;
      return {status:state.mode==='pending'?'pending':state.mode==='protected'?'saved_protected':'saved_locally',
       operation:state.mode==='mismatch'?'other':body.operation,revision:3};
     }
     if(action==='chat.read')return {operation:body.operation,text:state.text||'READ_ONLY',revision:state.mode==='old'?1:3};
     if(action==='status.read')return {state:'unprotected',level:'local',checked_at:now()-(state.mode==='stale'?99:0),
       proof_seconds:state.mode==='short'?2:20,zero_loss_certified:false,backup_age_seconds:70,copies:1,required:1,
       pending:false,extra:'PRIVATE_CANARY'};
     if(action==='alerts.read')return {items:[{incident:'incidentA',delivery:'deviceReceipt',state:'degraded',revision:1,title:'PRIVATE_CANARY'}]};
     if(action==='alerts.ack')return {acknowledged:true};
     if(action==='playback.control')return {accepted:true};
     throw Error('unexpected test action');
    }
   };
   return mountPrivateClient(fault==='noHost'?undefined:host);
  },{permissions,fault});
 };
 const calls=()=>page.evaluate(()=>fixture.calls);
 const mode=value=>page.evaluate(value=>fixture.mode=value,value);
 const click=async selector=>{
  await page.click(selector);
  await page.waitForFunction(()=>document.getElementById('client').hidden||document.getElementById('status').textContent!=='Waiting for HomeServer…'
      &&document.getElementById('status').textContent!=='Checking access…');
 };
 const tab=name=>click('[data-screen="'+name+'"]');
 for(const fault of ['noHost','release','expired','overlong','invalidId','incomplete','worker','registered','workerDenied']){
  assert.equal(await fixture({fault}),false,fault);await locked();assert.deepEqual(await calls(),[]);
 }
 for(const path of [entry+'?untrusted=1',entry+'#draft','https://cloud.invalid/index.html']){
  assert.equal(await fixture({path}),false);await locked();
  assert.equal(await page.evaluate(()=>fixture.auths||0),0);
 }
 for(const permissions of [[],['alerts.ack'],['restore'],['chat.save','chat.save']]){
  assert.equal(await fixture({permissions}),false);await locked();
 }
 console.log('PASS inert document, exact client and URL, no public activation, invalid grants or service workers');

 assert.equal(await fixture({sandbox:true}),true);
 assert.equal(await page.evaluate(()=>self.origin),'null');
 assert.deepEqual(await calls(),[]);
 await page.fill('#text',message);
 const ref=await page.textContent('#draftId');
 assert.match(ref,/^[0-9a-f]{32}$/);
 assert.ok(await page.locator('#lookup').isVisible());
 assert.ok(await page.locator('#savedReference').isHidden());
 await page.fill('#text',message+' ');
 await page.fill('#text',message);
 assert.equal(await page.textContent('#draftId'),ref);
 assert.deepEqual(await calls(),[]);
 for(const attempt of ['timeout','mismatch','pending']){
  await mode(attempt);await click('#save');
  assert.equal(await page.textContent('#draftId'),ref);
  assert.ok(await page.locator('#savedReference').isHidden());
  assert.match(await page.textContent('#status'),/unconfirmed/);
  assert.equal(await page.inputValue('#text'),message);
  assert.ok(await page.locator('#text').evaluate(field=>field.readOnly));
  assert.equal(await page.textContent('#save'),'Retry save');
  assert.doesNotMatch(await page.textContent('body'),/SECRET_ERROR/);
 }
 await mode('');await click('#save');
 const saves=await calls();
 assert.equal(saves.length,4);
 assert.equal(new Set(saves.map(call=>call.body.operation)).size,1);
 assert.equal(saves[0].body.operation,ref);
 assert.equal(await page.textContent('#savedId'),ref);
 assert.equal(await page.textContent('#draftId'),'');
 assert.ok(await page.locator('#savedReference').isVisible());
 assert.ok(saves.every(call=>call.action==='chat.save'&&call.body.text===message));
 assert.equal(await page.inputValue('#text'),'');
 assert.equal(await page.textContent('#status'),'Saved locally on HomeServer.');
 await click('#read');assert.equal(await page.textContent('#content'),message);
 assert.equal(await page.locator('#content img').count(),0);
 await mode('old');await click('#read');assert.ok(await page.locator('#message').isHidden());
 await page.fill('#reference',ref);await click('#open');assert.ok(await page.locator('#message').isHidden());
 await mode('');await click('#read');
 await page.fill('#text','another');
 assert.notEqual(await page.textContent('#draftId'),ref);
 assert.equal(await page.textContent('#savedId'),ref);
 await mode('protected');await click('#save');
 assert.equal(await page.textContent('#status'),'Saved and verified on two HomeServer drives.');
 assert.notEqual((await calls()).at(-1).body.operation,saves[0].body.operation);
 console.log('PASS opaque sandbox, stable retry after loss or pending, no false confirmation, safe text readback and stale revision refusal');

 await tab('protection');await mode('stale');await click('#check');
 assert.ok(await page.locator('#summary').isHidden());
 await mode('short');await click('#check');assert.equal(await page.textContent('#copies'),'1 of 1');
 assert.doesNotMatch(await page.textContent('#summary'),/PRIVATE_CANARY/);
 await page.locator('#summary').waitFor({state:'hidden'});
 await mode('');await tab('alerts');await click('#refresh');
 assert.doesNotMatch(await page.textContent('#incidents'),/PRIVATE_CANARY|deviceReceipt|incidentA/);
 await click('#incidents button');assert.deepEqual((await calls()).at(-1),{action:'alerts.ack',body:{delivery:'deviceReceipt'}});
 await click('#refresh');assert.equal(await page.locator('#incidents li').count(),0);
 await tab('player');await click('[data-command=play]');
 const play=(await calls()).at(-1);
 assert.equal(play.action,'playback.control');assert.equal(play.body.command,'play');
 assert.deepEqual(Object.keys(play.body).sort(),['command','operation']);
 await page.click('#lock');await locked();
 assert.ok(!(await page.textContent('body')).includes(ref));
 assert.ok(!JSON.stringify(logs).includes(ref));
 assert.deepEqual(await page.evaluate(()=>[fixture.closed,fixture.cancelled]),[1,1]);
 console.log('PASS expiring protection evidence, minimal incident acknowledgment, duplicate suppression and control-only playback');

 for(const permission of all.filter(action=>action!=='alerts.ack')){
  assert.equal(await fixture({permissions:[permission]}),true);
  assert.ok(await page.locator('nav').isHidden());assert.deepEqual(await calls(),[]);
  if(permission==='chat.read'){
   await page.fill('#reference','sample');await click('#open');
   assert.equal(await page.textContent('#content'),'READ_ONLY');
   assert.ok(await page.locator('#compose').isHidden());
  }else if(permission==='chat.save'){
   assert.ok(await page.locator('#lookup').isHidden());
   await page.fill('#text','Write only');
   const token=await page.textContent('#draftId');
   await click('#save');
   assert.equal(await page.textContent('#savedId'),token);
   assert.ok(await page.locator('#read').isHidden());
   await page.click('#lock');await locked();
   assert.ok(!(await page.textContent('body')).includes(token));
  }else if(permission==='alerts.read'){
   await click('#refresh');assert.equal(await page.locator('#incidents button').count(),0);
  }
 }
 await page.setViewportSize({width:320,height:568});
 assert.equal(await fixture(),true);
 for(const name of ['player','alerts','protection','chat']){
  await tab(name);
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
 }
 await page.fill('#text',message);
 await page.evaluate(()=>fixture.authority.profile='other');
 await click('#save');await locked();assert.deepEqual(await calls(),[]);
 assert.equal(await fixture(),true);
 await page.fill('#text',message);await mode('change');await click('#save');await locked();
 assert.equal((await calls()).length,1);
 console.log('PASS independent permissions, mobile screen fit, profile and revision changes before and after requests');

 assert.equal(await fixture(),true);
 await mode('hold');await page.fill('#text',message);await page.click('#save');
 await page.waitForFunction(()=>window.fixture.complete);
 await page.evaluate(()=>{fixture.lock();fixture.complete()});
 await locked();assert.equal(await page.locator('#client > *').count(),0);
 assert.equal(await fixture({fault:'brief'}),true);
 await page.fill('#text',message);await page.locator('#locked').waitFor({state:'visible'});await locked();
 for(const event of ['freeze','pagehide']){
  assert.equal(await fixture(),true);
  await page.fill('#text',message);
  await page.evaluate(event=>(event==='freeze'?document:window).dispatchEvent(new Event(event)),event);
  await locked();
 }
 assert.deepEqual(await page.evaluate(()=>[localStorage.length,sessionStorage.length]),[0,0]);
 assert.deepEqual(outside,[]);assert.deepEqual(errors,[]);
 assert.doesNotMatch(JSON.stringify(logs),/PRIVATE_CANARY|SECRET_ERROR/);
 console.log('PASS subscription lock, late response, expiry, lifecycle clearing, no persisted words, logs or outgoing requests');
}finally{await browser.close()}
