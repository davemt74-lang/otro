// Receiver-only measurements for one approved RTCPeerConnection. No capture, storage or signaling.
(() => {
  'use strict';
  const kinds = ['video', 'audio'];
  const freshMs = 2000;
  const valid = n => Number.isFinite(n) && n >= 0;
  const count = n => Number.isSafeInteger(n) && n >= 0;
  const seconds = ms => (ms / 1000).toFixed(1) + ' s';
  const metric = (n, unit) => valid(n) ? Math.round(n) + unit : 'unknown';
  const delta = (row, old, name) => count(row[name]) && count(old[name]) &&
    row[name] >= old[name] ? row[name] - old[name] : NaN;
  const item = (state, detail, fields = {}) =>
    ({state, detail, delivered:false, ageMs:null, ...fields});

  function network(report, row, old, elapsed) {
    const transport = report.get(row.transportId);
    const pair = report.get(transport?.selectedCandidatePairId);
    const types = [pair?.localCandidateId, pair?.remoteCandidateId].map(id => report.get(id)?.candidateType);
    const route = types.includes('relay') ? 'Relay' :
      types.every(t => ['host', 'srflx', 'prflx'].includes(t)) ? 'Direct' : 'Route unknown';
    const rtt = pair?.state === 'succeeded' && valid(pair.currentRoundTripTime) ?
      pair.currentRoundTripTime * 1000 : NaN;
    const emitted = delta(row, old, 'jitterBufferEmittedCount');
    const buffer = emitted > 0 && valid(row.jitterBufferDelay) && valid(old.jitterBufferDelay) ?
      1000 * (row.jitterBufferDelay - old.jitterBufferDelay) / emitted : NaN;
    const lost = Number.isSafeInteger(row.packetsLost) && Number.isSafeInteger(old.packetsLost) ?
      Math.max(0, row.packetsLost - old.packetsLost) : NaN;
    return [route, 'RTT ' + metric(rtt, ' ms'), 'jitter ' + metric(valid(row.jitter) ? row.jitter * 1000 : NaN, ' ms'),
      'buffer ' + metric(buffer, ' ms'), 'lost ' + metric(lost, '') + ' in ' + seconds(elapsed)].join(' · ');
  }

  // Pull a short window into a reusable scratch buffer. No Web Audio speaker connection.
  function makeMeter(ch) {
    const Context = window.AudioContext || window.webkitAudioContext;
    if (!Context) return;
    try {
      ch.context = new Context();
      ch.context.resume().catch(() => {});
      ch.analyser = ch.context.createAnalyser();
      ch.analyser.fftSize = 4096;
      ch.samples = new Float32Array(ch.analyser.fftSize);
    } catch { /* Decoded samples can still be checked via inbound-rtp. */ }
  }
  function meter(ch) {
    if (!ch.source || ch.context.state !== 'running' || ch.track.muted || !ch.track.enabled) return;
    const {analyser, samples} = ch;
    analyser.getFloatTimeDomainData(samples);
    let peak = 0, power = 0;
    for (let i = 0; i < samples.length; ++i) {
      peak = Math.max(peak, Math.abs(samples[i]));
      power += samples[i] * samples[i];
    }
    samples.fill(0);
    ch.peak = Math.max(ch.peak || 0, peak);
    ch.rms = Math.max(ch.rms || 0, Math.sqrt(power / samples.length));
  }

  function sound(ch, row, old) {
    const samples = delta(row, old, 'totalSamplesReceived');
    const concealed = delta(row, old, 'concealedSamples');
    // WebRTC counts synthesized samples in totalSamplesReceived. Concealment is not delivery.
    if (!valid(samples) || !valid(concealed)) return item('unknown', 'Audio sample counters unavailable');
    if (samples <= concealed) return item('stalled', 'Packets arrived without new decoded audio');
    const duration = valid(row.totalSamplesDuration) && valid(old.totalSamplesDuration) ?
      row.totalSamplesDuration - old.totalSamplesDuration : NaN;
    const energy = valid(row.totalAudioEnergy) && valid(old.totalAudioEnergy) ?
      row.totalAudioEnergy - old.totalAudioEnergy : NaN;
    const rms = valid(ch.rms) ? ch.rms : duration > 0 ? Math.sqrt(energy / duration) : NaN;
    const level = valid(rms) ? Math.min(100, Math.round(rms * 100)) : null;
    const peak = metric(valid(ch.peak) ? ch.peak * 100 : NaN, '%');
    const status = !valid(rms) ? 'unknown' : ch.peak >= 0.99 ? 'clipping' : rms < 0.005 ? 'silent' : 'signal';
    if (status === 'signal') ch.heard = true;
    if (status === 'silent' && ch.heard) ch.pause = true;
    const label = {unknown:'Decoded · Level unknown', clipping:'Decoded · Possible clipping',
      silent:'Decoded · Quiet', signal:'Decoded · Sound received'}[status];
    const change = ch.pause ? 'Pause detected' : ch.heard ? 'Pause briefly' : 'Speak briefly';
    return item(status, [label, 'level ' + metric(level, '%'), 'peak ' + peak,
      change, 'echo unverified'].join(' · '), {delivered:status === 'signal', level, decoded:true});
  }

  function watchFrames(ch, video, current) {
    if (!video.requestVideoFrameCallback) return;
    function frame(now, meta) {
      if (!ch.track || !current() || video.srcObject !== ch.stream) return;
      if (valid(meta.mediaTime) && valid(meta.presentationTime) && meta.mediaTime > ch.mediaTime &&
          meta.presentationTime > ch.presentation && now - meta.presentationTime < freshMs) {
        ch.presented++;
        ch.mediaTime = meta.mediaTime;
        ch.presentation = meta.presentationTime;
      }
      ch.frame = video.requestVideoFrameCallback(frame);
    }
    ch.frame = video.requestVideoFrameCallback(frame);
  }
  function picture(ch, row, old, elapsed, video) {
    const received = delta(row, old, 'framesReceived'), decoded = delta(row, old, 'framesDecoded');
    if (!valid(received) || !valid(decoded)) return item('unknown', 'Frame counters unavailable');
    if (!received || !decoded) return item('stalled', 'No new decoded video');
    if (!video.requestVideoFrameCallback) return item('unknown', 'Decoded · Presentation unverified');
    if (video.srcObject !== ch.stream || video.paused || ch.presented <= ch.lastPresented ||
        performance.now() - ch.presentation >= freshMs) return item('stalled', 'Video presentation stalled');
    return item('moving', ['Video received', metric(decoded * 1000 / elapsed, ' fps'),
      'dropped ' + metric(delta(row, old, 'framesDropped'), ''),
      'freezes ' + metric(delta(row, old, 'freezeCount'), '')].join(' · '), {delivered:true, decoded:true});
  }

  // Reset the baseline on every discontinuity. A slow, repeated or unrelated report
  // must never turn a prior good observation into a fresh result.
  function measure(ch, report, video, now) {
    const old = ch.previous;
    ch.previous = null;
    const track = ch.track;
    if (track.readyState !== 'live' || !track.enabled || track.muted) return item('muted', 'Muted or interrupted');
    const rows = [];
    report?.forEach(row => {
      if (row.type === 'inbound-rtp' && (row.kind || row.mediaType) === track.kind &&
          row.trackIdentifier === track.id) rows.push(row);
    });
    const row = rows[0], stamp = performance.timeOrigin + now;
    if (rows.length !== 1 || !row.id || !valid(row.timestamp) || row.timestamp > stamp + 100 ||
        stamp - row.timestamp >= freshMs) return item('unknown', 'Waiting for fresh receiver counters');
    if (valid(row.lastPacketReceivedTimestamp) && stamp - row.lastPacketReceivedTimestamp >= freshMs)
      return item('stalled', 'No fresh packets');
    ch.previous = row;
    const elapsed = row.timestamp - old?.timestamp;
    if (!old || row.id !== old.id || row.ssrc !== old.ssrc || !(elapsed > 0 && elapsed < freshMs))
      return item('checking', 'Checking this track');
    const packets = delta(row, old, 'packetsReceived');
    const result = !valid(packets) ? item('unknown', 'Packet counters unavailable') :
      !packets ? item('stalled', 'No new packets') : track.kind === 'audio' ?
      sound(ch, row, old) : picture(ch, row, old, elapsed, video);
    result.detail += ' · ' + network(report, row, old, elapsed);
    return result;
  }

  function create({pc, session, video, audio, isCurrent, onUpdate}) {
    if (!pc || typeof session !== 'string' || !session || (!video && audio !== true) ||
        video?.srcObject || typeof isCurrent !== 'function' || typeof onUpdate !== 'function')
      throw Error('One approved receiver required');
    let closed = false, busy = false, lastRead = 0, lastReport = 0;
    const started = performance.now();
    const channels = {video:{active:!!video}, audio:{active:audio === true}};
    const current = () => {
      try { return !closed && !document.hidden && isCurrent(session) === true; }
      catch { return false; }
    };
    if (!current()) throw Error('Receiver unavailable');
    if (channels.audio.active) makeMeter(channels.audio);

    function release(kind) {
      const ch = channels[kind];
      if (!ch?.active) return;
      ch.active = false;
      if (kind === 'video') {
        if (ch.frame != null) video.cancelVideoFrameCallback?.(ch.frame);
        if (ch.stream && video.srcObject === ch.stream) {
          video.pause();
          video.srcObject = null;
        }
      } else {
        if (ch.sink) {
          ch.sink.pause();
          ch.sink.srcObject = null;
        }
        ch.source?.disconnect();
        ch.analyser?.disconnect();
        ch.samples?.fill(0);
        ch.context?.close().catch(() => {});
      }
      ch.track?.stop();
      channels[kind] = {active:false};
    }
    function close() {
      if (closed) return;
      closed = true;
      clearInterval(timer);
      clearInterval(meterTimer);
      document.removeEventListener('visibilitychange', visibility);
      window.removeEventListener('pagehide', close);
      kinds.forEach(release);
    }
    function visibility() { if (document.hidden) close(); }
    function publish(report) {
      if (!current()) return close();
      const now = performance.now();
      lastReport = now;
      const output = {sync:'Sync unverified · No common clock', elapsedMs:Math.round(now - started)};
      for (const kind of kinds) {
        const ch = channels[kind];
        if (!ch.track) {
          output[kind] = ch.active ? item('waiting', 'Waiting for track') : item('off', 'Off');
          continue;
        }
        const result = measure(ch, report, video, now);
        ch.lastPresented = ch.presented;
        ch.peak = ch.rms = null;
        if (!result.decoded && ch.decoding) ch.gaps++;
        ch.decoding = !!result.decoded;
        if (ch.decoding) ch.lastDecoded = now;
        if (ch.lastDecoded != null) {
          result.ageMs = Math.round(now - ch.lastDecoded);
          result.detail += ' · ' + (result.ageMs ? 'last received ' + seconds(result.ageMs) + ' ago' : 'now') +
            ' · gaps ' + ch.gaps;
        }
        output[kind] = result;
      }
      onUpdate(output);
    }
    async function poll() {
      if (!current()) return close();
      if (busy) {
        if (performance.now() - lastReport >= freshMs) publish(null);
        return;
      }
      busy = true;
      lastRead = performance.now();
      let report = null;
      try {
        if (pc.connectionState === 'connected') report = await pc.getStats();
      } catch { /* No fresh evidence. */ }
      busy = false;
      if (!current()) return close();
      publish(pc.connectionState === 'connected' && performance.now() - lastRead < freshMs ? report : null);
    }
    function attach(event) {
      const {track, receiver, target} = event || {};
      if (!current() || target !== pc || !kinds.includes(track?.kind) || !track.id ||
          receiver?.track !== track || !pc.getReceivers().includes(receiver) || track.readyState !== 'live') return false;
      const ch = channels[track.kind];
      if (!ch.active || ch.track) return false;
      Object.assign(ch, {track, stream:new MediaStream([track]), presented:0, lastPresented:0,
        presentation:-1, mediaTime:-1, gaps:0});
      if (track.kind === 'video') {
        video.muted = true;
        video.playsInline = true;
        video.srcObject = ch.stream;
        watchFrames(ch, video, current);
        video.play().catch(() => {});
      } else {
        // Chromium requires a media sink to advance remote audio samples. Keep
        // this element detached, doubly silenced and unavailable to remote playback.
        ch.sink = document.createElement('audio');
        ch.sink.muted = ch.sink.defaultMuted = ch.sink.disableRemotePlayback = true;
        ch.sink.volume = 0;
        ch.sink.srcObject = ch.stream;
        ch.sink.play().catch(() => {});
        if (!ch.analyser) return true;
        try {
          ch.source = ch.context.createMediaStreamSource(ch.stream);
          ch.source.connect(ch.analyser);
        } catch { ch.source = null; }
      }
      return true;
    }
    const timer = setInterval(poll, 1000);
    const meterTimer = audio === true ? setInterval(() => {
      if (!current()) return close();
      meter(channels.audio);
    }, 80) : null;
    document.addEventListener('visibilitychange', visibility);
    window.addEventListener('pagehide', close);
    return Object.freeze({attach, disable:kind => { if (kinds.includes(kind)) release(kind); }, close});
  }
  window.VP3PhoneEvidenceR7 = Object.freeze({create});
})();
