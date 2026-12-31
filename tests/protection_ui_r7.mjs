// Actual local Settings markup and code, isolated HTTP fixture, no private data.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {createRequire} from 'node:module';
const {chromium}=createRequire(import.meta.url)(process.env.VP3_PLAYWRIGHT_MODULE||'playwright');
const asset=name=>fs.readFile(new URL('../ui/'+name,import.meta.url),'utf8');
const host='http://127.0.0.1:4377';
const html=(await asset('system.html')).replace(/<script[^]*?<\/script>/gi,'')
 .replace(/<\/body>/,'<script src="/assets/protection-r7.js"></script></body>');
const browser=await chromium.launch({headless:true,executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH||undefined});
try{
 const page=await browser.newPage();
 const errors=[],outside=[],commands=[];
 page.on('pageerror',e=>errors.push(String(e)));
 let mode='fresh',seq=1,completed=null,preview=null,pending=null,worker='ready';
 const ticket=()=>String(seq).padStart(32,'0');
 const status=()=>{
  const now=Math.floor(Date.now()/1000), age=mode==='late'?422:4;
  return {state:'unprotected',level:'local',checked_at:now-(mode==='stale'?60:0),
  copies:1,required:1,pending:false,proof_seconds:20,zero_loss_certified:false,
  last_backup:now-age+1,covered_at:now-age,backup_age_seconds:age,
  restore_check_at:now-age+2,verified_at:now-1,verify_ms:210,free_bytes:3221225472,worker,ticket:ticket(),completed,preview};
 };
 await page.route('**/*',async route=>{
  const req=route.request(),url=new URL(req.url());
  if(url.origin!==host){outside.push(url.origin);return route.abort()}
  if(url.pathname==='/system')return route.fulfill({contentType:'text/html',body:html});
  if(/^\/assets\/(?:protection-r7\.(?:js|css)|styles\.css|system\.css|universal-shell-v220\.css)$/.test(url.pathname))
    return route.fulfill({contentType:url.pathname.endsWith('.css')?'text/css':'text/javascript',body:await asset(url.pathname.slice(8))});
  if(url.pathname==='/api/v1/control/protection-r7'){
   assert.equal(req.headers()['x-vp3-local'],'protection-r7');
   assert.equal(req.method(),'POST');
   assert.equal(req.headers().origin,host);
   const data=req.postDataJSON();
   if(mode==='revoked')return route.fulfill({status:403,json:{status:'denied'}});
   if(data.action==='status'){
    if(pending?.busy){
     pending.busy=false;
     return route.fulfill({json:{...status(),worker:'busy',ticket:null}});
    }
    if(pending){completed=pending.ticket;pending=null}
    return route.fulfill({json:status()});
   }
   commands.push(data.action);
   if(data.action==='inspect'||data.action==='drive'){
    return route.fulfill({json:{available:true,candidate_count:0,health:'attention',overlaps:data.letter==='C',
      target_free:1024,target_used:1342177280,changed:false,eligible:false,checked_at:status().checked_at}});
   }
   assert.ok(['verify','preview','backup'].includes(data.action));
   assert.equal(data.ticket,ticket());
   if(data.action==='backup')pending={busy:true,ticket:data.ticket};
   else completed=data.ticket;
   seq++;
   preview=data.action==='preview'?{unchanged:2,newer:3,excluded:1,attachment_count:4}:null;
   return route.fulfill({status:202,json:{queued:true}});
  }
  return route.abort();
 });
 page.setDefaultTimeout(5500);
 await page.goto(host+'/system#protectionR7');
 const panel=page.locator('#protectionR7');
 const click=action=>panel.locator('[data-check="'+action+'"]').click();
 const visible=async text=>panel.getByText(text,{exact:false}).first().waitFor();
 await visible('Unprotected');
 assert.equal(await panel.locator('#protectionStorage').innerText().then(x=>x.includes('3.0 GiB')),true);
 await click('inspect');await visible('unused drive candidates');
 await visible('Needs attention');
 await click('replace');await panel.locator('#protectionLetter').selectOption('C');
 await click('drive');await visible('shares active or system storage');
 await panel.locator('#protectionLetter').selectOption('D');
 assert.doesNotMatch(await panel.innerText(),/shares active or system storage/);
 await click('drive');await visible('All partitions and files');
 await click('backup');await visible('Waiting for the owner worker');
 assert.ok(await panel.locator('[data-check="verify"]').isDisabled());
 assert.doesNotMatch(await panel.innerText(),/New recovery point verified/);
 await visible('New recovery point verified');
 await click('verify');await visible('Isolated recovery read completed');
 await click('preview');await visible('Keep 3 newer or different local records');
 if(process.env.VP3_PROTECTION_QA)await panel.screenshot({path:process.env.VP3_PROTECTION_QA+'/desktop.png'});
 await page.setViewportSize({width:375,height:810});
 assert.ok(await panel.evaluate(el=>el.scrollWidth<=el.clientWidth && el.getBoundingClientRect().right<=innerWidth));
 if(process.env.VP3_PROTECTION_QA)await panel.screenshot({path:process.env.VP3_PROTECTION_QA+'/mobile.png'});
 await page.evaluate(()=>window.dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true})));
 assert.doesNotMatch(await panel.innerText(),/3.0 GiB|newer or different|1 of 1/);
 await page.evaluate(()=>window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true})));
 await visible('Unprotected');
 mode='late';await click('status');await visible('Recovery coverage is overdue');
 mode='stale';await click('status');await visible('Check unavailable');
 assert.equal(await panel.locator('#protectionState').innerText(),'Unknown');
 assert.ok(!/3.0 GiB|newer or different|1 of 1/.test(await panel.innerText()));
 mode='fresh';worker='unavailable';await click('status');await visible('Start the private checkpoint');
 for(const action of ['verify','preview','backup'])assert.ok(await panel.locator('[data-check="'+action+'"]').isDisabled());
 mode='revoked';await click('status');await visible('Check unavailable');
 assert.ok(!/3.0 GiB|1 of 1/.test(await panel.innerText()));
 assert.deepEqual(commands,['inspect','drive','drive','backup','verify','preview']);
 assert.deepEqual(outside,[]);assert.deepEqual(errors,[]);
 console.log('PASS Settings, five safe controls, owner worker, mobile size, stale and revoked views, no external requests');
}finally{await browser.close()}

// The isolated observation page must work independently of the action panel.
await import('./system_health_ui_r7.mjs');
await import('./phone_evidence_r7.mjs');
