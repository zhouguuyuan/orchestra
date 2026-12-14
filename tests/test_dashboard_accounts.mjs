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
    value: '',
    disabled: false,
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
    getAttribute() { return null; },
    closest() { return null; },
    matches() { return false; },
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

function makeModelConfig() {
  return {
    revision: 'a'.repeat(64),
    running: {
      providers: [{ id: 'cpa', models: ['claude-sonnet-4'] }],
      aliases: {
        'agentos-superior': [{ provider: 'cpa', model: 'claude-sonnet-4' }],
        'agentos-subordinate': [{ provider: 'cpa', model: 'claude-sonnet-4' }],
      },
    },
    candidate: {
      providers: [{ id: 'cpa', models: ['claude-sonnet-4'] }],
      aliases: {
        'agentos-superior': [{ provider: 'cpa', model: 'claude-sonnet-4' }],
        'agentos-subordinate': [{ provider: 'cpa', model: 'claude-sonnet-4' }],
      },
    },
    diff: { providers: [], aliases: [], changed: false },
    candidate_error: null,
    candidate_initialized_from_live: false,
  };
}

function boot({
  quota = { providers: {}, account_pools: {} },
  quotaHandler,
  refreshHandler,
  health = { sessions: [], breakers: {}, stats: { active: [], recent: [] } },
  providers = { providers: [] },
  modelConfig = makeModelConfig(),
} = {}) {
  const elements = new Map();
  for (const id of [
    'provider-controls',
    'toast',
    'quota-cards',
    'account-pools',
    'sys-status',
    'sys-status-text',
    'session-table-body',
    'breaker-table-body',
    'current-models',
    'recent-models',
    'model-config-status',
    'model-candidate-list',
    'model-add-form',
    'model-provider',
    'model-name',
    'model-alias',
    'model-add-btn',
    'model-pool-status',
    'model-pool-list',
    'top-pool-superior',
    'top-pool-subordinate',
    'top-pool-note-superior',
    'top-pool-note-subordinate',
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
      const method = (options.method || 'GET').toUpperCase();
      if (call.url === '/admin/quota' && method === 'GET') {
        if (quotaHandler) return Promise.resolve().then(() => quotaHandler(call));
        return Promise.resolve(response(200, typeof quota === 'function' ? quota() : quota));
      }
      if (call.url === '/admin/quota/refresh' && method === 'POST') {
        if (refreshHandler) return Promise.resolve().then(() => refreshHandler(call));
        return Promise.resolve(response(200, { refresh: {} }));
      }
      if (call.url === '/admin/health') {
        return Promise.resolve(response(200, typeof health === 'function' ? health() : health));
      }
      if (call.url === '/admin/providers') {
        return Promise.resolve(response(200, providers));
      }
      if (call.url === '/admin/model-config') {
        return Promise.resolve(response(200, modelConfig));
      }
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
    quotaCards: elements.get('quota-cards'),
    accountPools: elements.get('account-pools'),
    toast: elements.get('toast'),
    load: () => vm.runInContext('loadAllData()', context),
    refresh: () => vm.runInContext('refreshQuotas()', context),
  };
}

async function flush() {
  for (let i = 0; i < 8; i += 1) {
    await new Promise(resolve => setImmediate(resolve));
  }
}

test('dashboard HTML exposes account-pools container alongside quota-cards', () => {
  assert.ok(dashboardHtml.includes('id="quota-cards"'));
  assert.ok(dashboardHtml.includes('id="account-pools"'));
});

test('managed account pool renders exhausted account A and healthy account B with all windows, cooldown, and bindings', async () => {
  const app = boot({
    quota: {
      providers: {},
      account_pools: {
        cpa_claude: {
          group: 'cpa-ag',
          model: 'claude-sonnet-4',
          managed: true,
          policy: 'sticky_prefix',
          note: 'Prefix is managed',
          accounts: [
            {
              id: 'acct-a',
              remaining_fraction: 0.0,
              eligible: false,
              reason: 'exhausted',
              cooldown_until: 1700000300,
              cooldown_remaining_s: 125,
              bindings: 0,
              stale: false,
              windows: [
                {
                  window: '5h',
                  headroom: 0.0,
                  official_percent: 100,
                  reset_in_s: 3600,
                  source: 'official_api',
                  fetched_at: 1700000000,
                  stale: false,
                },
                {
                  window: 'weekly',
                  headroom: 0.45,
                  official_percent: 55,
                  reset_in_s: 86400,
                  source: 'official_api',
                  fetched_at: 1700000000,
                  stale: false,
                },
              ],
              note: '5h window exhausted',
            },
            {
              id: 'acct-b',
              remaining_fraction: 0.82,
              eligible: true,
              reason: 'ok',
              cooldown_until: null,
              cooldown_remaining_s: 0,
              bindings: 3,
              stale: false,
              windows: [
                {
                  window: '5h',
                  headroom: 0.82,
                  official_percent: 18,
                  reset_in_s: 1800,
                  source: 'official_api',
                  fetched_at: 1700000000,
                  stale: false,
                },
                {
                  window: 'weekly',
                  headroom: 0.9,
                  official_percent: 10,
                  reset_in_s: 172800,
                  source: 'official_api',
                  fetched_at: 1700000000,
                  stale: false,
                },
              ],
              note: null,
            },
          ],
        },
      },
    },
  });
  await flush();

  const html = app.accountPools.innerHTML;
  assert.ok(html.includes('cpa_claude'));
  assert.ok(html.includes('Local scheduling in control'));
  assert.ok(html.includes('group: cpa-ag'));
  assert.ok(html.includes('model: claude-sonnet-4'));
  assert.ok(html.includes('policy: sticky_prefix'));
  assert.ok(html.includes('Prefix is managed'));

  // Account A exhausted
  assert.ok(html.includes('acct-a'));
  assert.ok(html.includes('Not selectable'));
  assert.ok(html.includes('exhausted'));
  assert.ok(html.includes('0% (scarce)'));
  assert.ok(html.includes('cooldown 2m 5s'));
  assert.ok(html.includes('5h window exhausted'));

  // Account B healthy
  assert.ok(html.includes('acct-b'));
  assert.ok(html.includes('Selectable'));
  assert.ok(html.includes('82% (ample)'));
  assert.ok(html.includes('>3<'));

  // Both windows rendered (not just first window)
  assert.ok(html.includes('5h: used 100% · 0%'));
  assert.ok(html.includes('weekly: used 55% · 45%'));
  assert.ok(html.includes('5h: used 18% · 82%'));
  assert.ok(html.includes('weekly: used 10% · 90%'));
});

test('unmanaged account pool displays CPA native scheduling message and never claims local sticky', async () => {
  const app = boot({
    quota: {
      providers: {},
      account_pools: {
        cpa_native_pool: {
          group: 'cpa-default',
          model: 'gemini-2.5-pro',
          managed: false,
          policy: 'cpa_native',
          note: 'prefix not configured',
          accounts: [
            {
              id: 'native-acct-1',
              remaining_fraction: null,
              eligible: true,
              reason: 'unmanaged',
              cooldown_until: null,
              cooldown_remaining_s: null,
              bindings: 5,
              stale: false,
              windows: [],
              note: null,
            },
          ],
        },
      },
    },
  });
  await flush();

  const html = app.accountPools.innerHTML;
  assert.ok(html.includes('CPA native scheduling / account binding not taken over'));
  assert.ok(!html.includes('Local scheduling in control'));
  assert.ok(!html.includes('Sticky holding'));
  assert.ok(html.includes('not taken over'));
  assert.ok(!html.includes('>5<'));
});

test('unknown, unmetered, and unavailable providers/accounts do not render 100% green or false reset', async () => {
  const app = boot({
    quota: {
      providers: {
        payg_unmetered: {
          billing: 'payg',
          cache_domain: 'payg-domain',
          headroom: 1.0,
          metered: false,
          note: 'Pay-as-you-go without quota windows',
          windows: [],
        },
        official_missing: {
          billing: 'plan',
          cache_domain: 'plan-domain',
          headroom: 1.0,
          metered: true,
          note: null,
          windows: [
            {
              window: '5h',
              limit: 100,
              used: 0,
              remaining: 100,
              headroom: 1.0,
              reset_in_s: null,
              source: 'official_unavailable',
              official_percent: null,
              stale: false,
            },
            {
              window: 'weekly',
              limit: 100,
              used: 0,
              remaining: 100,
              headroom: 1.0,
              reset_in_s: null,
              source: 'unknown',
              official_percent: null,
              stale: false,
            },
          ],
        },
      },
      account_pools: {
        cpa_unknown: {
          group: 'g1',
          model: 'm1',
          managed: true,
          policy: 'round_robin',
          accounts: [
            {
              id: 'acct-unknown',
              remaining_fraction: null,
              eligible: true,
              reason: 'no_reading',
              cooldown_until: null,
              cooldown_remaining_s: null,
              bindings: 1,
              stale: false,
              windows: [
                {
                  window: '5h',
                  headroom: 1.0,
                  official_percent: null,
                  reset_in_s: null,
                  source: 'official_unavailable',
                  fetched_at: null,
                  stale: false,
                },
                {
                  window: 'monthly',
                  headroom: 1.0,
                  official_percent: null,
                  reset_in_s: null,
                  source: 'unavailable',
                  fetched_at: null,
                  stale: false,
                },
              ],
              note: null,
            },
          ],
        },
      },
    },
  });
  await flush();

  const qHtml = app.quotaCards.innerHTML;
  assert.ok(!qHtml.includes('fill-green'), 'unknown/unmetered providers must not render green bar');
  assert.ok(!qHtml.includes('width: 100%'), 'unknown/unmetered providers must not render 100% bar');
  assert.ok(qHtml.includes('unknown (not metered)'));
  assert.ok(qHtml.includes('unknown (no valid reading)'));
  assert.ok(qHtml.includes('5h: reading unknown'));
  assert.ok(qHtml.includes('weekly: reading unknown'));
  assert.ok(qHtml.includes('resets in unknown'));
  assert.ok(!qHtml.includes('resets in reset'), 'null reset_in_s must not display a completed reset');

  const aHtml = app.accountPools.innerHTML;
  assert.ok(aHtml.includes('acct-unknown'));
  assert.ok(aHtml.includes('unknown'));
  assert.ok(aHtml.includes('5h: reading unknown'));
  assert.ok(aHtml.includes('monthly: reading unknown'));
  assert.ok(aHtml.includes('resets in unknown'));
  assert.ok(!aHtml.includes('100%'));
  assert.ok(!aHtml.includes('resets in reset'));
});

test('stale provider and stale account are explicitly marked stale and never rendered as healthy green', async () => {
  const app = boot({
    quota: {
      providers: {
        stale_plan: {
          billing: 'plan',
          cache_domain: 'stale-domain',
          headroom: 0.75,
          metered: true,
          windows: [
            {
              window: '5h',
              headroom: 0.75,
              official_percent: 25,
              reset_in_s: 1200,
              source: 'official_api',
              stale: true,
            },
            {
              window: 'weekly',
              headroom: 0.6,
              official_percent: 40,
              reset_in_s: 50000,
              source: 'official_api',
              stale: true,
            },
          ],
        },
      },
      account_pools: {
        cpa_stale: {
          group: 'g-stale',
          model: 'm-stale',
          managed: true,
          policy: 'sticky',
          accounts: [
            {
              id: 'acct-stale',
              remaining_fraction: 0.75,
              eligible: true,
              reason: 'stale_reading',
              cooldown_until: null,
              cooldown_remaining_s: null,
              bindings: 2,
              stale: true,
              windows: [
                {
                  window: '5h',
                  headroom: 0.75,
                  official_percent: 25,
                  reset_in_s: 1200,
                  source: 'official_api',
                  fetched_at: 1000,
                  stale: true,
                },
              ],
              note: 'Cached reading expired',
            },
          ],
        },
      },
    },
  });
  await flush();

  const qHtml = app.quotaCards.innerHTML;
  assert.ok(!qHtml.includes('fill-green'), 'stale provider must not render green bar');
  assert.ok(qHtml.includes('fill-stale'));
  assert.ok(qHtml.includes('60% (stale)'));
  assert.ok(qHtml.includes('official_api · stale'));
  assert.ok(qHtml.includes('5h: used 25% · 75%'));
  assert.ok(qHtml.includes('weekly: used 40% · 60%'));

  const aHtml = app.accountPools.innerHTML;
  assert.ok(aHtml.includes('acct-stale'));
  assert.ok(aHtml.includes('Stale'));
  assert.ok(aHtml.includes('75% (stale)'));
  assert.ok(!aHtml.includes('75% (ample)'));
});

test('malicious HTML in provider, account, reason, window, and note fields is escaped', async () => {
  const xssId = '<img src=x onerror=alert(1)>';
  const xssScript = '"><script>alert(2)</script>';
  const app = boot({
    quota: {
      providers: {
        [xssId]: {
          billing: xssScript,
          cache_domain: xssId,
          headroom: 0.5,
          metered: true,
          note: xssScript,
          windows: [
            {
              window: xssId,
              headroom: 0.5,
              official_percent: 50,
              reset_in_s: 600,
              source: xssScript,
              stale: false,
            },
          ],
        },
      },
      account_pools: {
        [xssId]: {
          group: xssScript,
          model: xssId,
          managed: true,
          policy: xssScript,
          note: xssId,
          accounts: [
            {
              id: xssId,
              remaining_fraction: 0.5,
              eligible: true,
              reason: xssScript,
              cooldown_until: xssScript,
              cooldown_remaining_s: null,
              bindings: 0,
              stale: false,
              windows: [
                {
                  window: xssId,
                  headroom: 0.5,
                  official_percent: 50,
                  reset_in_s: 600,
                  source: xssScript,
                  fetched_at: 1000,
                  stale: false,
                },
              ],
              note: xssId,
            },
          ],
        },
      },
    },
  });
  await flush();

  for (const html of [app.quotaCards.innerHTML, app.accountPools.innerHTML]) {
    assert.ok(!html.includes('<img'), 'raw <img> tag must never appear');
    assert.ok(!html.includes('<script'), 'raw <script> tag must never appear');
    assert.ok(html.includes('&lt;img src=x onerror=alert(1)&gt;'));
    assert.ok(html.includes('&quot;&gt;&lt;script&gt;alert(2)&lt;/script&gt;'));
  }
});

test('refreshQuotas rejects HTTP error and partial failures without claiming success', async () => {
  let mode = 'http_error';
  let quotaLoads = 0;
  const app = boot({
    quotaHandler: () => {
      quotaLoads += 1;
      return response(200, { providers: {}, account_pools: {} });
    },
    refreshHandler: () => {
      if (mode === 'http_error') {
        return response(500, { detail: 'upstream down' });
      }
      if (mode === 'partial') {
        return response(200, {
          refresh: {
            acctA: 'ok(2/2 windows)',
            acctB: 'http_502: bad gateway',
          },
        });
      }
      if (mode === 'all_failed') {
        return response(200, {
          refresh: {
            acctA: 'timeout: 10s',
          },
        });
      }
      return response(200, {
        refresh: {
          acctA: 'ok(2/2 windows)',
          acctB: 'ok(live availability confirmed; unknown windows: weekly)',
        },
      });
    },
  });
  await flush();
  const initialLoads = quotaLoads;

  // 1. HTTP 500 -> error toast, no success toast
  await app.refresh();
  assert.ok(app.toast.classList.contains('error'));
  assert.ok(/refresh failed/i.test(app.toast.innerText));
  assert.ok(!app.toast.innerText.includes('Official quota refreshed'));
  assert.strictEqual(quotaLoads, initialLoads);

  // 2. Partial failure -> error toast mentioning partial failure and reloading data
  mode = 'partial';
  await app.refresh();
  assert.ok(app.toast.classList.contains('error'));
  assert.ok(app.toast.innerText.includes('partially failed to refresh'));
  assert.ok(app.toast.innerText.includes('acctB'));
  assert.ok(!app.toast.innerText.includes('Official quota refreshed'));
  assert.strictEqual(quotaLoads, initialLoads + 1);

  // 3. All failed in 200 payload -> error toast
  mode = 'all_failed';
  await app.refresh();
  assert.ok(app.toast.classList.contains('error'));
  assert.ok(/refresh failed/i.test(app.toast.innerText));
  assert.ok(!app.toast.innerText.includes('Official quota refreshed'));
  assert.strictEqual(quotaLoads, initialLoads + 2);

  // 4. All succeeded -> non-error success toast
  mode = 'ok';
  await app.refresh();
  assert.ok(!app.toast.classList.contains('error'));
  assert.strictEqual(app.toast.innerText, 'Official quota refreshed');
  assert.strictEqual(quotaLoads, initialLoads + 3);
});

test('quota HTTP 503 updates quota and account pools with error without erasing health', async () => {
  const app = boot({
    health: {
      sessions: [],
      breakers: {},
      stats: { active: [{ alias: 'sub', provider: 'cpa', model: 'claude-sonnet-4' }], recent: [] },
    },
    quotaHandler: () => response(503, { detail: 'quota unavailable' }),
  });
  await flush();

  assert.ok(app.elements.get('current-models').innerText.includes('sub → cpa / claude-sonnet-4'));
  assert.ok(app.elements.get('sys-status-text').innerText.includes('Gateway online'));
  assert.ok(app.quotaCards.innerHTML.includes('HTTP 503'));
  assert.ok(app.accountPools.innerHTML.includes('HTTP 503'));
});

for (const [index, unknownWindow] of [
  { window: 'weekly', source: 'official_unavailable', official_percent: null, headroom: 1, reset_in_s: null },
  { window: 'weekly', source: 'unknown', official_percent: null, headroom: 1, stale: true },
  null,
].entries()) {
  test(`Unknown windows must not be represented by the remaining quota of known windows ${index}`, async () => {
    const app = boot({ quota: { providers: { partial: {
      billing: 'plan', metered: true, cache_domain: 'synthetic',
      windows: [
        { window: '5h', source: 'official_api', official_percent: 10, headroom: 0.9, reset_in_s: 1200 },
        unknownWindow,
      ],
    } }, account_pools: {} } });
    await flush();
    const html = app.quotaCards.innerHTML;
    assert.ok(html.includes('unknown (some windows have no reading)'));
    assert.ok(html.includes('Some window readings unknown'));
    assert.ok(html.includes('5h: used 10% · 90%'), 'Known per-window readings are retained');
    assert.ok(html.includes('reading unknown'));
    assert.ok(html.includes('fill-unknown'));
    assert.ok(!html.includes('fill-green'));
    assert.ok(!html.includes('width: 90%'));
  });
}

test('An empty window entry stays unknown without breaking the quota section', async () => {
  const app = boot({ quota: { providers: { unknown: {
    billing: 'plan', metered: true, windows: [null],
  } }, account_pools: {} } });
  await flush();
  assert.ok(app.quotaCards.innerHTML.includes('unknown (no valid reading)'));
  assert.ok(app.quotaCards.innerHTML.includes('reading unknown'));
  assert.ok(!app.quotaCards.innerHTML.includes('fill-green'));
});

test('When every window has a real reading, display the tightest remaining quota', async () => {
  const app = boot({ quota: { providers: { known: {
    billing: 'plan', metered: true,
    windows: [
      { window: '5h', source: 'official_api', official_percent: 0, headroom: 1 },
      { window: 'weekly', source: 'official_api', official_percent: 10, headroom: 0.9 },
    ],
  } }, account_pools: {} } });
  await flush();
  const html = app.quotaCards.innerHTML;
  assert.ok(html.includes('fill-green'));
  assert.ok(html.includes('width: 90%'));
  assert.ok(html.includes('5h: used 0% · 100%'));
  assert.ok(!html.includes('Some window readings unknown'));
});
