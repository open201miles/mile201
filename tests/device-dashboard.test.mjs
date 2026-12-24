// Exercise the script served by the host. No browser, device credentials or network needed.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {setImmediate as tick} from 'node:timers/promises';
import {runInNewContext} from 'node:vm';

const source = readFileSync(0, 'utf8');
const key = 'bach_device_token';
const ok = value => ({ok:true, status:200, json:async () => value});

function dashboard(initial, request, locks = {request: async (_, options, update) => update()}, languages = ['de'], chosen = null) {
  let token = initial;
  const elements = {};
  const events = {};
  const localStorage = {
    getItem: name => name === key ? token : chosen,
    setItem: (_, value) => { token = value; },
    removeItem: () => { token = null; },
  };
  const window = {addEventListener: (name, handler) => { events[name] = handler; }};
  const document = {documentElement:{}, querySelectorAll: () => [], getElementById(id) {
    return elements[id] ??= {
      hidden:false, disabled:false, value:'', dataset:{},
      addEventListener(name, handler) { this[name] = handler; },
      reset() { elements.label.value = elements.code.value = ''; },
      setAttribute() {}, removeAttribute() {}, focus() { document.activeElement = id; },
      querySelector: () => 'COMMAND', replaceChildren(...parts) { this.textContent = parts.join(''); },
    };
  }};
  document.getElementById('label');
  runInNewContext(source, {localStorage, window, document, navigator:{locks, languages}, fetch:request});
  return {elements, localStorage, document, change(value) {
    token = value;
    events.storage?.({key, storageArea:localStorage});
  }};
}

for (const action of ['storage', 'before click', 'delayed logout', 'delayed rejection']) {
  test(action + ' preserves the new device', async () => {
    let finish;
    const pending = new Promise(resolve => { finish = resolve; });
    const revoked = [];
    const {elements, localStorage, change} = dashboard('first', async (url, options) => {
      const current = options.headers.Authorization;
      if (url.endsWith('/logout')) {
        revoked.push(current);
        return action === 'delayed logout' ? pending : ok({});
      }
      assert.equal(url, '/api/device-auth/me');
      if (action === 'delayed rejection' && current === 'Bearer first') return pending;
      return ok({label:current === 'Bearer first' ? 'Nord' : 'Süd'});
    });
    await tick();
    if (action === 'delayed logout') void elements.logout.click();
    if (action === 'before click') {
      localStorage.setItem(key, 'second');
      await elements.logout.click();
    } else change('second');
    finish(action === 'delayed rejection' ? {status:401, ok:false} : ok({}));
    await tick();
    assert.equal(localStorage.getItem(key), 'second');
    assert.match(elements.status.textContent, /Süd/);
    assert.deepEqual(revoked, action === 'delayed logout' ? ['Bearer first'] : []);
  });
}

test('an in-flight enrollment never replaces credentials saved in another tab', async () => {
  let finish;
  const pending = new Promise(resolve => { finish = resolve; });
  let submitted = 0;
  const discarded = [];
  const {elements, change, localStorage} = dashboard(null, async (url, options) => {
    if (url.endsWith('/enroll')) { submitted++; return pending; }
    if (url.endsWith('/logout')) {
      discarded.push(options.headers.Authorization);
      return ok({});
    }
    return ok({label:'Süd'});
  });
  elements.label.value = 'Nord';
  elements.code.value = 'test-code';
  const event = {preventDefault() {}};
  const first = elements.pairing.submit(event);
  void elements.pairing.submit(event);
  change('second');
  finish(ok({token:'unused'}));
  await first;
  assert.equal(submitted, 1);
  assert.deepEqual(discarded, ['Bearer unused']);
  assert.equal(localStorage.getItem(key), 'second');
  assert.equal(elements.code.value, '');
  assert.match(elements.status.textContent, /Süd/);
});

test('a failed local write discards only the unsaved enrollment and offers a retry', async () => {
  const discarded = [];
  const {elements, localStorage} = dashboard(null, async (url, options) => {
    if (url.endsWith('/enroll')) return ok({token:'unused'});
    discarded.push([url, options.headers.Authorization]);
    return ok({});
  });
  localStorage.setItem = () => { throw new Error('Storage blocked'); };
  elements.label.value = 'Privat';
  elements.code.value = 'test-code';
  await elements.pairing.submit({preventDefault() {}});
  assert.equal(localStorage.getItem(key), null);
  assert.deepEqual(discarded, [['/api/device-auth/logout', 'Bearer unused']]);
  assert.equal(elements.retry.hidden, false);
  assert.equal(elements.code.value, '');
  await elements.retry.click();
  assert.equal(elements.pairing.hidden, false);
});

