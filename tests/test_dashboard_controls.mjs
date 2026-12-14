import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const pythonBin = process.env.DASHBOARD_PYTHON || path.join(repoRoot, '.venv', 'bin', 'python');
const MAX_BUFFER = 1024 * 1024;

function extractDashboard() {
  const html = execFileSync(
    pythonBin,
    ['-c', 'from orchestra.dashboard import get_dashboard_html; print(get_dashboard_html())'],
    { cwd: repoRoot, encoding: 'utf8', maxBuffer: MAX_BUFFER },
  );
  const match = html.match(/<script>([\s\S]*?)<\/script>/);
  assert.ok(match, 'dashboard HTML should contain exactly one inline script');
  return { html, script: match[1] };
}

const { html: dashboardHtml, script: dashboardScript } = extractDashboard();

function makeElement(id) {
  const classes = new Set();
  return {
    id,
    innerHTML: '',
    innerText: '',
    style: {},
    listeners: new Map(),
    classList: {
      add(name) { classes.add(name); },
      remove(name) { classes.delete(name); },
      contains(name) { return classes.has(name); },
    },
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    },
    dispatch(type, event) {
      for (const fn of this.listeners.get(type) || []) fn(event);
    },
  };
}

function response(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: () => null },
    json: async () => body,
  };
}

function fakeCheckbox(id, checked) {
  return {
    checked,
    disabled: false,
    getAttribute(name) {
      return name === 'data-provider-id' ? id : null;
    },
    matches(selector) {
      return selector === 'input[data-provider-id]';
    },
  };
}

function boot({ providers = [], putHandler } = {}) {
  const elements = new Map();
  for (const id of [
    'provider-controls',
    'toast',
    'quota-cards',
    'sys-status',
    'sys-status-text',
    'session-table-body',
    'breaker-table-body',
  ]) {
    elements.set(id, makeElement(id));
  }

  const fetchCalls = [];
  const intervals = [];
  const context = vm.createContext({
    console: { log() {}, warn() {}, error() {} },
    document: { getElementById: id => elements.get(id) || null },
    fetch(url, options = {}) {
      const call = { url: String(url), options };
      fetchCalls.push(call);
      if (options.method === 'PUT') {
        return Promise.resolve().then(() => putHandler(call));
      }
      if (call.url === '/admin/quota') return Promise.resolve(response(200, { providers: {} }));
      if (call.url === '/admin/health') return Promise.resolve(response(200, { sessions: [], breakers: {} }));
      if (call.url === '/admin/providers') return Promise.resolve(response(200, { providers }));
      return Promise.resolve(response(404, { detail: 'not found' }));
    },
    setTimeout: () => 0,
    clearTimeout: () => {},
    setInterval(fn, ms) {
      intervals.push({ fn, ms });
      return intervals.length;
    },
    clearInterval: () => {},
  });

  vm.runInContext(dashboardScript, context, { filename: 'dashboard-inline.js' });

  return {
    context,
    elements,
    intervals,
    container: elements.get('provider-controls'),
    toast: elements.get('toast'),
    fetchCalls,
    putCalls: () => fetchCalls.filter(call => call.options && call.options.method === 'PUT'),
  };
}

async function flush() {
  for (let i = 0; i < 4; i += 1) {
    await new Promise(resolve => setImmediate(resolve));
  }
}

test('dashboard script is extracted from the real get_dashboard_html()', () => {
  assert.ok(dashboardHtml.includes('id="provider-controls"'));
  assert.ok(dashboardScript.includes('fetch(\'/admin/providers\')'));
  assert.ok(dashboardScript.includes('input[data-provider-id]'));
});

test('initial checkbox state comes from GET /admin/providers', async () => {
  const app = boot({
    providers: [
      { id: 'alpha', disabled: true, enabled: false, adapter: 'anthropic', models: ['m1'] },
      { id: 'beta', disabled: false, enabled: true, adapter: 'openai_compatible', models: [] },
    ],
  });
  await flush();

  const html = app.container.innerHTML;
  assert.match(html, /data-provider-id="alpha"[^>]*\bchecked\b/);
  assert.doesNotMatch(html, /data-provider-id="beta"[^>]*\bchecked\b/);
  assert.match(html, /Disabled/);
  assert.match(html, /Enabled/);
  assert.equal(app.putCalls().length, 0);
});

