// Exercise the real isolated page with synthetic observations. No owner data or devices.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {createRequire} from 'node:module';
const {chromium} = createRequire(import.meta.url)(process.env.VP3_PLAYWRIGHT_MODULE || 'playwright');
const asset = name => fs.readFile(new URL('../ui/' + name, import.meta.url), 'utf8');
const host = 'http://127.0.0.1:4377', api = '/api/v1/control/protection-r7';
const url = host + api + '/health';
assert.ok((await asset('system.html')).includes('href="' + api + '/health"'));
const browser = await chromium.launch({headless:true, executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined});
try {
  const page = await browser.newPage({viewport:{width:1280, height:980}});
  page.setDefaultTimeout(5000);
  const errors = [], other = [], requests = [];
  page.on('pageerror', e => errors.push(String(e)));
  const fixed = Date.UTC(2026,11,28,17,0,0);
  await page.clock.install({time:new Date(fixed - 60000)});
  await page.clock.pauseAt(new Date(fixed));
  const now = fixed / 1000;
  const base = {
    status:'ready', checked_at:now, proof_seconds:15, version:'2.4',
    resources:{cpu_percent:24, available_bytes:8053063680, commit_free_bytes:6442450944, disk_free_bytes:10737418240},
    storage:{state:'verification_required', level:'protected', copies:2, required:2, save:'saved_protected',
      pending_count:0, worker:'ready', last_backup:now-229, covered_at:now-239, verified_at:now-1,
      restore_check_at:now-2, verify_ms:612, uncovered:3, missed_windows:0, backup:'current',
      repair:{phase:'verified', copied:77, records:77, essential_ms:80, writes_ms:190, rebuild_ms:352},
      zero_loss_certified:false}
  };
  let report = base, status = 200, hold;
  await page.route('**/*',async route => {
    const request = route.request(), path = new URL(request.url()).pathname;
    if (request.url() === url) return route.fulfill({contentType:'text/html',body:await asset('system-health-r7.html')});
    if (request.url() === host + path &&
        /^\/assets\/(?:(?:system-health|phone-receiver)-r7\.(?:css|js)|phone-(?:evidence|peer)-r7\.js)$/.test(path)) {
      return route.fulfill({contentType:path.endsWith('.css') ? 'text/css':'text/javascript',body:await asset(path.slice(8))});
    }
    if (request.url() !== host + api) {
      other.push(request.url());
      return route.abort();
    }
    requests.push({method:request.method(), origin:request.headers().origin,
      header:request.headers()['x-vp3-local'], body:request.postDataJSON()});
    const response = {status, json:report};
    if (hold) await hold;
    await route.fulfill(response).catch(() => {}); // The tab can abort a delayed request.
  });
  const check = page.locator('#check');
  const visible = t => page.getByText(t,{exact:false}).first().waitFor();
  const body = () => page.locator('body').innerText();
  const event = type => page.evaluate(name => window.dispatchEvent(new PageTransitionEvent(name,{persisted:true})), type);
  const refresh = async expected => {
    await check.click();
    await visible(expected);
  };
  const cleared = async () => assert.doesNotMatch(await body(), /Saved protected|2 of 2|7.5 GiB|612 ms|77 of 77|10.0 GiB/);
  await page.goto(url);
  await visible('Protection needs verification');
  assert.equal(requests.length, 1);
  assert.match(await body(), /2 of 2/);
  assert.match(await body(), /7.5 GiB/);
  assert.match(await body(), /Saved protected/);
  assert.match(await body(), /3m 59s/);
  assert.match(await body(), /Not certified/);
  assert.match(await body(), /77 of 77/);
  if (process.env.VP3_PROTECTION_QA) await page.screenshot({path:process.env.VP3_PROTECTION_QA + '/health.png',fullPage:true});
  for (const width of [320,375,820,821]) {
    await page.setViewportSize({width,height:800});
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),true);
  }
  await page.clock.runFor(1000);
  await visible('4m 0s · Due soon');
  report = {...base,storage:{...base.storage, covered_at:now-300}};
  await page.clock.runFor(4000);
  await visible('5m 5s · Overdue');
  assert.equal(requests.length, 2);
  report = {...base, resources:{...base.resources,drive_health:'attention',drive_checked_at:now-20}};
  await refresh('Review the last drive check');
  report = {...base,storage:{...base.storage, state:'degraded', copies:1}};
  await refresh('Storage needs attention');
  assert.match(await body(), /1 of 2/);
  const mib = 1048576;
  report = {...report, resources:{available_bytes:1408*mib-1, commit_free_bytes:2048*mib, disk_free_bytes:128*mib-1}};
  await refresh('1,408 MiB stop limit');
  assert.match(await body(), /128 MiB base reserve/);
  assert.equal(await page.locator('#headline').innerText(), 'Storage needs attention');
  report = {...report, resources:{available_bytes:2048*mib, commit_free_bytes:1408*mib, disk_free_bytes:128*mib}};
  await refresh('Defer starting the R2 media test');
  assert.doesNotMatch(await body(), /base reserve|stop limit/);
  report = {...base,storage:{...base.storage, state:'rebuilding', repair:{phase:'rebuilding', copied:30,records:77}}};
  await refresh('Rebuild in progress');
  assert.match(await body(), /30 of 77/);
  assert.ok(await page.locator('#limits').isHidden());
  report = {...base,storage:{...base.storage, save:'pending', pending_count:2}};
  await refresh('Changes are pending');
  report = {...base,status:'recovery'};
  await refresh('Recovery takes priority');
  await cleared();
  report = {...base, checked_at:now+10};
  await refresh('Local evidence has expired');
  await cleared();
  report = {...base,version:'<img src=x>secret', storage:{zero_loss_certified:false, state:'constructor',
    level:'toString', worker:'secret', pending_count:-1, save:'secret', repair:{phase:'secret'}}};
  await refresh('Storage status is unknown');
  assert.doesNotMatch(await body(), /secret|constructor|toString|\[object/);
  report = {...base, proof_seconds:16};
  await refresh('Local evidence is unavailable');
  await cleared();
  // The checkpoint worker expires before the observer. An in-flight request must not extend it.
  report = {...base,checked_at:now+5, proof_seconds:1};
  await refresh('Saved protected');
  let release;
  hold = new Promise(resolve => {release = resolve;});
  const before = requests.length;
  const request = page.waitForRequest(host + api);
  await check.click();
  await request;
  await page.clock.runFor(6000);
  await visible('Local evidence has expired');
  await cleared();
  assert.equal(requests.length, before + 1);
  assert.ok(await check.isDisabled());
  await event('pagehide');
  release();
  hold = null;
  await visible('Local report hidden');
  await cleared();
  report = {...base, checked_at:now+11};
  await event('pageshow');
  await visible('Saved protected');
  const visibility = hidden => page.evaluate(value => {
    Object.defineProperty(document, 'hidden', {value, configurable:true});
    document.dispatchEvent(new Event('visibilitychange'));
  }, hidden);
  await visibility(true);
  const paused = requests.length;
  await page.clock.runFor(20000);
  await cleared();
  assert.equal(requests.length, paused);
  report = {...base, checked_at:now+31};
  await visibility(false);
  await visible('Saved protected');
  hold = new Promise(resolve => {release = resolve;});
  const slow = page.waitForRequest(host + api);
  await check.click();
  await slow;
  await page.clock.runFor(15000);
  await visible('Local evidence is unavailable');
  await cleared();
  assert.ok(await check.isEnabled());
  release();
  hold = null;
  status = 503;
  const unavailable = page.waitForResponse(host + api);
  await check.click();
  await unavailable;
  await visible('Local evidence is unavailable');
  await cleared();
  status = 403;
  await refresh('Local owner access required');
  await cleared();
  const final = requests.length;
  await page.clock.runFor(30000);
  assert.equal(requests.length, final);
  assert.ok(await check.isDisabled());
  for (const call of requests) assert.deepEqual(call, {method:'POST', origin:host, header:'protection-r7', body:{action:'health'}});
  assert.deepEqual(errors, []);
  assert.deepEqual(other, []);
  console.log('PASS local System Health · read-only request, receipt scope, backup clocks, recovery, expiry, lifecycle, revoked access and responsive layout');
} finally {
  await browser.close();
}
