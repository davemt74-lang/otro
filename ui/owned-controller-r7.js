// An opaque sandbox offers one private port to its trusted parent.
// This panel has no owner credentials or network access.
(() => {
  'use strict';
  if (window === window.top) return;
  const el = id => document.getElementById(id);
  const {port1:port, port2} = new MessageChannel();
  let seq = 0, pending = false, playing = false, poll, session;
  const buttons = [...document.querySelectorAll('button')];
  function send(action) {
    if (!session || pending) return;
    clearTimeout(poll);
    for (const b of buttons) b.disabled = true;
    pending = true;
    const message = {v:1, session, seq:++seq, action};
    if (action === 'seek') message.ms = 0;
    port.postMessage(JSON.stringify(message));
  }
  port.onmessage = ({data}) => {
    if (data.v !== 1 || data.end) {
      clearTimeout(poll);
      for (const b of buttons) b.disabled = true;
      el('message').textContent = 'Session closed';
    } else if (!session && data.session) {
      session = data.session;
      send('status');
    } else if (pending && data.seq === seq) {
      pending = false;
      playing = data.playing === true;
      el('message').textContent = playing ? 'Playing' : 'Paused';
      el('play').textContent = playing ? 'Pause' : 'Play';
      for (const b of buttons) b.disabled = false;
      poll = setTimeout(() => send('status'), 1000);
    }
  };
  for (const b of buttons) b.onclick = () => send(b.id === 'play' && playing ? 'pause' : b.id);
  window.addEventListener('pagehide', () => port.close(), {once:true});
  parent.postMessage('vp3-controller-ready-v1', '*', [port2]);
})();
