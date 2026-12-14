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
    textContent: '',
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

function makeExternalSubPayload(overrides = {}) {
  return {
    configured: true,
    label: 'Gemini 4 Hydrogen',
    channel: 'seatmux',
    native_cli: 'agy',
    agent: 'antigravity',
    requested_model: 'gemini-4-hydrogen-medium',
    served_model: 'gemini-4-hydrogen-medium',
    ready: true,
    error: null,
    enabled_accounts: 2,
    accounts: [
      { name: 'a', max_parallel: 1 },
      { name: 'b', max_parallel: 1 },
    ],
    quota: {
      group: 'gemini',
      source: 'SeatMux official CLI snapshot',
      fresh_accounts: 1,
      stale_accounts: 1,
      unknown_accounts: 0,
      best_headroom: 0.6,
      last_observed_at: 1800000000,
    },
    recent_runs: [
      {
        account: 'a',
        model: 'gemini-4-hydrogen-medium',
        status: 'success',
        native_exit_code: 0,
        duration_seconds: 2,
        finished: 1800000000,
      },
    ],
    history_source: 'SeatMux (all entry points, not gateway delegation records alone)',
    ...overrides,
  };
}

function makeModelConfigPayload() {
  const executionTargets = [
    {
      id: 'wk-hy4', agent: 'claude_code', gateway: 'workbuddy', model: 'hy4-preview-f',
      account: { mode: 'configured', ref: 'workbuddy_hy4' },
      provider: 'workbuddy_hy4', capabilities: ['messages'], alias: 'agentos-target-wk-hy4',
    },
    {
      id: 'hydrogen4', agent: 'agy', gateway: 'seatmux', model: 'gemini-4-hydrogen-medium',
      account: { mode: 'auto', ref: 'antigravity' },
      provider: null, capabilities: ['native_task'], alias: null,
    },
    {
      id: 'cpa-luna', agent: 'claude_code', gateway: 'cpa', model: 'gpt-5.6-luna',
      account: { mode: 'auto', ref: 'cliproxy_codex_luna' },
      provider: 'cliproxy_codex_luna', capabilities: ['messages'], alias: 'agentos-target-cpa-luna',
    },
  ];
  const side = {
    providers: [
      { id: 'workbuddy_hy4', models: ['hy4-preview-f'] },
      { id: 'cliproxy_codex_luna', models: ['gpt-5.6-luna'] },
      { id: 'deepseek_anthropic', models: ['deepseek-flash'] },
    ],
    aliases: {
      'agentos-superior': [{ provider: 'deepseek_anthropic', model: 'deepseek-flash' }],
    },
    execution_targets: executionTargets,
    model_pools: { 'agentos-subordinate': ['wk-hy4', 'hydrogen4', 'cpa-luna'] },
  };
  return {
    revision: 'a'.repeat(64),
    running: side,
    candidate: side,
    diff: { providers: [], aliases: [], changed: false },
    candidate_error: null,
    candidate_initialized_from_live: false,
  };
}

function elementText(el) {
  return [el.textContent, el.innerText, el.innerHTML].filter(Boolean).join('\n');
}

