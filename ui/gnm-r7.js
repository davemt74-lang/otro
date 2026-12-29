(() => {
  'use strict';
  const names = {avatar:'Avatar tools', expression:'Expressions', likeness:'Personal likeness', refine:'Advanced fitting'};
  const about = {
    avatar:'Pose the full body in 3D. Includes Body, Head and OpenXR Head.',
    expression:'Preview blinks and jaw movement using the two Head models and expression mapper.',
    likeness:'Fit a private head from a photo you choose. Includes the large landmark model and head regressor.',
    refine:'Multi-frame refinement is unavailable until the JAX worker passes its own device checks.'
  };
  const reasons = {
    windows_x64_required:'Requires 64-bit Windows on an x64 PC.', jax_not_qualified:about.refine,
    job_busy:'Another local job is running.', repair_required:'The current copy needs repair.',
    space_reserved:'Free up space so recovery and rollback stay available.', memory_reserved:'More available memory is needed.',
    music_active:'Paused for music. Try again after playback.', voice_active:'Paused for a call or voice session.',
    background_busy:'Another background job is using the worker.', recovery_active:'Recovery has priority.',
    recovery_interrupted:'Recovery interrupted processing.', verification_failed:'Verification stopped. Check the connection and storage.',
    offline_sample_failed:'The offline CPU test failed.', retained_previous:'An earlier copy needs review.',
    worker_timeout:'The offline CPU check took too long. Close other heavy apps before trying again.',
    sample_modified_install:'The files changed during verification. This copy stayed inactive.',
    wrong_checksum:'A download failed its integrity check. This copy stayed inactive.',
    restart_review:'An interrupted job was held for review.', expired:'The request expired.',
    stale_request:'The selected version changed. Check the current status.', denied:'Open this page in the local owner session.',
    consent_required:'Select an authorized photo and confirm consent.', canceled:'Canceled.', review_first:'Review your current fit first.'
  };
  const panel = () => document.getElementById('gnmPanel');
  const fmt = n => n>=1e9 ? (n/1e9).toFixed(2)+' GB' : Math.ceil(n/1e6)+' MB';
  const text = key => reasons[key] || String(key||'').replaceAll('_',' ');
  function installStatus(j) {
    const plan=state.plans.find(x=>x.pack===j.pack);
    if(j.phase==='downloading')return 'Receiving '+fmt(j.received)+' of '+fmt(plan.download);
    if(j.phase==='inspecting')return 'Checking installed files';
    if(j.phase==='rechecking')return 'Rechecking files before activation';
    if(j.phase==='verifying')return 'Offline CPU check'+(j.steps?' · '+j.step+' of '+j.steps+' steps complete':'')+
      (j.pack==='likeness'?' · Allow up to 10 minutes on a slower PC.':'');
    return '';
  }
  let selection='avatar', state, timer, posting=false, seq=0, shown='', frame=null;
  async function rpc(body) {
    const response=await fetch('/api/v1/control/gnm-r7',{method:'POST',credentials:'same-origin',cache:'no-store',
      headers:{'Content-Type':'application/json','X-VP3-Local':'gnm-r7'},body:JSON.stringify(body)});
    const data=await response.json();
    if (!response.ok) throw new Error(text(data.error));
    return data;
  }
  function plot(target, model, yaw=0) {
    const ctx=target.getContext('2d'), w=target.width, h=target.height;
    const pts=model.points.map(([x,y,z])=>[x*Math.cos(yaw)+z*Math.sin(yaw),-y,z*Math.cos(yaw)-x*Math.sin(yaw)]);
    const xs=pts.map(p=>p[0]), ys=pts.map(p=>p[1]), zx=pts.map(p=>p[2]);
    const x0=Math.min(...xs), y0=Math.min(...ys), dx=Math.max(...xs)-x0, dy=Math.max(...ys)-y0;
    const z0=Math.min(...zx), dz=Math.max(...zx)-z0||1, scale=.9*Math.min(w/dx,h/dy);
    ctx.fillStyle='#0c1d25';ctx.fillRect(0,0,w,h);
    const lines=Array.from({length:8},()=>new Path2D());
    for (const [a,b] of model.edges) {
      const line=lines[Math.min(7,Math.floor((pts[a][2]-z0)/dz*8))];
      line.moveTo((pts[a][0]-x0-dx/2)*scale+w/2,(pts[a][1]-y0-dy/2)*scale+h/2);
      line.lineTo((pts[b][0]-x0-dx/2)*scale+w/2,(pts[b][1]-y0-dy/2)*scale+h/2);
    }
    lines.forEach((line,i)=>{ctx.strokeStyle='rgba(129,235,216,'+(.06+i*.097)+')';ctx.lineWidth=1.15;ctx.stroke(line);});
  }
  async function display(id,accepted=false) {
    const ticket=++seq, model=await rpc({action:accepted?'accepted':'view',id});
    if (ticket!==seq || !panel()) return;
    const target=panel().querySelector('canvas');
    shown=id; frame=model; target.hidden=false;
    panel().querySelector('input[type=range]').hidden=false;
    plot(target,frame);
  }
  function render() {
    const root=panel(), p=state.plans.find(x=>x.pack===selection), j=state.job;
    const running=['running','accepted','finishing'].includes(j?.state), review=j?.state==='awaiting_approval';
    const item=j?.pack===selection, locked=posting || running || review;
    const active=p.active, needs=p.active && p.active.revision!==p.revision;
    const btn=(id,label,disabled=false,primary=false)=>'<button type="button" data-gnm="'+id+'" class="button '+(primary?'primary':'secondary')+'" '+(disabled?'disabled':'')+'>'+label+'</button>';
    if(!root.querySelector('article')) {
      root.innerHTML='<article class="panel local-app-card"><div class="local-app-heading"><div>LOCAL 3D · CPU</div><h3>Google GNM</h3><p>Only your selected package downloads. Installation leaves the camera and microphone off.</p></div>'+
        '<div class="gnm-tabs"></div><div class="gnm-info"></div><div class="gnm-actions"></div><div class="gnm-input"></div>'+
        '<div class="gnm-state" role="status"></div><div class="gnm-review"></div><canvas aria-label="Local 3D wireframe preview" width="880" height="640" hidden></canvas>'+
        '<input hidden type="range" aria-label="Turn preview" min="-180" max="180" value="0"><div class="gnm-error" role="alert"></div></article>';
      root.querySelector('input[type=range]').oninput=e=>{if(frame)plot(root.querySelector('canvas'),frame,Number(e.target.value)*Math.PI/180);};
      root.onclick=e=>{const b=e.target.closest('button[data-gnm]');if(b&&!b.disabled)act(b.dataset.gnm);};
    }
    const el=c=>root.querySelector('.gnm-'+c);
    el('tabs').innerHTML=Object.entries(names).map(([key,name])=>btn(key,name,false,selection===key)).join('');
    el('info').textContent=about[selection]+(p.download?'  ·  '+p.version+'  ·  '+fmt(p.download)+' download  ·  '+fmt(p.installed)+' installed  ·  '+fmt(p.free_required)+' free space needed including staging and the recovery reserve.':'')+
      (active?' Last offline check passed '+new Date(active.verified*1000).toLocaleString()+'.':'')+
      (!p.supported && selection!=='refine'?' '+text(p.reason):'');
    const samples=selection==='avatar'?['Neutral','Wave','Bend']:['Neutral','Blink','Open jaw'];
    const retry=item && j.task==='install' && ['failed','canceled','expired','deferred','unresolved'].includes(j.state);
    el('actions').innerHTML=selection==='refine'?'':btn('install',retry?'Retry download':active?(needs?'Update':'Repair'):'Install',locked||!p.supported,true)+
      (active?btn('remove','Remove',locked)+(!needs && selection!=='likeness'?['neutral','wave','bend'].map((key,i)=>btn(key,samples[i],locked)).join(''):''):'');
    if(selection==='likeness' && active && !needs && !locked){
      if(!el('input').childNodes.length)el('input').innerHTML='<p>Choose a single-person photo, JPEG or PNG, up to 4 MiB. HomeServer uses the photo in memory for this fit. Only the proposed wireframe is held for review for up to 10 minutes.</p>'+
        '<input type="file" accept="image/jpeg,image/png"><label><input type="checkbox"> I have permission to fit the person in this photo on this HomeServer.</label>'+btn('fit','Fit locally');
    }else el('input').replaceChildren();
    const stage=j?.task==='install' && j.state==='running' && installStatus(j);
    el('state').textContent=j?names[j.pack]+' · '+text(j.task)+' · '+(stage||text(j.state))+(running && j.bytes?' · '+fmt(j.bytes)+' verified':'')+
      (j.reason?' · '+text(j.reason):'')+(retry && active?' Your previous installation remains selected.':''):'';
    el('review').innerHTML=(running?btn('cancel','Cancel',j.state==='finishing'):review?btn('view','Review new fit')+btn('accept','Keep on this HomeServer',shown!==j.id,true)+btn('discard','Discard'):
      item && j?.task==='preview' && j.state==='completed'?btn('view','Show preview'):'')+(state.accepted?btn('accepted','View saved fit'):'');
    if (!running && item && j?.id!==shown && (review || (j.task==='preview' && j.state==='completed'))) {
      display(j.id).then(()=>{ if(review && shown===j.id)render(); }).catch(()=>{});
    }
  }
  function clear(){
    seq++;frame=null;shown='';
    const root=panel(); if(!root)return;
    const cv=root.querySelector('canvas');
    if(cv){cv.hidden=true;cv.width=cv.width;root.querySelector('input[type=range]').hidden=true;}
  }
  async function refresh(){
    clearTimeout(timer);
    if(!panel())return;
    try{
      state=await rpc({action:'status'});
      render();
      if(['accepted','running','finishing'].includes(state.job?.state))timer=setTimeout(refresh,1250);
      else if(state.job?.state==='awaiting_approval')timer=setTimeout(()=>{clear();refresh();},Math.max(500,state.job.deadline*1000-Date.now()+200));
    }catch(e){
      clear();
      const root=panel();if(!root)return;
      root.textContent='GNM unavailable. '+e.message+' ';
      const retry=document.createElement('button');
      retry.type='button';retry.textContent='Check status';retry.onclick=refresh;
      root.append(retry);
    }
  }
  async function act(action){
    if(posting)return;
    const root=panel(), info=root.querySelector('.gnm-error');
    info.textContent='';
    if(names[action]){selection=action;clear();render();return;}
    posting=true;
    try{
      if(action==='view'||action==='accepted'){
        await display(action==='view'?state.job.id:state.accepted,action==='accepted');
        if(state.job?.state==='awaiting_approval')root.querySelector('[data-gnm=accept]').disabled=shown!==state.job.id;
        return;
      }
      if(['cancel','accept','discard'].includes(action)){
        await rpc({action,id:state.job.id});
      }else{
        const p=state.plans.find(x=>x.pack===selection),payload={};
        if(action==='remove'&&!confirm('Remove these model files? Saved fits stay on this HomeServer.'))return;
        if(action==='fit'){
          const file=root.querySelector('input[type=file]').files[0];
          if(!file||!['image/png','image/jpeg'].includes(file.type)||file.size>4194304||!root.querySelector('input[type=checkbox]').checked) throw new Error(reasons.consent_required);
          payload.consent=true;
          payload.image=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result.split(',')[1]);reader.onerror=reject;reader.readAsDataURL(file);});
          root.querySelector('.gnm-input').replaceChildren();
        }
        if(['neutral','wave','bend'].includes(action)){payload.pose=action;action='preview';}
        await rpc({action,id:crypto.randomUUID().replaceAll('-',''),pack:selection,generation:p.active?.generation||null,revision:p.revision,payload});
      }
      clear();posting=false;await refresh();
    }catch(e){info.textContent=e.message||'Unable to verify this request.';posting=false;await refresh();}
    finally{posting=false;}
  }
  window.addEventListener('pagehide',()=>{clearTimeout(timer);clear();panel()?.querySelector('.gnm-input')?.replaceChildren();});
  window.vp3Gnm={refresh};
})();
