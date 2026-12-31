// Receiver proof uses no physical devices. Fault injection complements actual DTLS/SRTP loopback.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {createRequire} from 'node:module';
import {runInNewContext} from 'node:vm';
const source = await fs.readFile(new URL('../ui/phone-evidence-r7.js', import.meta.url), 'utf8');

async function faults() {
  let now = 0, authorized = true, nextFrame, sink, returned, closed = 0;
  const timers = new Map(), timeOrigin = 1234567890000;
  const window = new EventTarget(), document = new EventTarget();
  const media = () => ({play:async () => {}, pause() { this.paused = true; }});
  document.createElement = kind => { assert.equal(kind, 'audio'); return sink = media(); };
  let amplitude = 0.15;
  window.AudioContext = class {
    state = 'running';
    async resume() {}
    async close() { closed++; }
    createAnalyser() {
      return {getFloatTimeDomainData:values => values.fill(amplitude), disconnect() {}};
    }
    createMediaStreamSource() { return {connect() {}, disconnect() {}}; }
  };
  runInNewContext(source, {window, document, MediaStream:class {}, performance:{timeOrigin, now:() => now},
    setInterval:(fn, ms) => { timers.set(ms, fn); return ms; }, clearInterval:ms => timers.delete(ms)});
  const video = {...media(), requestVideoFrameCallback(fn) { nextFrame = fn; return 1; },
    cancelVideoFrameCallback() { nextFrame = null; }};
  const track = kind => ({kind, id:kind + '-private', enabled:true, readyState:'live', stop() { this.readyState = 'ended'; }});
  const tracks = {video:track('video'), audio:track('audio')};
  const receivers = Object.values(tracks).map(track => ({track}));
  let report;
  const pc = {connectionState:'connected', getReceivers:() => receivers, getStats:async () => report};
  const config = {pc, video, audio:true, session:'this-run', isCurrent:t => authorized && t === 'this-run',
    onUpdate:sample => { returned = sample; }};
  assert.throws(() => window.VP3PhoneEvidenceR7.create({...config, session:'old'}));
  const observer = window.VP3PhoneEvidenceR7.create(config);
  const event = receiver => ({target:pc, receiver, track:receiver.track});
  assert.equal(observer.attach({...event(receivers[0]), target:{}}), false);
  assert.equal(observer.attach(event({track:tracks.video})), false);
  for (const receiver of receivers) {
    assert.equal(observer.attach(event(receiver)), true);
    assert.equal(observer.attach(event(receiver)), false);
  }
  assert.equal(sink.muted, true);
  assert.equal(sink.volume, 0);
  assert.equal(video.muted, true);
  const tick = async ({audio={}, video={}, present=true, hang=false} = {}) => {
    now += 1000;
    if (present) nextFrame(now, {presentationTime:now, mediaTime:now / 1000});
    timers.get(80)();
    const inbound = kind => ({id:'row' + kind, type:'inbound-rtp', kind, trackIdentifier:tracks[kind].id,
      ssrc:123, timestamp:timeOrigin + now, packetsReceived:now, packetsLost:2, jitter:0.004,
      transportId:'T', jitterBufferDelay:now / 100, jitterBufferEmittedCount:now});
    if (!hang) report = new Map([
      ['T',{selectedCandidatePairId:'P'}],
      ['P',{localCandidateId:'secret1', remoteCandidateId:'secret2', currentRoundTripTime:0.01, state:'succeeded'}],
      ['secret1',{candidateType:'host'}], ['secret2',{candidateType:'relay'}],
      ['a',{...inbound('audio'), totalSamplesReceived:now * 48, concealedSamples:0, ...audio}],
      ['v',{...inbound('video'), framesReceived:now / 100, framesDecoded:now / 100,
        framesDropped:0, freezeCount:0, ...video}]
    ]);
    await timers.get(1000)();
    return returned;
  };
  const both = await tick();
  assert.equal(both.audio.delivered || both.video.delivered, false);
  const ok = await tick();
  assert.equal(ok.audio.delivered && ok.video.delivered, true);
  assert.match(ok.video.detail, /Relay.*RTT 10 ms.*jitter 4 ms.*buffer 10 ms/);
  assert.match(ok.sync, /unverified/);
  assert.doesNotMatch(JSON.stringify(ok), /private|secret|this-run/);
  const freeze = await tick({present:false});
  assert.equal(freeze.video.delivered, false);
  assert.equal(freeze.audio.delivered, true);
  assert.equal(freeze.video.ageMs, 1000);
  assert.match(freeze.video.detail, /gaps 1/);
  assert.equal((await tick({video:{framesDecoded:30}})).video.delivered, false);
  assert.equal((await tick({video:{framesReceived:40}})).video.delivered, false);
  assert.equal((await tick({audio:{totalSamplesReceived:240000}})).audio.delivered, false);
  await tick();
  assert.equal((await tick({audio:{concealedSamples:48000}})).audio.delivered, false);
  await tick();
  amplitude = 0;
  const quiet = await tick();
  assert.equal(quiet.audio.state, 'silent');
  assert.equal(quiet.audio.delivered, false);
  assert.match(quiet.audio.detail, /Pause detected/);
  amplitude = 1;
  assert.equal((await tick()).audio.state, 'clipping');
  amplitude = 0.15;
  tracks.audio.muted = true;
  assert.equal((await tick()).audio.state, 'muted');
  tracks.audio.muted = false;
  await tick();
  const noAudio = await tick({audio:{packetsReceived:now}});
  assert.equal(noAudio.audio.delivered, false);
  assert.equal(noAudio.video.delivered, true);
  const other = await tick({video:{trackIdentifier:'past-session'}, audio:{timestamp:timeOrigin + now - 4000}});
  assert.equal(other.video.delivered || other.audio.delivered, false);
  assert.equal((await tick()).video.delivered, false);
  assert.equal((await tick()).video.delivered, true);
  assert.equal((await tick({video:{ssrc:456}})).video.delivered, false);
  assert.equal((await tick({video:{framesReceived:0}})).video.delivered, false);
  assert.equal((await tick({video:{framesDecoded:undefined}})).video.delivered, false);
  const previous = now;
  assert.equal((await tick({audio:{timestamp:timeOrigin + previous}})).audio.delivered, false);
  assert.equal((await tick({audio:{lastPacketReceivedTimestamp:timeOrigin + now - 5000}})).audio.delivered, false);
  pc.connectionState = 'disconnected';
  const disconnected = await tick();
  assert.equal(disconnected.video.delivered || disconnected.audio.delivered, false);
  pc.connectionState = 'connected';
  await tick();
  assert.equal((await tick()).video.delivered, true);
  observer.disable('audio');
  assert.equal(closed, 1);
  assert.equal(sink.srcObject, null);
  assert.equal(tracks.audio.readyState, 'ended');
  assert.equal(tracks.video.readyState, 'live');
  const videoOnly = await tick();
  assert.equal(videoOnly.audio.state, 'off');
  assert.equal(videoOnly.video.delivered, true);
  let resolve;
  const saved = report;
  report = new Promise(r => { resolve = r; });
  const pending = tick({hang:true});
  await tick({hang:true});
  assert.equal((await tick({hang:true})).video.delivered, false);
  const last = returned;
  authorized = false;
  resolve(saved);
  await pending;
  assert.equal(returned, last);
  assert.equal(video.srcObject, null);
  assert.equal(nextFrame, null);
  assert.equal(timers.size, 0);
  assert.equal(tracks.video.readyState, 'ended');
  observer.close();
  assert.equal(closed, 1);
  authorized = true;
  tracks.audio = track('audio');
  receivers[1] = {track:tracks.audio};
  const audioOnly = window.VP3PhoneEvidenceR7.create({...config, video:null});
  assert.equal(audioOnly.attach(event(receivers[1])), true);
  const beforeHidden = returned;
  document.hidden = true;
  document.dispatchEvent(new Event('visibilitychange'));
  assert.equal(tracks.audio.readyState, 'ended');
  assert.equal(sink.srcObject, null);
  assert.equal(timers.size, 0);
  assert.equal(closed, 2);
  assert.equal(returned, beforeHidden);
  console.log('PASS receiver faults · session, track, counters, stalled presentation, concealment, mute, silence, clipping, gaps, delayed replies and release');
}
await faults();

