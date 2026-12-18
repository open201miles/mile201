// Exercise the script served by the host. No browser, device credentials or network needed.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {setImmediate as tick} from 'node:timers/promises';
import {runInNewContext} from 'node:vm';

const source = readFileSync(0, 'utf8');
const key = 'bach_device_token';
const ok = value => ({ok:true, status:200, json:async () => value});

function dashboard(initial, request) {
  let token = initial;
  const elements = {};
  const events = {};
  const localStorage = {
    getItem: () => token,
    setItem: (_, value) => { token = value; },
    removeItem: () => { token = null; },
  };
  const window = {addEventListener: (name, handler) => { events[name] = handler; }};
  const document = {getElementById(id) {
    return elements[id] ??= {
      hidden:false, disabled:false, value:'', dataset:{},
      addEventListener(name, handler) { this[name] = handler; },
      reset() { elements.label.value = elements.code.value = ''; },
      setAttribute() {}, removeAttribute() {}, focus() {},
    };
  }};
  document.getElementById('label');
  runInNewContext(source, {localStorage, window, document, fetch:request});
  return {elements, localStorage, change(value) {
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
