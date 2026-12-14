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

function boot({ health = { sessions: [], breakers: {}, stats: {} }, healthHandler, quotaHandler } = {}) {
  const elements = new Map();
  for (const id of [
    'provider-controls',
    'toast',
    'quota-cards',
    'sys-status',
    'sys-status-text',
    'session-table-body',
    'breaker-table-body',
    'auto-refresh',
    'current-models',
    'recent-models',
  ]) {
    elements.set(id, makeElement(id));
  }

  const fetchCalls = [];
  const intervals = [];
  const context = vm.createContext({
    console: { log() {}, warn() {}, error() {} },
    document: {
      getElementById: id => {
        if (!elements.has(id)) {
          elements.set(id, makeElement(id));
        }
        return elements.get(id);
      },
    },
    fetch(url, options = {}) {
      const call = { url: String(url), options };
      fetchCalls.push(call);
      if (call.url === '/admin/quota') {
        if (quotaHandler) return Promise.resolve().then(() => quotaHandler(call));
        return Promise.resolve(response(200, { providers: {} }));
      }
      if (call.url === '/admin/health') {
        if (healthHandler) return Promise.resolve().then(() => healthHandler(call));
        return Promise.resolve(response(200, typeof health === 'function' ? health() : health));
      }
      if (call.url === '/admin/providers') return Promise.resolve(response(200, { providers: [] }));
      if (call.url.includes('model-config')) return Promise.resolve(response(404, { detail: 'not found' }));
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
    fetchCalls,
    currentModels: elements.get('current-models'),
    recentModels: elements.get('recent-models'),
    load: () => vm.runInContext('loadAllData()', context),
  };
}

async function flush() {
  for (let i = 0; i < 6; i += 1) {
    await new Promise(resolve => setImmediate(resolve));
  }
}

test('active models and recent successful calls are rendered correctly', async () => {
  assert.ok(dashboardHtml.includes('Recent successful calls (not currently running)'));

  const health = {
    stats: {
      active: [
        { alias: 'sub', provider: 'deepseek', model: 'deepseek-chat' },
        { alias: 'super', provider: 'anthropic', model: 'claude-3-5-sonnet' },
      ],
      recent: [
        { alias: 'sub', provider: 'deepseek', model: 'deepseek-chat', status: 200, error_class: 'ok' },
        { alias: 'failed-model', provider: 'bad-provider', model: 'bad-model', status: 500, error_class: 'upstream_error' },
        { alias: 'rate-limited', provider: 'openai', model: 'gpt-4o', status: 429, error_class: 'rate_limited' },
        { alias: 'non-ok-status', provider: 'gemini', model: 'gemini-1.5-pro', status: 200, error_class: 'timeout' },
      ],
    },
  };

  const app = boot({ health });
  await flush();

  assert.ok(app.currentModels.innerText.includes('sub → deepseek / deepseek-chat'));
  assert.ok(app.currentModels.innerText.includes('super → anthropic / claude-3-5-sonnet'));

  assert.ok(app.recentModels.innerText.includes('sub → deepseek / deepseek-chat'));
  assert.ok(!app.recentModels.innerText.includes('failed-model'));
  assert.ok(!app.recentModels.innerText.includes('rate-limited'));
  assert.ok(!app.recentModels.innerText.includes('non-ok-status'));
});

test('empty active shows idle, missing active shows unknown status', async () => {
  const idleApp = boot({
    health: {
      stats: {
        active: [],
        recent: [],
      },
    },
  });
  await flush();
  assert.ok(idleApp.currentModels.innerText.includes('Currently idle, no calls in progress'));

  const unknownApp = boot({
    health: {
      stats: {
        recent: [],
      },
    },
  });
  await flush();
  assert.ok(unknownApp.currentModels.innerText.includes('Runtime state unknown'));
  assert.ok(!unknownApp.currentModels.innerText.includes('Currently idle'));
});

test('provider/model strings with HTML are set via innerText and not written to innerHTML', async () => {
  const xssPayload = '<img src=x onerror=alert(1)>';
  const health = {
    stats: {
      active: [
        { alias: 'xss-alias', provider: xssPayload, model: 'malicious-model' },
      ],
      recent: [
        { alias: 'xss-alias', provider: xssPayload, model: 'malicious-model', status: 200, error_class: 'ok' },
      ],
    },
  };

  const app = boot({ health });
  await flush();

  assert.ok(app.currentModels.innerText.includes(xssPayload));
  assert.strictEqual(app.currentModels.innerHTML, '');

  assert.ok(app.recentModels.innerText.includes(xssPayload));
  assert.strictEqual(app.recentModels.innerHTML, '');
});

test('boot supports healthHandler and manual load invocation', async () => {
  let calls = 0;
  const app = boot({
    healthHandler: () => {
      calls += 1;
      return response(200, {
        stats: {
          active: [{ alias: 'sub', provider: 'p1', model: 'm1' }],
          recent: [],
        },
      });
    },
  });
  await flush();
  assert.ok(calls >= 1);
  assert.ok(app.currentModels.innerText.includes('sub → p1 / m1'));

  app.load();
  await flush();
  assert.ok(calls >= 2);
});

test("health HTTP failure clears old activity and recovers", async () => {
  let failed = false;
  const app = boot({
    healthHandler: () =>
      response(failed ? 500 : 200, {
        stats: {
          active: [{ alias: "live", provider: "p", model: "m" }],
          recent: [],
        },
      }),
  });
  await flush();
  assert.ok(app.currentModels.innerText.includes("live → p / m"));
  failed = true;
  await app.load();
  assert.ok(app.currentModels.innerText.includes("Failed to read"));
  assert.ok(!app.currentModels.innerText.includes("live →"));
  failed = false;
  await app.load();
  assert.ok(app.currentModels.innerText.includes("live → p / m"));
});

test("quota rejection does not erase successful health", async () => {
  const app = boot({
    health: { stats: { active: [], recent: [] } },
    quotaHandler: () => {
      throw new Error("quota down");
    },
  });
  await flush();
  assert.ok(app.currentModels.innerText.includes("idle"));
  assert.ok(app.elements.get("sys-status-text").innerText.includes("Gateway online"));
});

for (const oldStatus of [200, 500]) {
  test(`older health response ${oldStatus} cannot overwrite newer state`, async () => {
    let finishOld;
    let calls = 0;
    const app = boot({
      healthHandler: () => {
        calls += 1;
        if (calls === 1) return new Promise(resolve => { finishOld = resolve; });
        return response(200, { stats: { active: [{ alias: "new", provider: "new-p", model: "new-m" }], recent: [] } });
      }
    });
    await flush();
    await app.load();
    assert.ok(app.currentModels.innerText.includes("new → new-p / new-m"));
    finishOld(response(oldStatus, { stats: { active: [{ alias: "old", provider: "old-p", model: "old-m" }], recent: [] } }));
    await flush();
    assert.ok(app.currentModels.innerText.includes("new → new-p / new-m"));
    assert.ok(app.elements.get("sys-status-text").innerText.includes("Gateway online"));
  });
}

for (const [state, label] of [
  ['preferred', 'Sticky holding'],
  ['degraded', 'Degraded stickiness, awaiting recovery check'],
  ['reselect', 'Binding invalid, awaiting re-routing'],
  [undefined, 'Binding state unknown'],
  ['<img src=x onerror=alert(1)>', 'Binding state unknown'],
]) {
  test(`Session bindings show the backend's actual state ${state}`, async () => {
    const app = boot({ health: {
      sessions: [{ session_id: 'synthetic', provider: 'p', model: 'm',
        cache_domain: 'domain', age_s: 1, routing_state: state }],
      breakers: {}, stats: { active: [], recent: [] },
    } });
    await flush();
    const html = app.elements.get('session-table-body').innerHTML;
    assert.ok(html.includes(label));
    if (state !== 'preferred') assert.ok(!html.includes('Sticky holding'));
    assert.ok(!html.includes('<img'));
  });
}

test('After a health-read failure, old bindings and circuit breakers must not look currently healthy', async () => {
  let failed = false;
  const app = boot({ healthHandler: () => response(failed ? 503 : 200, {
    sessions: [{ session_id: 'old-session', provider: 'p', model: 'm', routing_state: 'preferred' }],
    breakers: { p: { state: 'CLOSED', consecutive_failures: 0 } },
    stats: { active: [], recent: [] },
  }) });
  await flush();
  assert.ok(app.elements.get('session-table-body').innerHTML.includes('old-session'));
  assert.ok(app.elements.get('breaker-table-body').innerHTML.includes('Healthy and available'));
  failed = true;
  await app.load();
  assert.ok(app.elements.get('session-table-body').innerHTML.includes('unknown'));
  assert.ok(!app.elements.get('session-table-body').innerHTML.includes('old-session'));
  assert.ok(app.elements.get('breaker-table-body').innerHTML.includes('unknown'));
  assert.ok(!app.elements.get('breaker-table-body').innerHTML.includes('Healthy and available'));
  failed = false;
  await app.load();
  assert.ok(app.elements.get('session-table-body').innerHTML.includes('old-session'));
});

for (const failure of ['http', 'network', 'pending']) {
  test(`Health endpoint ${failure} does not block independent quota reads`, async () => {
    let finishHealth;
    const app = boot({
      healthHandler: () => {
        if (failure === 'network') throw new Error('synthetic network error');
        if (failure === 'pending') return new Promise(resolve => { finishHealth = resolve; });
        return response(503, {});
      },
      quotaHandler: () => response(200, { providers: {
        'quota-independent': { billing: 'plan', metered: false, windows: [] },
      }, account_pools: {} }),
    });
    await flush();
    assert.ok(app.elements.get('quota-cards').innerHTML.includes('quota-independent'));
    assert.equal(app.fetchCalls.filter(call => call.url === '/admin/quota').length, 1);
    if (finishHealth) {
      finishHealth(response(200, { sessions: [], breakers: {}, stats: { active: [], recent: [] } }));
      await flush();
    }
  });
}

for (const oldStatus of [200, 503]) {
  test(`Old quota response ${oldStatus} cannot overwrite newer quota`, async () => {
    let finishOld;
    let calls = 0;
    const app = boot({
      health: { sessions: [], breakers: {}, stats: { active: [], recent: [] } },
      quotaHandler: () => {
        calls += 1;
        if (calls === 1) return new Promise(resolve => { finishOld = resolve; });
        return response(200, { providers: { 'new-quota': { metered: false, windows: [] } } });
      },
    });
    await flush();
    await app.load();
    assert.ok(app.elements.get('quota-cards').innerHTML.includes('new-quota'));
    finishOld(response(oldStatus, { providers: { 'old-quota': { metered: false, windows: [] } } }));
    await flush();
    assert.ok(app.elements.get('quota-cards').innerHTML.includes('new-quota'));
    assert.ok(!app.elements.get('quota-cards').innerHTML.includes('old-quota'));
  });
}

test("health expiry shows last read time and fresh poll restores idle", async () => {
  const app = boot({ health: {
    sessions: [{ session_id: 'fresh-session', provider: 'p', model: 'm', routing_state: 'preferred' }],
    breakers: { p: { state: 'CLOSED' } }, stats: { active: [], recent: [] },
  } });
  await flush();
  const tick = app.intervals.find(item => item.ms === 1000);
  assert.ok(tick);
  tick.fn();
  assert.ok(app.elements.get("sys-status-text").innerText.includes("last read"));
  vm.runInContext("lastHealthSuccessTime = Date.now() - 16000", app.context);
  tick.fn();
  assert.ok(app.currentModels.innerText.includes("Health status is stale"));
  assert.ok(app.elements.get("sys-status-text").innerText.includes("last read"));
  assert.ok(app.elements.get('session-table-body').innerHTML.includes('unknown'));
  assert.ok(!app.elements.get('session-table-body').innerHTML.includes('fresh-session'));
  assert.ok(app.elements.get('breaker-table-body').innerHTML.includes('unknown'));
  await app.load();
  tick.fn();
  assert.ok(app.currentModels.innerText.includes("idle"));
  assert.ok(app.elements.get("sys-status-text").innerText.includes("Gateway online"));
});
