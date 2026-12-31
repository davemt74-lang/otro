(() => {
  'use strict';
  const id = key => document.getElementById(key);
  const find=id('findPhones'), source=id('phoneSource'), lens=id('phoneLens'), mic=id('phoneMic');
  const invite=id('phoneInvite'), stop=id('phoneStop'), picture=id('phonePicture'), key=id('phoneKey');
  const options=id('phoneOptions'), readings=id('phoneReadings'), review=id('phoneReview');
  const status=text=>{ id('phoneStatus').textContent=text; };
  let allowed=false, scope, running, revision=0;
  function refresh() {
    find.disabled=!allowed || !!running || !window.VP3PhonePeerR7 || !window.VP3PhoneEvidenceR7;
    source.disabled=lens.disabled=mic.disabled=!!running;
    invite.disabled=find.disabled || !source.value || !scope || (!mic.checked && !lens.value);
    stop.hidden=!running;
  }
  function clear() {
    options.hidden=review.hidden=readings.hidden=picture.hidden=true;
    key.textContent='';
    picture.srcObject=null;
    source.replaceChildren();
    lens.value='';
    mic.checked=false;
    scope=null;
    id('phoneDestination').textContent='';
    for (const name of ['Camera','Mic']) {
      id('phone'+name+'Detail').textContent='';
      id('phone'+name+'State').textContent='Not tested';
      id('phone'+name+'State').removeAttribute('data-delivered');
    }
    id('phoneSync').textContent='Sync unverified';
  }
  function end(run, reason, remoteProof) {
    if (!run || running!==run) return;
    running=null;
    const version=++revision;
    clearInterval(run.timer);
    run.controller.abort();
    const proof=remoteProof || run.link?.stop();
    clear();
    const history=allowed && run.last ? ' Last observed '+run.last+'.' : '';
    status(reason+(run.sharing?' Phone release unconfirmed.':'')+history);
    if (proof && run.sharing) Promise.resolve(proof).then(confirmed=>{
      if (confirmed && allowed && revision===version) status('Phone and HomeServer stopped.'+history);
    }).catch(()=>{});
    refresh();
  }
  async function discover() {
    if (find.disabled) return;
    ++revision;
    clear();
    const run=running={controller:new AbortController()};
    refresh();
    status('Looking for available owner phones…');
    try {
      const result=await window.VP3PhonePeerR7.list(run.controller.signal);
      if (running!==run) return;
      running=null;
      if (!result.devices.length) {
        status('No available owner phone. Open Phone settings on your connected phone and finish any active calls or streams.');
      } else {
        scope=result;
        for (const d of result.devices) source.add(new Option((d.label || 'Phone')+' · '+d.device.slice(-6),d.device));
        options.hidden=false;
        id('phoneDestination').textContent='To this HomeServer · '+result.home.slice(-6)+
          ' · Up to 60 seconds after approval. No recording, speaker playback or Chat post.';
        status('Choose the inputs to request. Both start off. Use the same local network and keep both screens open.');
      }
      refresh();
    } catch {
      end(run,'Phone list unavailable. Check the HomeServer connection and local storage status.');
    }
  }
  function request() {
    if (invite.disabled) return;
    const selected=scope.devices.find(d=>d.device===source.value);
    if (!selected) return;
    const camera=lens.value||null, microphone=mic.checked;
    const run=running={controller:new AbortController(),limit:performance.now()+180000};
    ++revision;
    refresh();
    status('Preparing a private receiver…');
    const current=()=>running===run && allowed && !document.hidden;
    const countdown=()=>{
      if (!current()) return end(run,'Receiver stopped.');
      const seconds=Math.ceil((run.limit-performance.now())/1000);
      if (seconds<=0) return end(run,run.sharing?'Time limit reached.':'Request expired.');
      if (run.sharing) status('Checking delivery · '+seconds+' s left. Move in view. If using sound, speak and pause.');
      else if (key.textContent) status('Waiting for phone approval · '+seconds+' s left.');
    };
    run.timer=setInterval(countdown,1000);
    window.VP3PhonePeerR7.receive({...selected,home:scope.home,camera,microphone,signal:run.controller.signal,
      onKey:secret=>{
        if (!current()) return;
        key.textContent=secret.match(/.{1,4}/g).join(' ');
        review.hidden=false;
        countdown();
      },
      createEvidence:(pc,session,guard,onUpdate)=>window.VP3PhoneEvidenceR7.create({
        pc,session,video:camera ? picture : null,audio:microphone,onUpdate,
        isCurrent:sid=>sid===session && current() && guard()
      }),
      onStart:answer=>{
        if (!current()) return;
        run.limit=Math.min(run.limit,performance.now()+60000);
        run.sharing=true;
        key.textContent='';
        review.hidden=true;
        readings.hidden=false;
        picture.hidden=!answer.video;
        countdown();
      },
      onUpdate:result=>{
        if (!current()) return;
        const outcome=[];
        for (const [name,track] of [['Camera',result.video],['Mic',result.audio]]) {
          const el=id('phone'+name+'State');
          el.textContent=track.delivered?'Received':track.state==='off'?'Off':'Unverified';
          el.dataset.delivered=String(track.delivered);
          id('phone'+name+'Detail').textContent=track.detail;
          outcome.push(name.toLowerCase()+' '+el.textContent.toLowerCase());
        }
        picture.hidden=result.video.state==='off';
        run.last=new Date().toLocaleTimeString()+' · '+outcome.join(' · ');
        id('phoneSync').textContent=result.sync+' · Echo and speaker output untested';
      },
      onStop:proof=>end(run,'Receiver stopped. Check authorization and network access before retrying.',proof)
    }).then(link=>{ if (!current()) link.stop(); else run.link=link; })
      .catch(()=>end(run,'Direct receiver unavailable. Check the connection and keep both screens open. No relay was started.'));
  }
  find.addEventListener('click',e=>{ if (e.isTrusted) discover(); });
  invite.addEventListener('click',e=>{ if (e.isTrusted) request(); });
  for (const control of [source,lens,mic]) control.addEventListener('change',refresh);
  stop.addEventListener('click',()=>end(running,'Receiver stopped.'));
  function availability(value) {
    if (value===allowed) return;
    allowed=value;
    if (!value) {
      ++revision;
      end(running,'Receiver paused.');
      clear();
      status('Phone test paused. Check owner access, recovery and available resources first.');
    } else status('Camera and microphone off. Find phones to start a private check.');
    refresh();
  }
  window.VP3PhoneReceiverR7=Object.freeze({availability});
  window.addEventListener('pagehide',()=>availability(false));
  document.addEventListener('visibilitychange',()=>{if(document.hidden) availability(false);});
})();