test('a rejected code is cleared and can be replaced without typing the name again', async () => {
  let calls = 0;
  const {elements, localStorage} = dashboard(null, async url => {
    if (url.endsWith('/me')) return ok({label:'Lokal'});
    return ++calls === 1 ? {ok:false, status:403} : ok({token:'saved'});
  });
  elements.label.value = 'Lokal';
  const event = {preventDefault() {}};
  elements.code.value = 'first-code';
  await elements.pairing.submit(event);
  assert.equal(elements.code.value, '');
  assert.equal(elements.label.value, 'Lokal');
  assert.match(elements.status.textContent, /ungültig/);
  assert.equal(elements.enroll.disabled, false);
  elements.code.value = 'new-code';
  await elements.pairing.submit(event);
  assert.equal(localStorage.getItem(key), 'saved');
  assert.equal(calls, 2);
  assert.equal(elements.home.hidden, false);
});

for (const action of ['enroll', 'logout', 'expired']) {
  test(action + ' rechecks browser storage under the shared lock', async () => {
    let release;
    const held = new Promise(resolve => { release = resolve; });
    const waiting = [];
    const locks = {async request(name, options, update) {
      waiting.push([name, options.mode]);
      await held;
      return update();
    }};
    const revoked = [];
    const start = action === 'enroll' ? null : 'first';
    const {elements, localStorage} = dashboard(start, async (url, options) => {
      if (url.endsWith('/logout')) {
        revoked.push(options.headers.Authorization);
        return ok({});
      }
      if (url.endsWith('/enroll')) return ok({token:'unused'});
      const first = options.headers.Authorization === 'Bearer first';
      if (first && action === 'expired') return {status:401, ok:false};
      return ok({label:first ? 'Nord' : 'Süd'});
    }, locks);
    await tick();
    if (action === 'enroll') {
      elements.label.value = 'Privat';
      elements.code.value = 'test-code';
      void elements.pairing.submit({preventDefault() {}});
    }
    if (action === 'logout') void elements.logout.click();
    await tick();
    assert.deepEqual(waiting, [['mile201-device-access', 'exclusive']]);
    assert.equal(localStorage.getItem(key), start);
    // The writer ahead of this tab changes storage before its event reaches us.
    localStorage.setItem(key, 'second');
    release();
    await tick();
    assert.equal(localStorage.getItem(key), 'second');
    assert.match(elements.status.textContent, /Süd/);
    assert.deepEqual(revoked, action === 'expired' ? [] : ['Bearer ' + (start || 'unused')]);
  });
}

test('an unsupported browser cannot spend an enrollment code without coordinating tabs', async () => {
  let calls = 0;
  const {elements} = dashboard(null, () => { calls++; }, null);
  await tick();
  assert.equal(elements.pairing.hidden, true);
  assert.equal(elements.retry.hidden, false);
  assert.match(elements.status.textContent, /Browser/);
  assert.equal(calls, 0);
});

test('retry keeps focus on its button if verification is still unavailable', async () => {
  const {elements, document} = dashboard('saved', async () => ({status:503, ok:false}));
  await tick();
  assert.equal(elements.retry.hidden, false);
  await elements.retry.click();
  assert.equal(elements.retry.hidden, false);
  assert.equal(document.activeElement, 'retry');
});

for (const [languages, chosen, lang, dir, title] of [
  [['de-DE', 'en'], null, 'de', 'ltr', 'Gerät verbunden'],
  [['nl-NL', 'fr-CA'], null, 'fr', 'ltr', 'Appareil connecté'],
  [['nl-NL'], null, 'en', 'ltr', 'Device connected'],
  [[], 'constructor', 'en', 'ltr', 'Device connected'],
  [['de-DE'], 'ar', 'ar', 'rtl', 'الجهاز متصل'],
]) {
  test(`language ${languages} with ${chosen} chosen in the GUI is ${lang}`, async () => {
    const {elements, document} = dashboard('saved', async () => ok({label:'$& {name}'}), undefined, languages, chosen);
    for (let i = 0; i < 5; i++) await tick();
    assert.equal(document.documentElement.lang, lang);
    assert.equal(document.documentElement.dir, dir);
    assert.equal(elements.heading.textContent, title);
    assert.ok(elements.status.textContent.includes('$& {name}'));
    assert.ok(elements['where-text'].textContent.includes('COMMAND'));
  });
}
