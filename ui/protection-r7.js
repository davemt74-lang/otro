// A local owner view. Metadata and one-use tickets are kept only in this page.
(() => {
  'use strict';
  const el = suffix => document.getElementById('protection' + suffix);
  const panel = document.getElementById('protectionR7');
  if (!panel) return;
  const button = action => panel.querySelector('[data-check="' + action + '"]');
  const unknown = 'Unknown';
  const count = n => Number.isSafeInteger(n) && n >= 0;
  const date = t => count(t) ? new Date(t * 1000).toLocaleString() : unknown;
  const space = n => !count(n) ? unknown : n>0 && n<107374183 ? '<0.1 GiB' : (n / 1073741824).toFixed(1) + ' GiB';
  const states = {unknown, unprotected:'Unprotected', verification_required:'Verification required',
    setting_up:'Setting up', degraded:'Degraded', rebuilding:'Rebuilding'};
  const levels = {unconfigured:'None', local:'Standard · local only', protected:'Protected', maximum:'Maximum'};
  const workerActions = ['backup', 'verify', 'preview'];
  let current, expires, timer, flight, epoch = 0, waiting, scan;
  const review = (title, body, drive=false) => {
    el('Review').hidden = false;
    el('ReviewTitle').textContent = title;
    el('ReviewText').textContent = body;
    el('Drive').hidden = !drive;
  };
  const clearReview = () => {
    el('Review').hidden = true;
    el('ReviewTitle').textContent = el('ReviewText').textContent = '';
    el('Letter').value = '';
    el('Drive').hidden = true;
  };
  const display = (id, values) => {
    const list = document.createDocumentFragment();
    for (const [name, value] of values) {
      const label = document.createElement('dt'), field = document.createElement('dd');
      label.textContent = name;
      field.textContent = value;
      list.append(label, field);
    }
    el(id).replaceChildren(list);
  };
  function controls() {
    const disabled = Boolean(flight || !current);
    el('Letter').disabled = disabled;
    for (const action of ['inspect','replace','drive', ...workerActions]) {
      button(action).disabled = disabled || (action==='drive' && !el('Letter').value) ||
        (workerActions.includes(action) && (!current?.ticket || !!waiting || current.worker !== 'ready'));
    }
    button('status').disabled = !!flight;
  }
  function paint(v = {}) {
    const valid = v.proof_seconds === 20 && count(v.checked_at) &&
      Date.now() >= v.checked_at*1000 && Date.now() < (v.checked_at+v.proof_seconds)*1000;
    current = valid ? v : null;
    if (!valid) v = {};
    const age = count(v.backup_age_seconds) ? v.backup_age_seconds + Math.floor((Date.now()-v.checked_at*1000)/1000) : null;
    el('State').textContent = states[v.state] || unknown;
    el('Level').textContent = 'Selected level · ' + (levels[v.level] || unknown);
    el('Next').textContent = !valid || v.state==='unknown' ? 'Refresh to verify local access and storage.' :
      v.level === 'unconfigured' ? 'Private storage is not set up. Choose Protect my data to check drive requirements.' :
      v.state==='verification_required' || v.pending ? 'Keep original files. Check the owner key, required copies and pending saves before making changes.' :
      v.worker==='busy' ? 'The local recovery worker is checking the private store.' :
      v.worker!=='ready' ? 'Start the private checkpoint worker from the owner terminal to back up or verify your data.' :
      age>300 ? 'Recovery coverage is overdue. Request a backup and keep your originals until verification finishes.' :
      'The local store holds one copy. Independent backups can recover earlier versions. Drive failure may still lose recent changes.';
    const lastCheck = ({attention:'Needs attention',no_reported_faults:'No fault reported'})[scan?.health];
    display('Storage', [
      ['Location', v.level === 'local' ? 'Local private store' : unknown],
      ['Readable copies', count(v.copies) && count(v.required) ? v.copies+' of '+v.required : unknown],
      ['Available space', space(v.free_bytes)],
      ['Last drive check', valid && lastCheck ? lastCheck+' · '+date(scan.checked_at) : unknown],
      ['Repair progress', !valid ? unknown : v.repair?.phase==='verified' ? 'Rebuild verified' :
        v.repair?.phase==='restricted' ? 'Local review required' :
        count(v.repair?.copied) && count(v.repair?.records) ? v.repair.copied+' of '+v.repair.records+' records' : 'No verified rebuild']
    ]);
    display('History', [
      ['Latest backup', date(v.last_backup)], ['Recoverable through', date(v.covered_at)],
      ['Exposure', count(age) ? Math.floor(age/60)+'m '+age%60+'s'+(age>300?' · overdue':'') : unknown],
      ['Changes since verified point', count(v.uncovered) ? String(v.uncovered) : unknown],
      ['Missed five-minute windows', count(v.missed_windows) ? String(v.missed_windows) : unknown],
      ['Off-site receipt', valid ? 'Unverified' : unknown], ['Single-drive loss', valid ? 'No guarantee' : unknown]
    ]);
    display('Restore', [
      ['Records compared', date(v.restore_check_at)],
      ['Isolated read', date(v.verified_at)], ['Read duration', count(v.verify_ms) ? v.verify_ms+' ms' : unknown],
      ['Essential access', count(v.repair?.essential_ms) ? v.repair.essential_ms+' ms' : unknown],
      ['Writes restored', count(v.repair?.writes_ms) ? v.repair.writes_ms+' ms' : unknown],
      ['Rebuild duration', count(v.repair?.rebuild_ms) ? v.repair.rebuild_ms+' ms' : unknown],
      ['Full restore time', unknown], ['Music recovery kit', valid ? 'Separate check required' : unknown],
      ['Checkpoint worker', ({ready:'Ready',busy:'In progress',unavailable:'Unavailable'})[v.worker] || unknown]
    ]);
    controls();
  }
  function lock() {
    epoch++;
    clearTimeout(timer);
    clearTimeout(expires);
    flight?.abort();
    flight = current = waiting = scan = null;
    el('Message').textContent = '';
    clearReview();
    paint();
  }
  const post = async (body, signal) => {
    const response = await fetch('/api/v1/control/protection-r7', {
      method:'POST', credentials:'same-origin', cache:'no-store', redirect:'error', signal,
      headers:{'Content-Type':'application/json','X-VP3-Local':'protection-r7'},
      body:JSON.stringify(body)
    });
    if (!response.ok) throw Error('Closed');
    return response.json();
  };
  function completed(view) {
    if (!waiting) return;
    if (view.completed===waiting.ticket) {
      const action = waiting.action;
      waiting = null;
      if (action==='preview') {
        const p = view.preview;
        review('Restore preview · private records', p ?
          p.unchanged+' records match. Keep '+p.newer+' newer or different local records. Exclude '+p.excluded+
          ' withdrawn or absent records. Matching records contain '+p.attachment_count+
          ' attachments. Activation requires a separate local owner decision. No data was replaced.' :
          'The source changed. Recheck both versions. No data was replaced.');
        el('Message').textContent = '';
      } else el('Message').textContent = action==='backup' ? 'New recovery point verified using the owner kit.' :
        'Isolated recovery read completed. Your active records are unchanged.';
    } else if (view.worker !== 'busy' || Date.now()-waiting.at>=20000) {
      waiting = null;
      el('Message').textContent = 'Completion unverified. Refresh before retrying. Keep your originals.';
    }
  }
  async function check(action='status') {
    if (flight || document.hidden) return;
    const token = epoch;
    clearTimeout(timer);
    if (!current) el('Message').textContent = '';
    const ctl = flight = new AbortController();
    const timeout = setTimeout(()=>ctl.abort(), ['inspect','drive'].includes(action) ? 145000 : 18000);
    controls();
    try {
      if (action!=='status') {
        if (!current) throw Error('Expired');
        if (action!=='drive') clearReview();
        el('Message').textContent = '';
      }
      if (action==='replace') {
        review('Drive replacement preview', 'Select the intended volume. Erasing a drive can destroy all its files. This check only reads the disk map. An approved spare and a separate local decision are required before replacement.', true);
      } else if (action==='inspect' || action==='drive') {
        el('Message').textContent = 'Reading the local disk map. This may take up to two minutes.';
        const letter = el('Letter').value;
        const result = await post(action==='drive'?{action,letter}:{action},ctl.signal);
        if (token!==epoch) return;
        scan = result;
        el('Message').textContent = '';
        if (action==='inspect') {
          review('Protection eligibility', (result.available && count(result.candidate_count) ?
            result.candidate_count+' unused drive candidates found. Qualification is still required. ' :
            'Drive independence could not be verified. ')+
            'Protected requires two independent local drives and verified writes. Keep version history and the owner kit on separate storage. Maximum also needs an independent off-site destination. Extra drives, capacity and off-site transfer may cost money. No settings were changed.');
        } else {
          review('Drive '+letter+' · inspection only', (result.overlaps ?
            'This drive shares active or system storage. Do not use it for replacement.' :
            count(result.target_free) ? space(result.target_used)+' used on this volume, '+space(result.target_free)+
            ' free. All partitions and files on the physical drive could be lost. The drive remains unapproved.' :
            'Drive identity is unverified. Leave the disk in place.')+' No replacement or erasure occurred.', true);
        }
      } else if (workerActions.includes(action)) {
        const ticket = current.ticket;
        if (!ticket || waiting) throw Error('Inactive');
        const result = await post({action,ticket},ctl.signal);
        if (token!==epoch) return;
        if (!result.queued) throw Error('Unconfirmed');
        waiting = {ticket,action,at:Date.now()};
        el('Message').textContent = 'Requested. Waiting for the owner worker to verify the result.';
      }
      const v = await post({action:'status'},ctl.signal);
      if (token!==epoch) return;
      paint(v);
      if (!current) throw Error('Stale');
      if (!v.preview && el('ReviewTitle').textContent.startsWith('Restore preview')) clearReview();
      if (!waiting && v.worker!=='ready') el('Message').textContent = '';
      completed(v);
      clearTimeout(expires);
      expires = setTimeout(() => {
        current = waiting = scan = null;
        clearReview();
        el('Message').textContent = '';
        paint();
      }, Math.max(1,(v.checked_at+v.proof_seconds)*1000-Date.now()));
    } catch {
      if (token!==epoch) return;
      lock();
      el('Message').textContent = 'Check unavailable. Keep all copies and refresh from the local owner session.';
    } finally {
      clearTimeout(timeout);
      if (token===epoch) {
        flight = null;
        controls();
        timer = setTimeout(()=>check(),waiting ? 2000 : 10000);
      }
    }
  }
  for (let n=65;n<=90;n++) el('Letter').add(new Option(String.fromCharCode(n),String.fromCharCode(n)));
  el('Letter').addEventListener('change',()=>{
    review('Drive replacement preview', 'Check this volume before proceeding. Keep all original drives and files in place.', true);
    controls();
  });
  panel.querySelectorAll('[data-check]').forEach(b=>b.addEventListener('click',()=>check(b.dataset.check)));
  window.addEventListener('pagehide',lock);
  window.addEventListener('pageshow',event=>{ if (event.persisted) check(); });
  document.addEventListener('visibilitychange',()=>document.hidden?lock():check());
  check();
})();
