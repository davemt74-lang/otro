// Real owner panel against a disposable installer status fixture.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {createRequire} from 'node:module';
const {chromium}=createRequire(import.meta.url)(process.env.VP3_PLAYWRIGHT_MODULE||'playwright');
const host='http://127.0.0.1:4377';
const script=await fs.readFile(new URL('../ui/gnm-r7.js',import.meta.url),'utf8');
const browser=await chromium.launch({executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH||undefined});
try{
 for(const width of [390,1280]){
  const page=await browser.newPage({viewport:{width,height:820}});
  const errors=[],actions=[];
  page.on('pageerror',e=>errors.push(e.message));
  page.setDefaultTimeout(5000);
  let denied=false, job=null;
  const plans=['avatar','likeness'].map(pack=>({pack,supported:true,version:'4.0',revision:'abc',
   active:{generation:'prior',verified:1700000000,revision:'abc'},
   download:3716597612,installed:3942409330,free_required:8000000000}));
  await page.route('**/*',async route=>{
   const req=route.request(),u=new URL(req.url());
   assert.equal(u.origin,host);
   if(u.pathname==='/')return route.fulfill({contentType:'text/html',body:'<section id="gnmPanel"></section>'});
   assert.equal(u.pathname,'/api/v1/control/gnm-r7');
   assert.equal(req.headers()['x-vp3-local'],'gnm-r7');
   assert.equal(req.method(),'POST');
   const body=req.postDataJSON();
   if(denied)return route.fulfill({status:403,json:{error:'denied'}});
   if(body.action==='status')return route.fulfill({json:{job,plans}});
   actions.push(body);
   if(body.action==='cancel')job={...job,state:'canceled',reason:'canceled'};
   else job={pack:body.pack,id:body.id,task:body.action,state:'running',phase:'downloading',received:1600000000,bytes:300000000};
   return route.fulfill({json:job});
  });
  await page.goto(host);
  await page.addScriptTag({content:script});
  const refresh=()=>page.evaluate(()=>window.vp3Gnm.refresh());
  const button=name=>page.locator('[data-gnm="'+name+'"]');
  const status=page.locator('.gnm-state');
  await refresh();
  await button('likeness').click();
  await button('install').click();
  await status.filter({hasText:'Receiving 1.60 GB of 3.72 GB'}).waitFor();
  assert.match(await status.textContent(),/300 MB verified/);
  assert(await button('install').isDisabled());
  job={...job,phase:'verifying',step:3,steps:10,bytes:3716597612};
  await refresh();
  assert.match(await status.textContent(),/Offline CPU check.*3 of 10/);
  assert.equal(await page.locator('input[type=file]').count(),0);
  denied=true;
  await refresh();
  const reconnect=page.getByRole('button',{name:'Check status'});
  await reconnect.waitFor();
  denied=false;
  job={...job,state:'failed',reason:'worker_timeout'};
  await reconnect.click();
  await status.filter({hasText:'previous installation remains selected'}).waitFor();
  assert.equal(actions.length,1);
  assert.equal(await button('install').textContent(),'Retry download');
  await button('install').click();
  await button('cancel').click();
  await status.filter({hasText:'Canceled.'}).waitFor();
  assert.deepEqual(actions.map(a=>a.action),['install','install','cancel']);
  assert.notEqual(actions[0].id,actions[1].id);
  assert.equal(actions[1].generation,'prior');
  assert.equal(actions[1].id,actions[2].id);
  assert.deepEqual(actions[1].payload,{});
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),width);
  assert.deepEqual(errors,[]);
  await page.close();
  console.log('PASS GNM owner progress, reconnect, explicit retry and cancellation',width);
 }
}finally{await browser.close()}