test('checking a provider sends PUT disabled:true via encodeURIComponent(id)', async () => {
  let putCall;
  const app = boot({
    providers: [{ id: 'alpha', disabled: false, enabled: true, adapter: 'anthropic', models: ['m1'] }],
    putHandler(call) {
      putCall = call;
      return response(200, { id: 'alpha', disabled: true, enabled: false, adapter: 'anthropic', models: ['m1'] });
    },
  });
  await flush();

  app.container.dispatch('change', { target: fakeCheckbox('alpha', true) });
  await flush();

  assert.equal(app.putCalls().length, 1);
  assert.equal(putCall.url, '/admin/providers/alpha');
  assert.equal(putCall.options.method, 'PUT');
  assert.equal(putCall.options.headers['Content-Type'], 'application/json');
  assert.deepEqual(JSON.parse(putCall.options.body), { disabled: true });

  const html = app.container.innerHTML;
  assert.match(html, /data-provider-id="alpha"[^>]*\bchecked\b/);
  assert.match(html, /Disabled/);
  assert.doesNotMatch(html, /data-provider-id="alpha"[^>]*\bdisabled\b/);
  assert.match(app.toast.innerText, /alpha disabled/);
  assert.equal(app.toast.classList.contains('error'), false);
});

test('unchecking a provider sends PUT disabled:false', async () => {
  let putCall;
  const app = boot({
    providers: [{ id: 'alpha', disabled: true, enabled: false, adapter: 'anthropic', models: [] }],
    putHandler(call) {
      putCall = call;
      return response(200, { id: 'alpha', disabled: false, enabled: true, adapter: 'anthropic', models: [] });
    },
  });
  await flush();

  app.container.dispatch('change', { target: fakeCheckbox('alpha', false) });
  await flush();

  assert.equal(app.putCalls().length, 1);
  assert.deepEqual(JSON.parse(putCall.options.body), { disabled: false });

  const html = app.container.innerHTML;
  assert.doesNotMatch(html, /data-provider-id="alpha"[^>]*\bchecked\b/);
  assert.match(html, /Enabled/);
  assert.match(app.toast.innerText, /alpha re-enabled/);
});

test('pending save disables the checkbox and polling cannot overwrite the selection', async () => {
  let resolvePut;
  const putResponse = new Promise(resolve => {
    resolvePut = resolve;
  });
  const app = boot({
    providers: [{ id: 'alpha', disabled: false, enabled: true, adapter: 'anthropic', models: [] }],
    putHandler: () => putResponse,
  });
  await flush();

  app.container.dispatch('change', { target: fakeCheckbox('alpha', true) });
  await flush();

  let html = app.container.innerHTML;
  assert.match(html, /data-provider-id="alpha"[^>]*\bchecked\b/);
  assert.match(html, /data-provider-id="alpha"[^>]*\bdisabled\b/);

  // Simulate 5-second polling: the backend still has the old false value, but the pending choice must be retained
  await vm.runInContext('loadAllData()', app.context);
  await flush();

  html = app.container.innerHTML;
  assert.match(html, /data-provider-id="alpha"[^>]*\bchecked\b/);
  assert.match(html, /data-provider-id="alpha"[^>]*\bdisabled\b/);
  assert.equal(app.putCalls().length, 1);

  resolvePut(response(200, { id: 'alpha', disabled: true, enabled: false, adapter: 'anthropic', models: [] }));
  await flush();

  html = app.container.innerHTML;
  assert.match(html, /data-provider-id="alpha"[^>]*\bchecked\b/);
  assert.doesNotMatch(html, /data-provider-id="alpha"[^>]*\bdisabled\b/);
  assert.match(app.toast.innerText, /alpha disabled/);
});

