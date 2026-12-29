// Only the installed host imports this module, after checking the complete
// package and removing its bootstrap binding. The document has no launcher.
const url='https://vp3-private.invalid/index.html';
const client='vp3.private.r7';
const screens={
  chat:['chat.read','chat.save'],protection:['status.read'],
  alerts:['alerts.read'],player:['playback.control']
};
const actions=new Set([...Object.values(screens).flat(),'alerts.ack']);
// Match the host's identifier and maximum session duration.
const id=value=>typeof value==='string'&&/^[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}$/.test(value);
const positive=n=>Number.isSafeInteger(n)&&n>0;
const now=()=>Math.floor(Date.now()/1000);
const el=name=>document.getElementById(name);
const operation=()=>crypto.randomUUID().replaceAll('-','');
const fail=()=>{throw Error()};
let mounted=false;

function surface(){
  return isSecureContext&&location.href===url&&window.top===window&&!window.opener
    &&!document.referrer&&!document.hidden&&typeof crypto.randomUUID==='function';
}
async function isolated(onLock,signal){
  if(!surface())fail();
  let worker;
  try{worker=navigator.serviceWorker}
  catch(error){
    // A host-enforced opaque sandbox denies even the worker API getter.
    if(self.origin==='null'&&error.name==='SecurityError')return;
    fail();
  }
  if(!worker||worker.controller)fail();
  worker.addEventListener('controllerchange',onLock,{signal});
  if((await worker.getRegistrations()).length||worker.controller)fail();
}
function identity(authority){
  const {account,profile,person,device,session,revision,expires,actions:permissions}=authority;
  if(authority.client!==client||![account,profile,person,device,session].every(id)||
     !positive(revision)||!positive(expires)||expires<=now()||expires>now()+300||!Array.isArray(permissions)||
     !permissions.length||permissions.length>actions.size||permissions.some(code=>!actions.has(code))||
     new Set(permissions).size!==permissions.length)fail();
  return JSON.stringify([account,profile,person,device,session,revision,[...permissions].sort()]);
}