const {chromium} = createRequire(import.meta.url)(process.env.VP3_PLAYWRIGHT_MODULE || 'playwright');
const browser = await chromium.launch({headless:true, executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
  args:['--allow-loopback-in-peer-connection','--use-fake-device-for-media-stream','--use-fake-ui-for-media-stream']});
try {
  const page = await browser.newPage();
  const errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.route('**/*', route => route.fulfill({contentType:'text/html', body:'<video muted playsinline></video>'}));
  await page.context().grantPermissions(['camera','microphone']);
  await page.goto('http://127.0.0.1:4377/receiver');
  await page.addScriptTag({content:source});
  const result = await page.evaluate(async () => {
    const sender = new RTCPeerConnection(), pc = new RTCPeerConnection();
    const context = new AudioContext(), oscillator = context.createOscillator();
    const gain = context.createGain(), sink = context.createMediaStreamDestination();
    gain.gain.value = 0.1;
    oscillator.connect(gain).connect(sink);
    oscillator.start();
    const canvas = document.createElement('canvas'), ctx = canvas.getContext('2d');
    const paint = setInterval(() => {
      ctx.fillStyle = 'hsl(' + Math.floor(performance.now() % 360) + ',100%,50%)';
      ctx.fillRect(0, 0, canvas.width, canvas.height);
    }, 75);
    const camera = canvas.captureStream(16), video = document.querySelector('video');
    const samples = [], attached = [];
    const evidence = window.VP3PhoneEvidenceR7.create({pc, video, audio:true, session:'loopback',
      isCurrent:id => id === 'loopback', onUpdate:sample => samples.push(sample)});
    const candidates = [];
    const remote = new Map();
    for (const peer of [sender, pc]) {
      let ready;
      const pending = new Promise(resolve => { ready = resolve; });
      remote.set(peer, {pending, ready});
    }
    pc.ontrack = e => attached.push(evidence.attach(e));
    for (const peer of [sender, pc]) peer.onicecandidate = e => {
      const other = peer === pc ? sender : pc;
      if (e.candidate) candidates.push(remote.get(other).pending.then(() => other.addIceCandidate(e.candidate)));
    };
    try {
      sender.addTrack(camera.getVideoTracks()[0]);
      sender.addTrack(sink.stream.getAudioTracks()[0]);
      await sender.setLocalDescription(await sender.createOffer());
      await pc.setRemoteDescription(sender.localDescription);
      remote.get(pc).ready();
      await pc.setLocalDescription(await pc.createAnswer());
      await sender.setRemoteDescription(pc.localDescription);
      remote.get(sender).ready();
      const start = performance.now();
      while (performance.now() - start < 15000 && !samples.some(s => s.video.delivered && s.audio.delivered)) {
        await new Promise(r => setTimeout(r, 100));
        if (!candidates.length && sender.iceGatheringState === 'complete' && pc.iceGatheringState === 'complete') break;
      }
      await Promise.all(candidates);
      evidence.close();
      return {attached, candidates:candidates.length, last:samples.at(-1), stopped:!video.srcObject &&
        pc.getReceivers().every(receiver => receiver.track.readyState === 'ended')};
    } finally {
      evidence.close();
      pc.close();
      sender.close();
      camera.getTracks().forEach(t => t.stop());
      sink.stream.getTracks().forEach(t => t.stop());
      clearInterval(paint);
      oscillator.stop();
      await context.close();
    }
  });
  assert.deepEqual(errors, []);
  assert.deepEqual(result.attached, [true,true]);
  assert.ok(result.stopped);
  if (!result.candidates && process.platform !== 'win32' && !process.env.VP3_REQUIRE_PHONE_ICE) {
    console.log('UNVERIFIED receiver loopback · no ICE candidates on this host');
  } else {
    assert.ok(result.candidates && result.last?.audio.delivered && result.last.video.delivered, JSON.stringify(result));
    console.log('PASS real WebRTC loopback · synthetic video presented and synthetic audio decoded without speaker output');
  }
} finally {
  await browser.close();
}