function boot({
  externalSub = makeExternalSubPayload(),
  externalSubHandler,
  health = { sessions: [], breakers: {}, stats: { active: [], recent: [] } },
  healthHandler,
  quota = { providers: {}, account_pools: {} },
  modelConfig = makeModelConfigPayload(),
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
    'top-pool-superior',
    'top-pool-subordinate',
    'top-pool-note-superior',
    'top-pool-note-subordinate',
    'external-sub-status',
    'external-sub-accounts',
    'external-sub-quota',
    'external-sub-runs',
  ]) {
    elements.set(id, makeElement(id));
  }

  const fetchCalls = [];
  const intervals = [];
  const context = vm.createContext({
    console: { log() {}, warn() {}, error() {} },
    Date,
    Intl,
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
      if (call.url === '/admin/external-sub') {
        if (externalSubHandler) return Promise.resolve().then(() => externalSubHandler(call));
        return Promise.resolve(
          response(200, typeof externalSub === 'function' ? externalSub() : externalSub),
        );
      }
      if (call.url === '/admin/health') {
        if (healthHandler) return Promise.resolve().then(() => healthHandler(call));
        return Promise.resolve(response(200, typeof health === 'function' ? health() : health));
      }
      if (call.url === '/admin/quota') {
        return Promise.resolve(response(200, quota));
      }
      if (call.url === '/admin/providers') {
        return Promise.resolve(response(200, { providers: [] }));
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
    externalStatus: elements.get('external-sub-status'),
    externalAccounts: elements.get('external-sub-accounts'),
    externalQuota: elements.get('external-sub-quota'),
    externalRuns: elements.get('external-sub-runs'),
    currentModels: elements.get('current-models'),
    recentModels: elements.get('recent-models'),
    topPoolSubordinate: elements.get('top-pool-subordinate'),
    load: () => vm.runInContext('loadAllData()', context),
  };
}

async function flush() {
  for (let i = 0; i < 8; i += 1) {
    await new Promise(resolve => setImmediate(resolve));
  }
}

test('dashboard shows one unified Sub pool with agent/gateway/model/account and keeps Hydrogen backend separate', () => {
  assert.ok(dashboardHtml.includes('id="external-sub-status"'));
  assert.ok(dashboardHtml.includes('id="external-sub-accounts"'));
  assert.ok(dashboardHtml.includes('id="external-sub-quota"'));
  assert.ok(dashboardHtml.includes('id="external-sub-runs"'));

  assert.ok(dashboardHtml.includes('<div class="card" id="http-sub-compat">'));
  assert.doesNotMatch(dashboardHtml, /<details\b[^>]*\bid="http-sub-compat"/);
  assert.ok(dashboardHtml.includes('Sub · Unified execution pool'));
  assert.ok(dashboardHtml.includes('Each target explicitly records agent, gateway, model, and account'));
  assert.ok(!dashboardHtml.includes('Sub · Gemini 4 Hydrogen'));
  assert.ok(dashboardHtml.indexOf('id="top-pool-subordinate"') < dashboardHtml.indexOf('id="external-sub-status"'));
  assert.ok(!dashboardHtml.includes('Preferred Sub · Gemini'));
  assert.ok(!dashboardHtml.includes('Preferred external Sub:'));

  assert.ok(dashboardScript.includes('loadAllData'));
  assert.ok(dashboardScript.includes('loadExternalSub'));
  assert.ok(dashboardScript.includes('/admin/external-sub'));
});

test('unlimited, finite and unknown account parallelism render without a fake cap', async () => {
  const payload = makeExternalSubPayload();
  payload.accounts = [
    { name: 'unlimited', max_parallel: 0 },
    { name: 'finite', max_parallel: 37 },
    { name: 'unknown', max_parallel: null },
    { name: 'invalid', max_parallel: -1 },
  ];
  const app = boot({ externalSub: payload });
  await flush();
  const text = elementText(app.externalAccounts);
  assert.ok(text.includes('unlimited · no per-account concurrency limit'));
  assert.ok(text.includes('finite · concurrency limit 37'));
  assert.ok(text.includes('unknown · concurrency limit unknown'));
  assert.ok(text.includes('invalid · concurrency limit unknown'));
  assert.doesNotMatch(text, /concurrency limit 0|concurrency limit -1/);
});

test('all four external sub regions render Hydrogen model cleanly and keep HTTP activity separate', async () => {
  const app = boot({
    externalSub: makeExternalSubPayload(),
    health: {
      sessions: [],
      breakers: {},
      stats: { active: [], recent: [] },
    },
  });
  await flush();

  const extCalls = app.fetchCalls.filter(c => c.url === '/admin/external-sub');
  assert.ok(extCalls.length >= 1);
  assert.equal(extCalls[0].options.cache, 'no-store');

  const statusText = elementText(app.externalStatus);
  assert.ok(statusText.includes('Gemini 4 Hydrogen'));
  assert.ok(statusText.includes('gemini-4-hydrogen-medium'));
  assert.match(statusText, /ready/i);
  assert.ok(!statusText.includes('gemini-3.8-flash-high'));
  assert.doesNotMatch(statusText, /flash/i);

  const accountsText = elementText(app.externalAccounts);
  assert.ok(accountsText.includes('2'));
  assert.ok(accountsText.includes('a'));
  assert.ok(accountsText.includes('b'));

  const quotaText = elementText(app.externalQuota);
  assert.ok(quotaText.includes('SeatMux official CLI snapshot'));
  assert.ok(quotaText.includes('1'));
  assert.ok(quotaText.includes('0'));

  const runsText = elementText(app.externalRuns);
  assert.ok(runsText.includes('a'));
  assert.ok(runsText.includes('gemini-4-hydrogen-medium'));
  assert.ok(runsText.includes('success'));
  assert.ok(runsText.includes('0'));
  assert.ok(runsText.includes('2'));
  assert.ok(runsText.includes('SeatMux'));

  // The unified Sub pool renders WK, Hydrogen, and CPA with all four attributes; no old Gemini entry remains.
  const poolText = app.topPoolSubordinate.innerHTML;
  assert.ok(poolText.includes('hy4-preview-f'));
  assert.ok(poolText.includes('gemini-4-hydrogen-medium'));
  assert.ok(poolText.includes('gpt-5.6-luna'));
  assert.ok(poolText.includes('workbuddy'));
  assert.ok(poolText.includes('seatmux'));
  assert.ok(poolText.includes('cpa'));
  assert.ok(poolText.includes('agent'));
  assert.ok(poolText.includes('gateway'));
  assert.ok(poolText.includes('account'));
  assert.ok(!poolText.includes('gemini-3.8-flash-high'));
  assert.ok(!elementText(app.currentModels).includes('gemini-4-hydrogen-medium'));
  assert.ok(!elementText(app.recentModels).includes('gemini-4-hydrogen-medium'));
});

test('served_model null renders explicit unknown state', async () => {
  const app = boot({
    externalSub: makeExternalSubPayload({ served_model: null }),
  });
  await flush();

  const statusText = elementText(app.externalStatus);
  assert.ok(statusText.includes('gemini-4-hydrogen-medium'));
  assert.match(statusText, /unknown|unknown/i);
});

test('unconfigured external sub renders explicit unconfigured notice without healthy quota', async () => {
  const app = boot({
    externalSub: makeExternalSubPayload({
      configured: false,
      ready: false,
      error: 'not configured',
      served_model: null,
      enabled_accounts: 0,
      accounts: [],
      quota: null,
      recent_runs: [],
    }),
  });
  await flush();

  const statusText = elementText(app.externalStatus);
  assert.match(statusText, /not configured/i);
  assert.doesNotMatch(statusText, /ready/);

  const quotaText = elementText(app.externalQuota);
  assert.doesNotMatch(quotaText, /100%|full|healthy|ample|normal/);
});

test('missing or empty quota never shows full or healthy status', async () => {
  const app = boot({
    externalSub: makeExternalSubPayload({
      enabled_accounts: 0,
      accounts: [],
      quota: {
        group: 'gemini',
        source: 'SeatMux official CLI snapshot',
        fresh_accounts: 0,
        stale_accounts: 0,
        unknown_accounts: 0,
        best_headroom: null,
        last_observed_at: null,
        error: 'quota unavailable',
      },
    }),
  });
  await flush();

  const quotaText = elementText(app.externalQuota);
  assert.doesNotMatch(quotaText, /100%|full|healthy|ample|normal/);
});

test('external-sub fetch failure degrades external regions without breaking HTTP health', async () => {
  let failExternal = false;
  const app = boot({
    externalSubHandler: () => {
      if (failExternal) return response(500, { detail: 'external sub down' });
      return response(200, makeExternalSubPayload());
    },
  });
  await flush();

  assert.ok(elementText(app.externalStatus).includes('Gemini 4 Hydrogen'));

  failExternal = true;
  await app.load();
  await flush();

  const statusText = elementText(app.externalStatus);
  assert.match(statusText, /Failed to read external Sub status/i);
  assert.doesNotMatch(statusText, /ready/);
  assert.ok(app.elements.get('sys-status-text').innerText.includes('Gateway online'));
});

for (const oldStatus of [200, 500]) {
  test(`older external-sub response ${oldStatus} cannot overwrite newer state`, async () => {
    let finishOld;
    let calls = 0;
    const app = boot({
      externalSubHandler: () => {
        calls += 1;
        if (calls === 1) {
          return new Promise(resolve => { finishOld = resolve; });
        }
        return response(200, makeExternalSubPayload({
          label: 'New Hydrogen',
          accounts: [{ name: 'new-acc', max_parallel: 1 }],
          enabled_accounts: 1,
          recent_runs: [{
            account: 'new-acc',
            model: 'gemini-4-hydrogen-medium',
            status: 'success',
            native_exit_code: 0,
            duration_seconds: 1,
            finished: 1800000010,
          }],
        }));
      },
    });
    await flush();

    await app.load();
    await flush();
    assert.ok(elementText(app.externalStatus).includes('New Hydrogen'));
    assert.ok(elementText(app.externalAccounts).includes('new-acc'));

    finishOld(response(oldStatus, makeExternalSubPayload({
      label: 'Old Hydrogen',
      accounts: [{ name: 'old-acc', max_parallel: 1 }],
      enabled_accounts: 1,
    })));
    await flush();

    assert.ok(elementText(app.externalStatus).includes('New Hydrogen'));
    assert.ok(!elementText(app.externalStatus).includes('Old Hydrogen'));
    assert.ok(elementText(app.externalAccounts).includes('new-acc'));
    assert.ok(!elementText(app.externalAccounts).includes('old-acc'));
  });
}

test('HTML payloads in external-sub fields never become executable HTML', async () => {
  const xss = '<img src=x onerror=alert(1)>';
  const app = boot({
    externalSub: makeExternalSubPayload({
      label: xss,
      requested_model: xss,
      served_model: xss,
      error: xss,
      accounts: [{ name: xss, max_parallel: 1 }],
      quota: {
        group: 'gemini',
        source: xss,
        fresh_accounts: 1,
        stale_accounts: 0,
        unknown_accounts: 0,
        best_headroom: 0.5,
        last_observed_at: 1800000000,
      },
      recent_runs: [{
        account: xss,
        model: xss,
        status: 'success',
        native_exit_code: 0,
        duration_seconds: 2,
        finished: 1800000000,
      }],
      history_source: xss,
    }),
  });
  await flush();

  for (const el of [app.externalStatus, app.externalAccounts, app.externalQuota, app.externalRuns]) {
    assert.ok(!el.innerHTML.includes('<img'), `${el.id} must not contain unescaped <img>`);
    assert.ok(!el.innerHTML.includes('onerror='), `${el.id} must not contain unescaped onerror=`);
    assert.ok(
      elementText(el).includes(xss) || el.innerHTML.includes('&lt;img'),
      `${el.id} should still render the escaped or textContent value`,
    );
  }
});