export async function mountPrivateClient(host){
  if(mounted)return false;
  mounted=true;
  const life=new AbortController(),{signal}=life;
  let unsubscribe,authorize,request,close,subject,grants,timer,proof;
  let expires=Infinity,deadline=Infinity,draft=null,pending=null,saved=null,busy=false;
  const known=new Map(),revisions=new Map();
  const status=message=>{if(!signal.aborted)el('status').textContent=message};
  function lock(){
    if(signal.aborted)return;
    life.abort();
    clearTimeout(timer);clearTimeout(proof);
    draft=pending=saved=subject=grants=authorize=request=null;
    known.clear();revisions.clear();
    el('client').hidden=el('lock').hidden=true;
    for(const field of document.querySelectorAll('input,textarea'))field.value='';
    for(const name of ['content','incidents','summary','status','draftId','savedId'])el(name).replaceChildren();
    el('client').replaceChildren();
    el('locked').hidden=false;
    try{unsubscribe?.()}catch{}
    try{Promise.resolve(close?.()).catch(()=>{})}catch{}
    unsubscribe=close=null;
  }
  const on=(target,type,handler)=>target.addEventListener(type,handler,{signal});
  function live(){
    if(signal.aborted||!surface()||now()>=expires||performance.now()>=deadline)fail();
  }
  function expire(){
    const wait=Math.min(expires*1000-Date.now(),deadline-performance.now());
    if(wait<=0)return lock();
    timer=setTimeout(expire,Math.min(2147483647,Math.ceil(wait)));
  }
  async function check(action){
    try{
      live();
      await isolated(lock,signal);
      live();
      const authority=await authorize();
      live();
      const binding=identity(authority);
      if(subject&&binding!==subject)fail();
      subject=binding;
      grants=new Set(authority.actions);
      if(action&&!grants.has(action))fail();
      // A rolling grant cannot extend a currently open display.
      expires=Math.min(expires,authority.expires);
      deadline=Math.min(deadline,performance.now()+expires*1000-Date.now());
      clearTimeout(timer);expire();live();
    }catch{lock();fail()}
  }

  const tabs=[...document.querySelectorAll('[data-screen]')];
  // Offer the same opaque reference before dispatch and on every retry. It
  // conveys no read permission and never leaves the view via a URL or cache.
  function edit(){
    if(busy||pending||signal.aborted)return;
    if(el('text').value.trim())draft??=operation();
    else draft=null;
    el('draftId').textContent=draft||'';
    el('draftReference').hidden=!draft;
    status('');controls();
  }
  function controls(){
    for(const button of el('client').querySelectorAll('button'))button.disabled=busy;
    el('text').readOnly=busy||!!pending;
    el('reference').readOnly=busy;
    el('save').disabled=busy||!draft||!el('text').value.trim()||el('text').value.length>6000;
    el('save').textContent=pending?'Retry save':'Save to HomeServer';
    el('read').hidden=!saved||!grants.has('chat.read');
    el('open').disabled=busy||!id(el('reference').value);
  }
  function clearSummary(){
    clearTimeout(proof);
    el('summary').hidden=true;
    for(const name of ['copies','health','age'])el(name).textContent='';
  }
  function clearMessage(){
    el('message').hidden=true;el('content').textContent='';
  }
  function show(screen){
    clearSummary();clearMessage();el('incidents').replaceChildren();el('reference').value='';
    for(const tab of tabs){
      const name=tab.dataset.screen;
      el(name).hidden=name!==screen;
      if(name===screen)tab.setAttribute('aria-current','page');
      else tab.removeAttribute('aria-current');
    }
    status(screen==='chat'&&pending?'Save unconfirmed. Retry the same message.':'');
  }

  // Authorize before issuing a request and again before rendering its result.
  // The host independently enforces the current grant at retrieval and commit.
  async function run(action,body,accept){
    if(signal.aborted||busy)return;
    busy=true;controls();status('Checking access…');
    try{
      await check(action);live();
      if(!action){accept();return}
      status('Waiting for HomeServer…');
      let result;
      try{result=await request(action,body)}catch{}
      await check(action);live();
      if(!result||typeof result!=='object'||Array.isArray(result))fail();
      accept(result);
    }catch{
      if(!signal.aborted)status(action==='chat.save'?'Save unconfirmed. Retry the same message.':
        'HomeServer could not confirm this request.');
    }finally{
      busy=false;
      if(!signal.aborted)controls();
    }
  }
  function click(button,handler){
    on(button,'click',event=>{
      if(event.isTrusted&&!button.disabled&&!busy&&!signal.aborted)handler();
    });
  }
  function save(){
    const text=el('text').value;
    if(!text.trim()||text.length>6000)return;
    if(!draft)return;
    pending??=Object.freeze({operation:draft,text});
    clearMessage();
    void run('chat.save',pending,result=>{
      if(result.operation!==pending.operation||!['saved_locally','saved_protected','pending'].includes(result.status)||
         (result.revision!==undefined&&!positive(result.revision)))fail();
      if(result.status==='pending')return status('Save unconfirmed. Keep this reference and retry the same message.');
      if(!positive(result.revision))fail();
      saved={operation:pending.operation,revision:result.revision};
      revisions.set(saved.operation,saved.revision);
      el('savedId').textContent=saved.operation;el('savedReference').hidden=false;
      el('draftId').textContent='';el('draftReference').hidden=true;
      draft=pending=null;el('text').value='';
      status(result.status==='saved_protected'?'Saved and verified on two HomeServer drives.':'Saved locally on HomeServer.');
    });
  }
  function read(ref){
    if(!id(ref.operation))return;
    clearMessage();
    void run('chat.read',{operation:ref.operation},result=>{
      if(result.operation!==ref.operation||!positive(result.revision)||result.revision<(revisions.get(ref.operation)||1)||
         typeof result.text!=='string'||result.text.length>6000)fail();
      revisions.set(ref.operation,result.revision);
      el('content').textContent=result.text;
      el('message').hidden=false;
      el('reference').value='';status('');
    });
  }
  function summary(data){
    const states=new Map([['unprotected','Unprotected'],['verification_required','Verification required'],['unknown','Protection unknown']]);
    const levels=new Map([['local',1],['protected',2],['maximum',3],['unconfigured',null],['unknown',null]]);
    const {state,level,copies,required,checked_at,proof_seconds,backup_age_seconds:age}=data;
    if(!states.has(state)||levels.get(level)!==required||!(data.pending===null||typeof data.pending==='boolean')||
       data.zero_loss_certified!==false||!positive(checked_at)||!positive(proof_seconds)||
       proof_seconds>20||checked_at>now()||checked_at+proof_seconds<=now()||
       !(copies===null&&required===null||Number.isSafeInteger(copies)&&copies>=0&&positive(required)&&required<=3&&copies<=required)||
       !(age===null||Number.isSafeInteger(age)&&age>=0))fail();
    el('health').textContent=states.get(state);
    el('pending').hidden=data.pending!==true;
    el('copies').textContent=copies===null?'Unknown':copies+' of '+required;
    el('age').textContent=age===null?'Unknown':age<60?'Under a minute':Math.ceil(age/60)+' min';
    el('summary').hidden=false;status('');
    proof=setTimeout(()=>{if(!signal.aborted){clearSummary();status('Check protection again for current evidence.')}},
      (checked_at+proof_seconds)*1000-Date.now());
  }
  function incidents({items}){
    const labels=new Map([['attention','Backup needs attention'],['degraded','Storage degraded'],
      ['repairing','Storage repair in progress'],['verified','Verification complete']]);
    if(!Array.isArray(items)||items.length>32)fail();
    const rows=document.createDocumentFragment(),unique=new Set(),deliveries=new Set();
    for(const {incident,delivery,state,revision} of items){
      if(!id(incident)||!id(delivery)||!labels.has(state)||!positive(revision)||unique.has(incident)||deliveries.has(delivery))fail();
      unique.add(incident);deliveries.add(delivery);
      const previous=known.get(incident);
      if(previous&&(revision<previous.revision||revision===previous.revision&&
         (previous.done||delivery!==previous.delivery||state!==previous.state)))continue;
      const receipt={delivery,state,revision,done:false};
      known.set(incident,receipt);
      const row=document.createElement('li');row.textContent=labels.get(state);
      if(grants.has('alerts.ack')){
        const button=document.createElement('button');button.textContent='Acknowledge';
        click(button,()=>void run('alerts.ack',{delivery},result=>{
          if(result.acknowledged!==true)fail();
          receipt.done=true;row.remove();status('Acknowledged on this device.');
        }));
        row.append(button);
      }
      rows.append(row);
    }
    el('incidents').replaceChildren(rows);
    status(el('incidents').childElementCount?'':'No current alerts.');
  }

  try{
    if(!surface())fail();
    authorize=host.authorize.bind(host);request=host.request.bind(host);
    close=host.close?.bind(host);
    on(window,'pagehide',lock);on(document,'freeze',lock);
    on(window,'popstate',lock);on(window,'hashchange',lock);
    on(document,'visibilitychange',()=>{if(document.hidden)lock()});
    on(el('lock'),'click',lock);
    unsubscribe=host.subscribe(lock);
    if(typeof unsubscribe!=='function')fail();
    if(signal.aborted){unsubscribe();return false}
    await check();live();
    for(const tab of tabs){
      const screen=tab.dataset.screen;
      tab.hidden=!screens[screen].some(action=>grants.has(action));
      if(!tab.hidden)click(tab,()=>void run(null,null,()=>show(screen)));
    }
    const visible=tabs.filter(tab=>!tab.hidden);
    if(!visible.length)fail();
    el('client').querySelector('nav').hidden=visible.length===1;
    const write=grants.has('chat.save'),view=grants.has('chat.read');
    el('compose').hidden=!write;el('lookup').hidden=!view;
    el('text').disabled=!write;
    if(write){on(el('text'),'input',edit);click(el('save'),save)}
    if(view){
      on(el('reference'),'input',controls);
      click(el('open'),()=>read({operation:el('reference').value}));
      click(el('read'),()=>{if(saved)read(saved)});
    }
    if(grants.has('status.read'))click(el('check'),()=>{clearSummary();void run('status.read',{},summary)});
    if(grants.has('alerts.read'))click(el('refresh'),()=>{
      el('incidents').replaceChildren();void run('alerts.read',{},incidents);
    });
    if(grants.has('playback.control'))for(const button of document.querySelectorAll('[data-command]')){
      const command=button.dataset.command;
      if(['previous','play','pause','next'].includes(command))click(button,()=>{
        void run('playback.control',{command,operation:operation()},result=>{
          if(result.accepted!==true)fail();
          status('Playback command accepted.');
        });
      });
    }
    show(visible[0].dataset.screen);controls();
    el('client').hidden=el('lock').hidden=false;
    el('locked').hidden=true;
    return true;
  }catch{lock();return false}
}