test('non-2xx rolls back to the last confirmed state with an error toast', async () => {
  const app = boot({
    providers: [{ id: 'alpha', disabled: false, enabled: true, adapter: 'anthropic', models: [] }],
    putHandler: () => response(500, { detail: 'save failed' }),
  });
  await flush();

  app.container.dispatch('change', { target: fakeCheckbox('alpha', true) });
  await flush();

  const html = app.container.innerHTML;
  assert.doesNotMatch(html, /data-provider-id="alpha"[^>]*\bchecked\b/);
  assert.match(html, /Enabled/);
  assert.match(app.toast.innerText, /save failed/);
  assert.match(app.toast.innerText, /rolled back to the last confirmed state/);
  assert.equal(app.toast.classList.contains('error'), true);
});

test('network failure rolls back and does not show a false success', async () => {
  const app = boot({
    providers: [{ id: 'alpha', disabled: false, enabled: true, adapter: 'anthropic', models: [] }],
    putHandler: () => {
      throw new Error('network down');
    },
  });
  await flush();

  app.container.dispatch('change', { target: fakeCheckbox('alpha', true) });
  await flush();

  const html = app.container.innerHTML;
  assert.doesNotMatch(html, /data-provider-id="alpha"[^>]*\bchecked\b/);
  assert.match(html, /Enabled/);
  assert.match(app.toast.innerText, /network down/);
  assert.equal(app.toast.classList.contains('error'), true);
});

test('malformed success response is treated as failure and rolled back', async () => {
  const app = boot({
    providers: [{ id: 'alpha', disabled: false, enabled: true, adapter: 'anthropic', models: [] }],
    putHandler: () => response(200, { id: 'alpha', enabled: true }),
  });
  await flush();

  app.container.dispatch('change', { target: fakeCheckbox('alpha', true) });
  await flush();

  const html = app.container.innerHTML;
  assert.doesNotMatch(html, /data-provider-id="alpha"[^>]*\bchecked\b/);
  assert.match(html, /Enabled/);
  assert.match(app.toast.innerText, /Malformed response/);
  assert.equal(app.toast.classList.contains('error'), true);
});

test('provider ids are HTML-escaped and encoded in the PUT URL', async () => {
  const weirdId = 'weird"id/空 格';
  const app = boot({
    providers: [{ id: weirdId, disabled: false, enabled: true, adapter: 'anthropic', models: ['m'] }],
    putHandler: call => response(200, { id: weirdId, disabled: true, enabled: false, adapter: 'anthropic', models: ['m'] }),
  });
  await flush();

  assert.ok(app.container.innerHTML.includes('data-provider-id="weird&quot;id/空 格"'));

  app.container.dispatch('change', { target: fakeCheckbox(weirdId, true) });
  await flush();

  assert.equal(
    app.putCalls()[0].url,
    '/admin/providers/weird%22id%2F%E7%A9%BA%20%E6%A0%BC',
  );
  assert.deepEqual(JSON.parse(app.putCalls()[0].options.body), { disabled: true });
});

test('loading and polling never issue a PUT', async () => {
  const app = boot({
    providers: [{ id: 'alpha', disabled: false, enabled: true, adapter: 'anthropic', models: [] }],
  });
  await flush();
  await vm.runInContext('loadAllData()', app.context);
  await flush();

  assert.equal(app.putCalls().length, 0);
  assert.ok(app.fetchCalls.filter(call => call.url === '/admin/providers').length >= 2);
});

test('multiple providers only change the targeted one', async () => {
  const app = boot({
    providers: [
      { id: 'alpha', disabled: false, enabled: true, adapter: 'anthropic', models: [] },
      { id: 'beta', disabled: true, enabled: false, adapter: 'anthropic', models: [] },
    ],
    putHandler: () => response(200, { id: 'alpha', disabled: true, enabled: false, adapter: 'anthropic', models: [] }),
  });
  await flush();

  app.container.dispatch('change', { target: fakeCheckbox('alpha', true) });
  await flush();

  const html = app.container.innerHTML;
  assert.match(html, /data-provider-id="alpha"[^>]*\bchecked\b/);
  assert.match(html, /data-provider-id="beta"[^>]*\bchecked\b/);
  assert.equal(app.putCalls().length, 1);
  assert.equal(app.putCalls()[0].url, '/admin/providers/alpha');
});
