// Shared by HomeServer and the connected phone. Diagnostic signaling only.
// The temporary key is handed to the phone by the owner, never through Cloud.
// A new key per invitation authenticates both descriptions and DTLS fingerprints.
(() => {
  'use strict';
  const purpose = 'vp3.phone.diagnostic.r7';
  const alphabet = '23456789ABCDEFGHJKLMNPQRSTUVWXYZ';
  const random = n => crypto.getRandomValues(new Uint8Array(n));
  const encode = text => new TextEncoder().encode(text);
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
  const require = ok => { if (!ok) throw Error('Diagnostic unavailable'); };
  const scope = r => [purpose,r.home,r.device,r.revision,r.sid];
  const ends = ms => {
    const now = Date.now(), tick = performance.now();
    return () => {
      const wall = Date.now()-now, clock = performance.now()-tick;
      return wall < 0 || clock < 0 || Math.abs(wall-clock)>2000 || Math.max(wall,clock)>=ms;
    };
  };
  async function importKey(key) {
    require(typeof key === 'string' && key.length===26 && [...key].every(c=>alphabet.includes(c)));
    const material = await crypto.subtle.digest('SHA-256',encode(purpose+' '+key));
    return crypto.subtle.importKey('raw',material,'AES-GCM',false,['encrypt','decrypt']);
  }
  function params(iv,ctx,kind) {
    return {name:'AES-GCM',iv,additionalData:encode(JSON.stringify([...scope(ctx),kind]))};
  }
  async function seal(ctx,kind,data) {
    const iv = random(12);
    const body = await crypto.subtle.encrypt(params(iv,ctx,kind),ctx.key,encode(JSON.stringify(data)));
    require(body.byteLength <= 18420);
    return btoa(String.fromCharCode(...iv,...new Uint8Array(body)));
  }
  async function unseal(ctx,kind,box) {
    require(typeof box==='string' && box.length<=24576);
    const bytes=Uint8Array.from(atob(box),c=>c.charCodeAt(0));
    const raw=await crypto.subtle.decrypt(params(bytes.slice(0,12),ctx,kind),ctx.key,bytes.slice(12));
    const data=JSON.parse(new TextDecoder().decode(raw));
    require(typeof data.sdp==='string' && data.sdp.includes('a=fingerprint:sha-256 ') &&
      data.sdp.includes('a=candidate:') && !/ typ (relay|srflx|prflx)\b/.test(data.sdp));
    return data;
  }
  async function post(holder,body,signal) {
    const gate=new AbortController(), abort=()=>gate.abort();
    require(!signal?.aborted);
    signal?.addEventListener('abort',abort,{once:true});
    const timer=setTimeout(abort,4800);
    try {
      const result=await fetch(holder?'api/phone-location-v1.php?diagnostics_r7=2':'/api/v1/control/phone-test-r7',{
        method:'POST',mode:'same-origin',credentials:'same-origin',redirect:'error',cache:'no-store',referrerPolicy:'strict-origin',
        keepalive:body.action==='close',signal:gate.signal,body:JSON.stringify(body),
        headers:{'Content-Type':'application/json',...(holder?{'X-VP3-Phone':'1'}:{'X-VP3-Local':'protection-r7'})}
      });
      require(result.ok);
      const response=await result.json();
      require(response.ok===true && !gate.signal.aborted);
      return response;
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener('abort',abort);
    }
  }
  async function gather(pc,description,assertLive) {
    await pc.setLocalDescription(description);
    const expired=ends(4500);
    while (pc.iceGatheringState!=='complete' && !expired()) {
      assertLive();
      await wait(60);
    }
    assertLive();
    const sdp=pc.localDescription.sdp;
    require(sdp.includes('a=candidate:') && sdp.includes('a=fingerprint:sha-256 '));
    return sdp;
  }

  // No discovery servers, relay fallback, Chat API or recording surface.
  function session(ctx,options,holder) {
    const {signal,onStop}=options;
    const pc=new RTCPeerConnection({iceServers:[],bundlePolicy:'max-bundle'});
    const wire=pc.createDataChannel('health',{negotiated:true,id:0,ordered:true});
    let closed=false, submitted=false, ending, monitor, tick, poll, media=false, sent=false;
    let state='--', lastMessage, deadline=ends(holder?60000:180000), lease=ends(8500);
    const guard=()=>!closed && !signal.aborted && !document.hidden && !deadline() && !lease() &&
      (!lastMessage || !lastMessage()) && (!ctx.expiresAt || Date.now()<ctx.expiresAt);
    const valid=()=>require(guard());
    const send=text=>{ if (!closed && wire.readyState==='open' && wire.bufferedAmount<1024) wire.send(text); };
    const release=async()=>{
      if (!submitted) return false;
      for (const delay of [0,700,1800]) {
        if (delay) await wait(delay);
        try {
          const reply=await post(holder,{action:'close',sid:ctx.sid});
          if (reply.confirmed===true) return true;
        } catch { return false; }
      }
      return false;
    };
    function stop() {
      if (closed) return ending;
      closed=true;
      clearInterval(tick);
      clearTimeout(poll);
      signal.removeEventListener('abort',stop);
      document.removeEventListener('visibilitychange',hide);
      window.removeEventListener('pagehide',lost);
      document.removeEventListener('freeze',lost);
      navigator.connection?.removeEventListener?.('change',networkChange);
      monitor?.close();
      for (const sender of pc.getSenders()) sender.track?.stop();
      for (const receiver of pc.getReceivers()) receiver.track?.stop();
      wire.close();
      pc.close();
      ending=release();
      return ending;
    }
    function lost() {
      if (closed) return;
      const proof=stop();
      onStop(proof);
    }
    function hide(){ if (document.hidden) lost(); }
    signal.addEventListener('abort',stop,{once:true});
    document.addEventListener('visibilitychange',hide);
    window.addEventListener('pagehide',lost);
    document.addEventListener('freeze',lost);
    pc.oniceconnectionstatechange=()=>{ if (['failed','closed','disconnected'].includes(pc.iceConnectionState)) lost(); };
    pc.onconnectionstatechange=()=>{ if (['failed','closed','disconnected'].includes(pc.connectionState)) lost(); };
    wire.onclose=wire.onerror=lost;
    const beat=()=>send(holder?'here':'seen'+state);
    wire.onopen=()=>{ lastMessage=ends(4100); beat(); };
    const tracks={video:options.video,audio:options.audio};
    const packetCounts=new Map();
    async function senderReport(reply) {
      const stats=await pc.getStats();
      valid();
      const text=[];
      for (const [i,kind] of ['video','audio'].entries()) {
        if (!tracks[kind]) continue;
        const row=[...stats.values()].find(r=>r.type==='outbound-rtp' && (r.kind||r.mediaType)===kind);
        const old=packetCounts.get(kind), count=row?.packetsSent;
        packetCounts.set(kind,count);
        const delta=Number.isSafeInteger(count) && Number.isSafeInteger(old) && count>=old ? count-old : null;
        const received=reply[i]==='1'?'received':'delivery unverified';
        text.push((kind==='video'?'Camera':'Mic')+' '+received+' · '+(delta===null?'send rate unknown':delta+' packets since last check'));
      }
      options.onStatus(text.join(' / '));
    }
    wire.onmessage=async event=>{
      try {
        valid();
        const data=event.data;
        require(typeof data==='string' && data.length<=8);
        if (holder) {
          require(/^seen[01-]{2}$/.test(data));
          lastMessage=ends(4100);
          if (!sent) {
            sent=true;
            for (const transceiver of pc.getTransceivers()) {
              const track=tracks[transceiver.receiver.track.kind];
              if (track) await transceiver.sender.replaceTrack(track);
              valid();
            }
          }
          await senderReport(data.slice(4));
        } else {
          require(['here','-video','-audio'].includes(data));
          lastMessage=ends(4100);
          if (data!=='here') monitor.disable(data.slice(1));
        }
      } catch { lost(); }
    };
    // Stop on an observed network change. The diagnostic never attempts an
    // alternate route or restarts ICE under the previous approval.
    navigator.connection?.addEventListener?.('change',networkChange);
    const initialType=navigator.connection?.type;
    function networkChange() {
      if (navigator.connection?.type!==initialType) lost();
    }
    let lastBeat=0;
    tick=setInterval(()=>{
      if (!guard()) return lost();
      if (performance.now()-lastBeat>=950) { lastBeat=performance.now(); beat(); }
    },200);

    async function check() {
      try {
        valid();
        const r=await post(holder,{action:'poll',sid:ctx.sid},signal);
        valid();
        require(!r.closed && r.remaining>0);
        lease=ends(8500);
        if (!holder && !media && r.box) {
          const answer=await unseal(ctx,'answer',r.box);
          valid();
          require(answer.video===!!ctx.camera && typeof answer.audio==='boolean' &&
            (!answer.audio || ctx.microphone) && (answer.audio || answer.video));
          media=true;
          deadline=ends(Math.min(60000,r.remaining*1000));
          options.onStart(answer);
          if (!answer.audio) monitor.disable('audio');
          await pc.setRemoteDescription({type:'answer',sdp:answer.sdp});
          valid();
        }
        poll=setTimeout(check,media?1800:1300);
      } catch { lost(); }
    }
    async function offer() {
      valid();
      if (ctx.camera) pc.addTransceiver('video',{direction:'recvonly'});
      if (ctx.microphone) pc.addTransceiver('audio',{direction:'recvonly'});
      monitor=options.createEvidence(pc,ctx.sid,guard,value=>{
        if (!guard() || !media) return;
        state=[value.video,value.audio].map(v=>v.delivered?'1':'0').join('');
        options.onUpdate(value);
      });
      pc.ontrack=e=>{ if (!guard() || !monitor.attach(e)) lost(); };
      const sdp=await gather(pc,await pc.createOffer(),valid);
      const box=await seal(ctx,'offer',{sdp,camera:ctx.camera,microphone:ctx.microphone});
      valid();
      submitted=true;
      await post(false,{action:'open',sid:ctx.sid,device:ctx.device,revision:ctx.revision,box},signal);
      valid();
      lease=ends(8500);
      options.onKey();
      poll=setTimeout(check,1100);
    }
    async function answer() {
      valid();
      pc.ontrack=lost;
      await pc.setRemoteDescription({type:'offer',sdp:ctx.sdp});
      valid();
      for (const t of pc.getTransceivers()) {
        t.direction=tracks[t.receiver.track.kind]?'sendonly':'inactive';
      }
      const sdp=await gather(pc,await pc.createAnswer(),valid);
      const box=await seal(ctx,'answer',{sdp,video:!!tracks.video,audio:!!tracks.audio});
      valid();
      submitted=true;
      await post(true,{action:'answer',sid:ctx.sid,box},signal);
      valid();
      lease=ends(8500);
      media=true;
      poll=setTimeout(check,1300);
    }
    function remove(kind) {
      valid();
      require(holder && tracks[kind] && wire.readyState==='open');
      tracks[kind].stop();
      tracks[kind]=null;
      send('-'+kind);
    }
    return {run:async()=>{
      try {
        await (holder?answer():offer());
        return {remove,stop};
      } catch (error) { stop(); throw error; }
    }};
  }
  async function review({signal,key,device_id,revision,onWithdraw}) {
    require(!document.hidden && self===top && window.isSecureContext);
    const ctx=await post(true,{action:'review'},signal);
    require(ctx.device===device_id && ctx.revision===revision && /^hs-[0-9a-f]{24}$/.test(ctx.home)
      && /^[0-9a-f]{32}$/.test(ctx.sid) && ctx.remaining>0 && ctx.remaining<=180);
    ctx.key=await importKey(key);
    const {sdp,camera,microphone}=await unseal(ctx,'offer',ctx.box);
    Object.assign(ctx,{sdp,camera,microphone});
    require([null,'environment','user'].includes(ctx.camera) && typeof ctx.microphone==='boolean' &&
      (ctx.camera || ctx.microphone) && !signal.aborted);
    ctx.expiresAt=Date.now()+ctx.remaining*1000;
    const expired=ends(ctx.remaining*1000);
    let used=false, watch;
    // While the holder reviews, a stopped destination must also release
    // any preview started specifically for this request. No media is sent.
    async function verifyReview() {
      if (used || signal.aborted) return;
      try {
        const next=await post(true,{action:'review'},signal);
        if (used || signal.aborted) return;
        require(!expired() && next.remaining>0 && next.box===ctx.box &&
          JSON.stringify(scope(next))===JSON.stringify(scope(ctx)));
        watch=setTimeout(verifyReview,2100);
      } catch {
        if (!used && !signal.aborted) onWithdraw();
      }
    }
    if (typeof onWithdraw==='function') {
      watch=setTimeout(verifyReview,2100);
      signal.addEventListener('abort',()=>{
        clearTimeout(watch);
        if (!used) post(true,{action:'close',sid:ctx.sid}).catch(()=>{});
      },{once:true});
    }
    return Object.freeze({label:'HomeServer · '+ctx.home.slice(-6),camera:ctx.camera,
      microphone:ctx.microphone,expiresAt:ctx.expiresAt,
      start:options=>{
        require(!used && !signal.aborted && !expired() && signal===options.signal &&
          !!options.video===!!ctx.camera && (!options.video || options.video.getSettings().facingMode===ctx.camera) &&
          (options.video || options.audio) && (!options.audio || ctx.microphone));
        used=true;
        clearTimeout(watch);
        return session(ctx,options,true).run();
      }});
  }
  async function receive(options) {
    const {home,device,revision,camera,microphone}=options;
    require(self===top && window.isSecureContext && !document.hidden &&
      [null,'user','environment'].includes(camera) && (camera || microphone));
    const secret=[...random(26)].map(n=>alphabet[n&31]).join('');
    const sid=[...random(16)].map(n=>n.toString(16).padStart(2,'0')).join('');
    const key=await importKey(secret);
    return session({home,device,revision,sid,key,camera,microphone},
      {...options,onKey:()=>options.onKey(secret)} ,false).run();
  }
  if (['127.0.0.1','localhost'].includes(location.hostname) && location.pathname==='/api/v1/control/protection-r7/health') {
    window.VP3PhonePeerR7=Object.freeze({list:signal=>post(false,{action:'list'},signal),receive});
  } else {
    window.VP3PhoneDiagnosticsTransport=Object.freeze({review});
  }
})();
