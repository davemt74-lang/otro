(() => {
  'use strict';
  if (window !== window.top || location.protocol !== 'http:' ||
      !['127.0.0.1','localhost'].includes(location.hostname)) return;
  const el = id => document.getElementById(id);
  const note = text => { el('message').textContent = text; };
  const url = '/api/v1/control/owned-music-r7';
  const reasons = {
    trust_required: 'This build needs the approved publisher and purchase keys. Keep the original file and listener backup.',
    denied: 'Open Music from the local HomeServer owner session.',
    loading: 'Another copy is being checked.',
    unsupported: 'This file needs a different reader.',
    invalid_root: 'The file or its license failed verification. Keep the original and check another copy.',
    incomplete: 'This copy is incomplete. Only verified tracks and extras are available.',
    locked: 'Check the listener backup and its unlock secret.',
    stale: 'The listener changed. Refresh Music to reconnect.',
    output_uncertain: 'Output changed or stopped. Choose a position and press Play to continue.',
    microphone: 'Paused while the microphone is in use.',
    claim_needed: 'This copy requires its first claim from the seller.',
    damaged_track: 'This track could not be verified. Other intact tracks remain available.',
    evidence_unavailable: 'Credits require a verified correction history.',
    space_required: 'More temporary storage is needed. Keep your originals.',
    view_changed: 'The track changed. Check the current position before trying again.',
    choose_position: 'Choose a position or select Restart.',
    unavailable: 'Unable to open this item. Keep the original copy.'
  };
  const fail = e => note(reasons[e.message] || reasons.unavailable);
  async function request(body, open = false) {
    const res = await fetch(url + (open ? '/open' : ''), {
      method:'POST', credentials:'same-origin', cache:'no-store', redirect:'error',
      headers:{'X-VP3-Local':'owned-music-r7','Content-Type':open ? 'application/octet-stream' : 'application/json'},
      body:open ? body : JSON.stringify(body)
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || 'denied');
    return data;
  }
  const pairs = entries => entries.map(([key, value]) => key + ' · ' + value).join('\n');
  const clock = s => Math.floor(s/60) + ':' + String(Math.floor(s%60)).padStart(2,'0');
  let state, pending = false, drag = false, dragEpoch, tabVersion = 0, cues = [], timer, queued;
  function button(name, action) {
    const b = document.createElement('button');
    b.textContent = name;
    b.onclick = action;
    return b;
  }
  function clearPanel() {
    tabVersion++;
    cues = [];
    for (const id of ['content','release','artist','tabs','details','tracks']) el(id).replaceChildren();
    el('active').hidden = true;
  }
  async function show(index, slide = 0) {
    const version = ++tabVersion;
    const panel = el('content');
    cues = [];
    panel.replaceChildren();
    try {
      const row = await request({ticket:state.ticket, action:'tab', track:state.track, index, slide});
      if (version !== tabVersion) return;
      if (row.image) {
        const img = document.createElement('img');
        img.alt = row.alt;
        img.src = 'data:image/png;base64,' + row.image;
        panel.append(img, row.caption || '');
        if (row.count > 1) panel.append(button('Next picture', () => show(index, (slide+1)%row.count)));
      } else if (row.cues) {
        cues = row.cues;
        updateTime();
      } else panel.textContent = row.text || pairs(row.pairs);
    } catch (e) { if (version === tabVersion) fail(e); }
  }
  function updateTime() {
    const {sample, length, rate} = state;
    el('time').textContent = clock(sample/rate) + ' / ' + clock(length/rate);
    if (!drag) {
      el('seek').max = length-1;
      el('seek').value = Math.min(sample, length-1);
    }
    if (cues.length) el('content').textContent = cues.find(([a,b]) => a <= sample && sample < b)?.[2] || '';
  }
  async function display(next) {
    if (next.state === 'empty') {
      clearPanel();
      state = next;
      el('open').hidden = false;
      el('unlock').disabled = !next.configured;
      note(next.configured ? 'Use once · Files remain on this computer.' : reasons.trust_required);
      return;
    }
    if (state?.ticket && state.ticket !== next.ticket) {
      clearPanel();
      throw new Error('stale');
    }
    if (!state?.ticket || next.track !== state.track || el('active').hidden) {
      clearPanel();
      const data = await request({action:'describe',ticket:next.ticket,track:next.track});
      el('artist').textContent = data.artist;
      el('release').textContent = data.title;
      el('details').textContent = [data.edition, data.released, data.language, data.explicit && 'Explicit',
        'Edition approved ' + new Date(1000*data.approved).toLocaleDateString(),
        data.gap && 'Recording evidence incomplete.', next.incomplete ? reasons.incomplete : 'Checked locally.'
      ].filter(Boolean).join(' · ');
      for (const fact of data.evidence) {
        const intervals = fact.scope?.map(([a,b]) => a + '–' + b).join(', ') || 'Timing unknown';
        const row = document.createElement('p');
        row.textContent = [fact.result, fact.role, fact.credit, fact.part ? 'One part' : 'Recording',
          'Sample ranges ' + intervals, 'Issuer ' + fact.issuer, new Date(1000*fact.as_of).toLocaleDateString(),
          fact.method, fact.policy, ...fact.limits].filter(Boolean).join(' · ');
        el('details').append(row);
      }
      const options = data.tracks.map((t, i) => {
        const opt = new Option((i+1) + '. ' + t.title, String(i));
        opt.disabled = !t.enabled;
        return opt;
      });
      el('tracks').replaceChildren(...options);
      el('tracks').value = next.track;
      for (const id of ['play','back','loop','seek']) el(id).disabled = !data.tracks[next.track].enabled;
      if (data.cover) el('tabs').append(button('Cover', () => show('cover')));
      if (data.description) el('tabs').append(button('About', () => show('description')));
      data.tabs.forEach((label, i) => el('tabs').append(button(label, () => show(i))));
      el('content').textContent = pairs(data.custom);
      el('open').hidden = true;
      el('active').hidden = false;
      note(next.incomplete ? reasons.incomplete : 'Unlocked for this session · PC output only');
    }
    if (next.reason || state?.reason) note(reasons[next.reason] || 'Unlocked for this session · PC output only');
    state = next;
    el('play').textContent = state.requested ? 'Pause' : 'Play';
    el('loop').setAttribute('aria-pressed', String(state.repeat));
    updateTime();
  }
  function refresh() {
    clearTimeout(timer);
    timer = setTimeout(() => run({action:'status'}), 400);
  }
  async function run(body, open = false) {
    if (pending) {
      // A poll must never swallow a pause, seek or lock action.
      if (!open && body.action !== 'status' && queued?.action !== 'close') queued = body;
      return;
    }
    pending = true;
    clearTimeout(timer);
    try {
      const next = await request(body, open);
      await display(next.state === 'empty' && !('configured' in next) ? await request({action:'status'}) : next);
      if (next.ticket) refresh();
    } catch (e) {
      if (e.message === 'denied' || e.message === 'stale') clearPanel();
      else if (state?.ticket) refresh();
      fail(e);
    } finally {
      pending = false;
      const command = queued;
      queued = null;
      if (command && command.ticket === state?.ticket) run(command);
    }
  }
  function command(action, value = null, epoch = state?.epoch) {
    if (state?.ticket) run({action, value, epoch, ticket:state.ticket});
  }
  document.querySelector('form').onsubmit = event => {
    event.preventDefault();
    const media = el('media').files[0], backup = el('backup').files[0];
    const secret = el('secret').value;
    event.target.reset();
    if (!media.size || media.size > 268435456) return note(reasons.invalid_root);
    if (backup.size > 512 || !backup.size || !/^[A-Za-z0-9_-]{43}$/.test(secret))
      return note(reasons.locked);
    note('Checking the license and protected audio…');
    run(new Blob([new Uint8Array([backup.size >> 8, backup.size & 255]), secret, backup, media]), true);
  };
  el('tracks').onchange = () => command('select', Number(el('tracks').value));
  el('play').onclick = () => command(el('play').textContent === 'Play' ? 'play' : 'pause');
  el('back').onclick = () => command('seek', 0);
  el('close').onclick = () => command('close');
  el('loop').onclick = () => command('repeat', !state.repeat);
  el('seek').oninput = () => { if (!drag) dragEpoch = state.epoch; drag = true; };
  el('seek').onchange = () => { drag = false; command('seek', Number(el('seek').value), dragEpoch); };
  run({action:'status'});
})();
