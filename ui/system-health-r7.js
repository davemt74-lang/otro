// A visible local owner page reads one bounded projection. No command tickets or persistent client state.
(() => {
  'use strict';
  const byId = id => document.getElementById(id);
  const check = byId('check');
  const unknown = 'Unknown';
  const valid = n => Number.isSafeInteger(n) && n >= 0;
  const count = n => valid(n) ? String(n) : unknown;
  const duration = n => valid(n) ? n + ' ms' : unknown;
  const size = n => !valid(n) ? unknown : n > 0 && n < 1048576 ? '<1 MiB' : n < 2147483648 ?
    Math.floor(n / 1048576) + ' MiB' : (n / 1073741824).toFixed(1) + ' GiB';
  const date = (n, at) => valid(n) && n > 0 && n <= at ? new Date(n * 1000).toLocaleString() : unknown;
  const label = (key, choices) => typeof key === 'string' && Object.hasOwn(choices, key) ? choices[key] : unknown;
  const text = (id, value) => {
    if (byId(id).textContent !== value) byId(id).textContent = value;
  };
  function rows(id, data) {
    const list = byId(id);
    // Retain stable labels, selection and screen-reader focus while the age advances.
    if (!list.childElementCount) {
      for (const [title] of data) {
        const name = document.createElement('dt');
        name.textContent = title;
        list.append(name, document.createElement('dd'));
      }
    }
    data.forEach(([, value, warning], index) => {
      const result = list.children[2 * index + 1];
      if (result.textContent !== value) result.textContent = value;
      result.classList.toggle('warning', !!warning);
    });
  }
  function summary(title, advice) {
    text('headline', title);
    text('advice', advice);
  }
  const below = (bytes, mib) => valid(bytes) && bytes < mib * 1048576;
  function limits(resources) {
    const messages = [];
    if (below(resources.disk_free_bytes, 128)) {
      messages.push('Free space is below the 128 MiB base reserve. Defer optional work and keep all recovery copies.');
    }
    const low = mib => below(resources.available_bytes, mib) || below(resources.commit_free_bytes, mib);
    if (low(1408)) {
      messages.push('Pause the R2 media test. Available memory or commit headroom is below the 1,408 MiB stop limit.');
    } else if (low(2048)) {
      messages.push('Defer starting the R2 media test. It requires 2,048 MiB each of available memory and commit headroom.');
    }
    text('limits', messages.join(' '));
    byId('limits').hidden = !messages.length;
  }
  function render(view = {}) {
    const s = view.storage || {}, r = view.resources || {}, repair = s.repair || {};
    const at = view.checked_at;
    const pending = s.save === 'pending' || (valid(s.pending_count) && s.pending_count > 0);
    const matching = valid(s.copies) && (s.required === 1 || s.required === 2) && s.copies <= s.required;
    const limited = s.state === 'degraded' || (matching && s.copies < s.required);
    const exposure = ['current', 'due_soon', 'overdue'].includes(s.backup) &&
      valid(s.covered_at) && s.covered_at > 0 && s.covered_at <= at ?
      Math.floor(Date.now() / 1000) - s.covered_at : null;
    const overdue = exposure > 300 || s.backup === 'overdue';
    const due = overdue || exposure >= 240 || s.backup === 'due_soon';
    const phase = label(repair.phase, {degraded:'Degraded', restricted:'Review required',
      remote_wait:'Waiting for remote', rebuilding:'Copying records', staged:'Staged',
      committed:'Commit recorded', verified:'Rebuild verified'});
    const state = label(s.state, {unprotected:'Unprotected', verification_required:'Verification required',
      degraded:'Degraded', rebuilding:'Rebuilding'});
    text('observed', date(at, at));
    rows('storage', [
      ['Selected level', label(s.level, {unconfigured:'Not configured', local:'Standard', protected:'Protected'})],
      ['Protection status', state, limited || s.state === 'unprotected'],
      ['Matching drive metadata', matching ? s.copies + ' of ' + s.required : unknown, limited],
      ['Latest save', label(s.save, {none:'No saves yet', pending:'Pending', saved_locally:'Saved locally',
        saved_protected:'Saved protected'}), pending],
      ['Pending changes', count(s.pending_count), pending],
      ['Zero-loss guarantee', 'Not certified']
    ]);
    rows('backup', [
      ['Source age', exposure === null ? unknown : Math.floor(exposure / 60) + 'm ' + exposure % 60 +
        's' + (overdue ? ' · Overdue' : due ? ' · Due soon' : ''), due],
      ['Recoverable through', date(s.covered_at, at)],
      ['Latest backup', date(s.last_backup, at)],
      ['Newer changes', count(s.uncovered)],
      ['Missed windows', count(s.missed_windows)],
      ['Checkpoint worker', label(s.worker, {ready:'Ready', busy:'In progress', unavailable:'Unavailable'})],
      ['Off-site coverage', 'Unverified']
    ]);
    rows('recovery', [
      ['Records compared', date(s.restore_check_at, at)],
      ['Last isolated read', date(s.verified_at, at)],
      ['Read duration', duration(s.verify_ms)],
      ['Last repair state', phase],
      ['Records copied', valid(repair.copied) && valid(repair.records) && repair.copied <= repair.records ?
        repair.copied + ' of ' + repair.records : unknown],
      ['Essential access', duration(repair.essential_ms)],
      ['Protected writes restored', duration(repair.writes_ms)],
      ['Rebuild duration', duration(repair.rebuild_ms)],
      ['Last full restore', unknown]
    ]);
    limits(r);
    const drive = valid(r.drive_checked_at) && r.drive_checked_at <= at &&
      Math.floor(Date.now() / 1000) - r.drive_checked_at < 300 ?
      label(r.drive_health, {attention:'Needs attention', no_reported_faults:'No fault reported'}) : unknown;
    rows('resources', [
      ['HomeServer version', typeof view.version === 'string' && /^\d+(?:\.\d+){1,3}$/.test(view.version) ?
        view.version : unknown],
      ['CPU load', valid(r.cpu_percent) && r.cpu_percent <= 100 ? r.cpu_percent + '%' : unknown],
      ['Available memory', size(r.available_bytes), below(r.available_bytes, 2048)],
      ['Commit headroom', size(r.commit_free_bytes), below(r.commit_free_bytes, 2048)],
      ['Data volume free', size(r.disk_free_bytes), below(r.disk_free_bytes, 128)],
      ['Last drive check', drive === unknown ? 'Not measured' :
        drive + ' · ' + date(r.drive_checked_at, at), drive === 'Needs attention'],
      ['Temperature', 'Not measured']
    ]);
    if (view.status !== 'ready') return;
    if (repair.phase === 'restricted') {
      summary('Recovery needs review', 'Keep all copies. Review recovery on this computer before making any changes.');
    } else if (s.state === 'rebuilding') {
      summary('Rebuild in progress', 'Leave the drives connected. Keep the originals of all pending changes.');
    } else if (limited) {
      summary('Storage needs attention', 'Keep all copies. Check storage and pending saves on this computer before changing drives.');
    } else if (drive === 'Needs attention') {
      summary('Review the last drive check', 'Keep the originals and review Data Protection & Recovery before making storage changes.');
    } else if (pending) {
      summary('Changes are pending', 'Keep the original files until HomeServer confirms the save.');
    } else if (overdue || due) {
      summary(overdue ? 'Backup coverage is overdue' : 'Backup coverage is due soon',
        'Check the independent backup and checkpoint worker. Keep the originals until verification finishes.');
    } else if (s.level === 'unconfigured') {
      summary('Private storage is not set up', 'Check drive requirements in Data Protection & Recovery before relying on protected saves.');
    } else if (s.state === 'unprotected') {
      summary('Local saves are unprotected', 'A drive failure can lose recent changes. Keep a separate verified backup.');
    } else if (s.state === 'verification_required') {
      summary('Protection needs verification', 'Review the save receipt and backup age. Matching drive indexes alone cannot establish zero loss.');
    } else {
      summary('Storage status is unknown', 'No current storage evidence is available. Keep all copies.');
    }
  }

  let suspended = false, locked = false, flight, poll, watch, expiry;
  function clear(title, advice = 'Keep your original files until protection can be verified.') {
    clearInterval(watch);
    clearTimeout(expiry);
    window.VP3PhoneReceiverR7?.availability(false);
    render();
    summary(title, advice);
  }
  function hide() {
    suspended = true;
    clearTimeout(poll);
    flight?.abort();
    flight = null;
    check.disabled = true;
    clear(locked ? 'Local owner access required' : 'Local report hidden');
    text('refresh', locked ? 'Reopen from the owner session' : 'Checks paused');
  }
  function revoke() {
    locked = true;
    hide();
  }
  function display(v) {
    if (v?.status === 'recovery') return clear('Recovery takes priority', 'Checks are paused. Keep all copies and let recovery finish.');
    if (v?.status === 'starting') return clear('Waiting for a local report');
    if (v?.status !== 'ready' || !valid(v.checked_at) || !valid(v.proof_seconds) ||
        v.proof_seconds < 1 || v.proof_seconds > 15 ||
        v.storage?.zero_loss_certified !== false) return clear('Local evidence is unavailable');
    const wall = Date.now(), start = performance.now(), remaining = (v.checked_at + v.proof_seconds) * 1000 - wall;
    if (remaining <= 0 || remaining > v.proof_seconds * 1000) return clear('Local evidence has expired');
    clearInterval(watch);
    clearTimeout(expiry);
    const expired = () => clear('Local evidence has expired');
    expiry = setTimeout(expired, remaining);
    // Also expire on suspend or a clock jump. Never extend the lifetime on a repeated response.
    watch = setInterval(() => {
      const elapsed = performance.now() - start;
      if (elapsed >= remaining || Date.now() - wall >= remaining ||
          Math.abs(Date.now() - wall - elapsed) > 1000) return expired();
      render(v);
    }, 1000);
    render(v);
    const s = v.storage, r = v.resources || {};
    const expected = s.level === 'protected' ? 2 : s.level === 'local' ? 1 : 0;
    window.VP3PhoneReceiverR7?.availability(
      ['unprotected','verification_required'].includes(s.state) && (!s.repair || s.repair.phase === 'verified') &&
      (expected ? s.copies === expected && s.required === expected && s.pending_count === 0 :
        s.level === 'unconfigured' && s.state === 'unprotected') &&
      !below(r.available_bytes, 2048) && !below(r.commit_free_bytes, 2048) && !below(r.disk_free_bytes, 128));
  }
  async function read() {
    if (flight || suspended || locked || document.hidden || window.top !== window.self) return;
    clearTimeout(poll);
    const controller = flight = new AbortController();
    const start = performance.now();
    check.disabled = true;
    const timeout = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch('/api/v1/control/protection-r7', {
        method: 'POST', credentials: 'same-origin', mode: 'same-origin', cache: 'no-store', redirect: 'error',
        signal: controller.signal, headers: {'Content-Type':'application/json', 'X-VP3-Local':'protection-r7'},
        body: JSON.stringify({action:'health'})
      });
      if (flight !== controller) return;
      if (response.status === 401 || response.status === 403) return revoke();
      if (!response.ok) throw Error('Unavailable');
      const result = await response.json();
      if (flight !== controller) return;
      if (controller.signal.aborted || performance.now() - start >= 15000) throw Error('Expired');
      display(result);
    } catch {
      if (flight === controller) clear('Local evidence is unavailable');
    } finally {
      clearTimeout(timeout);
      if (flight === controller) {
        flight = null;
        check.disabled = false;
        poll = setTimeout(read, 5000);
      }
    }
  }
  function resume() {
    if (locked || document.hidden) return;
    suspended = false;
    text('refresh', 'Checks every 5 seconds while open');
    read();
  }
  check.addEventListener('click', read);
  window.addEventListener('homeserver:owner-session-expired', revoke);
  window.addEventListener('pagehide', hide);
  window.addEventListener('pageshow', event => { if (event.persisted) resume(); });
  document.addEventListener('visibilitychange', () => document.hidden ? hide() : resume());
  document.addEventListener('freeze', hide);
  document.addEventListener('resume', resume);
  read();
})();
