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

const REVISION = 'a'.repeat(64);
const NEXT_REVISION = 'b'.repeat(64);

function rows(list) {
  return list.map(([provider, model]) => ({ provider, model }));
}

function side(superior, subordinate, other = [['alpha', 'a1']]) {
  return {
    providers: [
      { id: 'alpha', models: ['a1', 'a2'] },
      { id: 'beta', models: ['b1'] },
    ],
    aliases: {
      'agentos-superior': rows(superior),
      'agentos-subordinate': rows(subordinate),
      other: rows(other),
    },
  };
}

function makeConfig({
  superior = [['alpha', 'a1'], ['alpha', 'a2']],
  subordinate = [['beta', 'b1']],
  revision = REVISION,
  runningSuperior,
  runningSubordinate,
} = {}) {
  return {
    revision,
    running: side(
      runningSuperior || superior,
      runningSubordinate || subordinate,
    ),
    candidate: side(superior, subordinate),
    diff: { providers: [], aliases: [], changed: false },
    candidate_error: null,
    candidate_initialized_from_live: false,
  };
}

const CANONICAL_TARGETS = [
  {
    id: 'wk-target', agent: 'claude_code', gateway: 'workbuddy', model: 'wk-model',
    account: { mode: 'configured', ref: 'workbuddy' }, provider: 'wk-provider',
    capabilities: ['messages'], alias: 'agentos-target-wk-target',
  },
  {
    id: 'hydrogen-target', agent: 'agy', gateway: 'seatmux', model: 'gemini-4-hydrogen-medium',
    account: { mode: 'auto', ref: null }, provider: null, capabilities: ['native_task'], alias: null,
  },
  {
    id: 'cpa-target', agent: 'claude_code', gateway: 'cpa', model: 'cpa-model',
    account: { mode: 'configured', ref: 'cpa-account' }, provider: 'cpa-provider',
    capabilities: ['messages'], alias: 'agentos-target-cpa-target',
  },
];

function canonicalSide({ targets = CANONICAL_TARGETS, pool = ['wk-target', 'hydrogen-target', 'cpa-target'] } = {}) {
  const httpRows = targets
    .filter(target => target.provider)
    .map(target => ({ provider: target.provider, model: target.model }));
  return {
    providers: [
      { id: 'wk-provider', models: ['wk-model'] },
      { id: 'cpa-provider', models: ['cpa-model'] },
    ],
    aliases: {
      'agentos-superior': rows([['cpa-provider', 'cpa-model']]),
      'agentos-subordinate': httpRows,
    },
    execution_targets: targets,
    model_pools: { 'agentos-subordinate': pool },
  };
}

function makeCanonicalConfig({
  runningTargets = CANONICAL_TARGETS,
  candidateTargets = CANONICAL_TARGETS,
  runningPool = ['wk-target', 'hydrogen-target', 'cpa-target'],
  candidatePool = runningPool,
  diff = { providers: [], aliases: [], changed: false },
} = {}) {
  return {
    revision: REVISION,
    running: canonicalSide({ targets: runningTargets, pool: runningPool }),
    candidate: canonicalSide({ targets: candidateTargets, pool: candidatePool }),
    diff,
    candidate_error: null,
    candidate_initialized_from_live: false,
  };
}

function writeResponse(config) {
  return response(200, {
    ...config,
    saved: true,
    published: false,
    notice: 'Candidate saved, running config unchanged',
  });
}

function response(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: () => null },
    json: async () => body,
  };
}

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

function boot({ modelConfig = makeConfig(), modelConfigHandler, writeHandler } = {}) {
  const elements = new Map();
  for (const id of [
    'provider-controls',
    'toast',
    'quota-cards',
    'sys-status',
    'sys-status-text',
    'session-table-body',
    'breaker-table-body',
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
      const method = options.method || 'GET';
      if (method !== 'GET') {
        return Promise.resolve().then(() => writeHandler(call));
      }
      if (call.url === '/admin/model-config') {
        return Promise.resolve().then(() =>
          modelConfigHandler ? modelConfigHandler(call) : response(200, modelConfig),
        );
      }
      if (call.url === '/admin/quota') return Promise.resolve(response(200, { providers: {} }));
      if (call.url === '/admin/health') {
        return Promise.resolve(response(200, { sessions: [], breakers: {} }));
      }
      if (call.url === '/admin/providers') return Promise.resolve(response(200, { providers: [] }));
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
    list: elements.get('model-pool-list'),
    status: elements.get('model-pool-status'),
    toast: elements.get('toast'),
    modelGets: () => fetchCalls.filter(
      call => call.url === '/admin/model-config' && !call.options.method,
    ),
    writeCalls: () => fetchCalls.filter(
      call => call.options && call.options.method && call.options.method !== 'GET',
    ),
  };
}

async function flush() {
  for (let i = 0; i < 8; i += 1) {
    await new Promise(resolve => setImmediate(resolve));
  }
}

function actionButton(pool, action, index) {
  return {
    getAttribute(name) {
      if (name === 'data-pool-name') return pool;
      if (name === 'data-pool-action') return action;
      if (name === 'data-pool-index') return String(index);
      return null;
    },
    closest(selector) {
      return selector === 'button[data-pool-action]' ? this : null;
    },
  };
}

function addSelect(pool, provider, model) {
  return {
    value: JSON.stringify([provider, model]),
    getAttribute(name) {
      return name === 'data-pool-add-select' ? pool : null;
    },
  };
}

function addCanonicalSelect(pool, targetId) {
  return {
    value: `target:${targetId}`,
    getAttribute(name) {
      return name === 'data-pool-add-select' ? pool : null;
    },
  };
}

function addButton(pool) {
  return {
    getAttribute(name) {
      return name === 'data-pool-add' ? pool : null;
    },
    closest(selector) {
      return selector === 'button[data-pool-add]' ? this : null;
    },
  };
}

function selectPoolTarget(app, pool, provider, model) {
  app.list.dispatch('change', { target: addSelect(pool, provider, model) });
}

function clickPoolAction(app, pool, action, index) {
  app.list.dispatch('click', { target: actionButton(pool, action, index) });
}

function clickPoolAdd(app, pool) {
  app.list.dispatch('click', { target: addButton(pool) });
}

function buttonTag(html, pool, action, index) {
  const re = new RegExp(
    `<button[^>]*data-pool-action="${action}"[^>]*data-pool-name="${pool}"[^>]*data-pool-index="${index}"[^>]*>`,
  );
  const match = html.match(re);
  assert.ok(match, `missing button ${pool}/${action}/${index}`);
  return match[0];
}

// --------------------------------------------------------------------------- Structure

test('dashboard script and markup expose both ordered role pools', () => {
  assert.ok(dashboardHtml.includes('id="model-pool-list"'));
  assert.ok(dashboardHtml.includes('id="model-pool-status"'));
  assert.ok(dashboardScript.includes("'/admin/model-config/pools'"));
  assert.ok(dashboardScript.includes('agentos-superior'));
  assert.ok(dashboardScript.includes('agentos-subordinate'));
  // Top pool cards are data-driven containers; no hard-coded model names.
  assert.ok(dashboardHtml.includes('id="top-pool-superior"'));
  assert.ok(dashboardHtml.includes('id="top-pool-subordinate"'));
  assert.ok(dashboardHtml.includes('id="top-pool-note-superior"'));
  assert.ok(dashboardHtml.includes('id="top-pool-note-subordinate"'));
  assert.ok(!dashboardHtml.includes('gpt-6.1-terra'));
});

// --------------------------------------------------------------------------- Top pool cards (actual running configuration)

const RUNNING_SUPERIOR = [
  ['cliproxy_codex_anthropic', 'gpt-6.1-sol'],
  ['antigravity_opus', 'claude-opus-4-6-thinking'],
  ['deepseek_anthropic', 'deepseek-flash'],
];
const RUNNING_SUBORDINATE = [
  ['antigravity_gemini', 'gemini-3.8-flash-high'],
  ['deepseek_anthropic', 'deepseek-flash'],
];

function assertPoolOrder(html, expected) {
  let cursor = -1;
  for (const [provider, model] of expected) {
    const needle = `${provider} / ${model}`;
    const index = html.indexOf(needle);
    assert.ok(index >= 0, `missing ${needle}`);
    assert.ok(index > cursor, `${needle} is out of order`);
    cursor = index;
  }
}

test('top cards render the full ordered running members (sol/opus/ds)', async () => {
  const app = boot({
    modelConfig: makeConfig({
      superior: RUNNING_SUPERIOR,
      subordinate: RUNNING_SUBORDINATE,
    }),
  });
  await flush();

  const superior = app.elements.get('top-pool-superior').innerHTML;
  const subordinate = app.elements.get('top-pool-subordinate').innerHTML;

  assertPoolOrder(superior, RUNNING_SUPERIOR);
  assertPoolOrder(subordinate, RUNNING_SUBORDINATE);
  // Retain numbering and order.
  assert.ok(superior.includes('1. cliproxy_codex_anthropic / gpt-6.1-sol'));
  assert.ok(superior.includes('2. antigravity_opus / claude-opus-4-6-thinking'));
  assert.ok(superior.includes('3. deepseek_anthropic / deepseek-flash'));
  // Keep the .model-row visual structure: first row primary, the others secondary.
  assert.match(superior, /class="model-row primary"/);
  assert.match(superior, /class="model-row secondary"/);
  assert.equal((superior.match(/class="model-row /g) || []).length, RUNNING_SUPERIOR.length);
  // Matching configurations show no mismatch notice.
  assert.match(app.elements.get('top-pool-note-superior').innerText, /The candidate matches running/);
  assert.doesNotMatch(app.elements.get('top-pool-note-superior').innerText, /differs/);
  assert.ok(!dashboardHtml.includes('gpt-6.1-terra'));
});

test('top cards keep showing running members when candidate differs', async () => {
  // The candidate has one fewer member and a different order; top cards must still show all three running members.
  const app = boot({
    modelConfig: makeConfig({
      superior: [RUNNING_SUPERIOR[2], RUNNING_SUPERIOR[0]],
      subordinate: [RUNNING_SUBORDINATE[0]],
      runningSuperior: RUNNING_SUPERIOR,
      runningSubordinate: RUNNING_SUBORDINATE,
    }),
  });
  await flush();

  const superior = app.elements.get('top-pool-superior').innerHTML;
  assertPoolOrder(superior, RUNNING_SUPERIOR);
  assert.equal((superior.match(/class="model-row /g) || []).length, RUNNING_SUPERIOR.length);
  assert.match(
    app.elements.get('top-pool-note-superior').innerText,
    /The candidate differs from running and takes effect after publish/,
  );
  assert.match(
    app.elements.get('top-pool-note-subordinate').innerText,
    /The candidate differs from running and takes effect after publish/,
  );
});

test('canonical top card reports execution target attribute changes', async () => {
  const changedTargets = CANONICAL_TARGETS.map(target => target.id === 'wk-target'
    ? { ...target, gateway: 'workbuddy-v2', account: { mode: 'auto', ref: null } }
    : target);
  const app = boot({ modelConfig: makeCanonicalConfig({
    candidateTargets: changedTargets,
    diff: {
      changed: true,
      execution_targets: [{
        id: 'wk-target',
        before: CANONICAL_TARGETS[0],
        after: changedTargets[0],
        changed: {
          gateway: { before: 'workbuddy', after: 'workbuddy-v2' },
          account: { before: CANONICAL_TARGETS[0].account, after: changedTargets[0].account },
        },
      }],
      model_pools: [],
    },
  }) });
  await flush();

  const subordinate = app.elements.get('top-pool-subordinate').innerHTML;
  assert.match(subordinate, /wk-target/);
  assert.match(subordinate, /account selection policy/);
  assert.match(
    app.elements.get('top-pool-note-subordinate').innerText,
    /Candidate diff: execution_targets: wk-target \[gateway, account\]/,
  );
  assert.match(subordinate, /actual selected account: task result unknown/);
});

test('top cards escape provider/model names from running config', async () => {
  const evilProvider = 'evil"<img src=x onerror=alert(1)>';
  const evilModel = 'm"<b>';
  const app = boot({
    modelConfig: makeConfig({
      superior: [[evilProvider, evilModel]],
      subordinate: [['beta', 'b1']],
    }),
  });
  await flush();

  const html = app.elements.get('top-pool-superior').innerHTML;
  assert.ok(html.includes('&lt;img src=x'));
  assert.ok(html.includes('&quot;&lt;b&gt;'));
  assert.ok(!html.includes('<img src=x'));
  assert.ok(!html.includes('<b>'));
});

test('top cards show a loading placeholder before config arrives', async () => {
  let resolveConfig;
  const pending = new Promise(resolve => { resolveConfig = resolve; });
  const app = boot({ modelConfigHandler: () => pending });
  await flush();

  assert.match(app.elements.get('top-pool-superior').innerHTML, /Loading/);

  resolveConfig(response(200, makeConfig({
    superior: RUNNING_SUPERIOR,
    subordinate: RUNNING_SUBORDINATE,
  })));
  await flush();
  assert.match(app.elements.get('top-pool-superior').innerHTML, /gpt-6\.1-sol/);
});

test('top cards show an explicit notice when running config is missing', async () => {
  // Missing running data on candidate-read failure must neither render empty cards nor substitute candidate data for running state.
  const app = boot({
    modelConfig: {
      revision: REVISION,
      running: null,
      candidate: side(RUNNING_SUPERIOR, RUNNING_SUBORDINATE),
      diff: null,
      candidate_error: 'Candidate YAML cannot be parsed',
      candidate_initialized_from_live: false,
    },
  });
  await flush();

  const superior = app.elements.get('top-pool-superior').innerHTML;
  assert.ok(superior.length > 0);
  assert.match(superior, /The running model configuration is missing or not loaded yet/);
  assert.doesNotMatch(superior, /cliproxy_codex_anthropic/);
});

// --------------------------------------------------------------------------- Read-only rendering

test('both pools render ordered members and disable top/bottom boundaries', async () => {
  const app = boot();
  await flush();

  const html = app.list.innerHTML;
  assert.match(html, /Super \(agentos-superior\)/);
  assert.match(html, /Sub \(agentos-subordinate\)/);
  assert.match(html, /1\. alpha \/ a1/);
  assert.match(html, /2\. alpha \/ a2/);
  assert.match(html, /1\. beta \/ b1/);

  assert.match(buttonTag(html, 'agentos-superior', 'top', 0), /disabled/);
  assert.match(buttonTag(html, 'agentos-superior', 'up', 0), /disabled/);
  assert.match(buttonTag(html, 'agentos-superior', 'down', 1), /disabled/);
  assert.match(buttonTag(html, 'agentos-superior', 'bottom', 1), /disabled/);
  assert.doesNotMatch(buttonTag(html, 'agentos-superior', 'remove', 0), /disabled/);
  // Single-member pool: its last member cannot be removed.
  assert.match(buttonTag(html, 'agentos-subordinate', 'remove', 0), /disabled/);

  assert.match(html, /data-pool-add-select="agentos-superior"/);
  assert.match(html, /data-pool-add="agentos-superior"/);
  assert.match(html, /alpha \/ a1/);
  assert.equal(app.writeCalls().length, 0);
});

test('candidate error disables the pool area and never writes', async () => {
  const broken = {
    revision: REVISION,
    running: side([['alpha', 'a1']], [['beta', 'b1']]),
    candidate: null,
    diff: null,
    candidate_error: 'Candidate YAML cannot be parsed',
    candidate_initialized_from_live: false,
  };
  const app = boot({ modelConfig: broken });
  await flush();

  assert.match(app.status.innerText, /YAML cannot be parsed/);
  assert.equal(app.list.innerHTML, '');
  selectPoolTarget(app, 'agentos-superior', 'alpha', 'a1');
  clickPoolAdd(app, 'agentos-superior');
  await flush();
  assert.equal(app.writeCalls().length, 0);
});

// --------------------------------------------------------------------------- Addition

test('adding a model PUTs the full ordered sequence with revision', async () => {
  let writeCall;
  const after = makeConfig({
    superior: [['alpha', 'a1'], ['alpha', 'a2'], ['beta', 'b1']],
    revision: NEXT_REVISION,
  });
  const app = boot({
    writeHandler(call) {
      writeCall = call;
      return writeResponse(after);
    },
  });
  await flush();

  selectPoolTarget(app, 'agentos-superior', 'beta', 'b1');
  clickPoolAdd(app, 'agentos-superior');
  await flush();

  assert.equal(app.writeCalls().length, 1);
  assert.equal(writeCall.url, '/admin/model-config/pools');
  assert.equal(writeCall.options.method, 'PUT');
  assert.equal(writeCall.options.headers['Content-Type'], 'application/json');
  assert.deepEqual(JSON.parse(writeCall.options.body), {
    pool: 'agentos-superior',
    targets: [
      { provider: 'alpha', model: 'a1' },
      { provider: 'alpha', model: 'a2' },
      { provider: 'beta', model: 'b1' },
    ],
    revision: REVISION,
  });
  assert.match(app.list.innerHTML, /3\. beta \/ b1/);
  assert.equal(app.toast.innerText, 'Candidate saved, running config unchanged, takes effect after acceptance and publish');
  assert.equal(app.toast.classList.contains('error'), false);
});

test('canonical target dropdown is sorted by target id', async () => {
  const targets = [CANONICAL_TARGETS[2], CANONICAL_TARGETS[0], CANONICAL_TARGETS[1]];
  const app = boot({ modelConfig: makeCanonicalConfig({ runningTargets: targets, candidateTargets: targets }) });
  await flush();

  const html = app.list.innerHTML;
  const first = html.indexOf('value="target:cpa-target"');
  const second = html.indexOf('value="target:hydrogen-target"');
  const third = html.indexOf('value="target:wk-target"');
  assert.ok(first >= 0 && first < second && second < third);
});

test('canonical add sends ordered string target ids', async () => {
  let writeCall;
  const app = boot({
    modelConfig: makeCanonicalConfig({ candidatePool: ['wk-target', 'hydrogen-target'] }),
    writeHandler(call) {
      writeCall = call;
      return writeResponse(makeCanonicalConfig());
    },
  });
  await flush();

  // Canonical pools use target:<id>, not provider/model objects.
  app.list.dispatch('change', { target: addCanonicalSelect('agentos-subordinate', 'cpa-target') });
  clickPoolAdd(app, 'agentos-subordinate');
  await flush();

  assert.deepEqual(JSON.parse(writeCall.options.body).targets, [
    'wk-target', 'hydrogen-target', 'cpa-target',
  ]);
});

test('duplicate member is rejected locally without a write', async () => {
  const app = boot();
  await flush();

  selectPoolTarget(app, 'agentos-superior', 'alpha', 'a1');
  clickPoolAdd(app, 'agentos-superior');
  await flush();

  assert.equal(app.writeCalls().length, 0);
  assert.match(app.toast.innerText, /already in the model pool/);
  assert.equal(app.toast.classList.contains('error'), true);
});

// --------------------------------------------------------------------------- Removal / ordering

test('remove sends the remaining ordered sequence', async () => {
  let body;
  const after = makeConfig({
    superior: [['alpha', 'a1']],
    revision: NEXT_REVISION,
  });
  const app = boot({
    writeHandler(call) {
      body = JSON.parse(call.options.body);
      return writeResponse(after);
    },
  });
  await flush();

  clickPoolAction(app, 'agentos-superior', 'remove', 1);
  await flush();

  assert.deepEqual(body.targets, [{ provider: 'alpha', model: 'a1' }]);
  assert.doesNotMatch(app.list.innerHTML, /2\. alpha \/ a2/);
});

test('canonical remove sends remaining string target ids', async () => {
  let body;
  const app = boot({
    modelConfig: makeCanonicalConfig(),
    writeHandler(call) {
      body = JSON.parse(call.options.body);
      return writeResponse(makeCanonicalConfig({
        runningPool: ['wk-target', 'hydrogen-target'],
        candidatePool: ['wk-target', 'hydrogen-target'],
      }));
    },
  });
  await flush();

  clickPoolAction(app, 'agentos-subordinate', 'remove', 1);
  await flush();

  assert.deepEqual(body.targets, ['wk-target', 'cpa-target']);
});

test('last member cannot be removed locally', async () => {
  const app = boot();
  await flush();

  clickPoolAction(app, 'agentos-subordinate', 'remove', 0);
  await flush();

  assert.equal(app.writeCalls().length, 0);
  assert.match(app.toast.innerText, /keep at least one member/);
});

test('up sends the swapped full sequence', async () => {
  let body;
  const after = makeConfig({
    superior: [['alpha', 'a2'], ['alpha', 'a1']],
    revision: NEXT_REVISION,
  });
  const app = boot({
    writeHandler(call) {
      body = JSON.parse(call.options.body);
      return writeResponse(after);
    },
  });
  await flush();

  clickPoolAction(app, 'agentos-superior', 'up', 1);
  await flush();

  assert.deepEqual(body.targets, [
    { provider: 'alpha', model: 'a2' },
    { provider: 'alpha', model: 'a1' },
  ]);
  assert.equal(body.revision, REVISION);
  assert.match(app.list.innerHTML, /1\. alpha \/ a2/);
});

test('canonical reorder sends string target ids in the new order', async () => {
  let body;
  const app = boot({
    modelConfig: makeCanonicalConfig(),
    writeHandler(call) {
      body = JSON.parse(call.options.body);
      return writeResponse(makeCanonicalConfig({
        runningPool: ['hydrogen-target', 'wk-target', 'cpa-target'],
        candidatePool: ['hydrogen-target', 'wk-target', 'cpa-target'],
      }));
    },
  });
  await flush();

  clickPoolAction(app, 'agentos-subordinate', 'up', 1);
  await flush();

  assert.deepEqual(body.targets, ['hydrogen-target', 'wk-target', 'cpa-target']);
  assert.equal(body.revision, REVISION);
});

test('down sends the swapped full sequence', async () => {
  let body;
  const after = makeConfig({
    superior: [['alpha', 'a2'], ['alpha', 'a1']],
    revision: NEXT_REVISION,
  });
  const app = boot({
    writeHandler(call) {
      body = JSON.parse(call.options.body);
      return writeResponse(after);
    },
  });
  await flush();

  clickPoolAction(app, 'agentos-superior', 'down', 0);
  await flush();

  assert.deepEqual(body.targets, [
    { provider: 'alpha', model: 'a2' },
    { provider: 'alpha', model: 'a1' },
  ]);
});

test('top and bottom move to the boundaries and are no-ops there', async () => {
  let body;
  const after = makeConfig({
    superior: [['alpha', 'a2'], ['alpha', 'a1']],
    revision: NEXT_REVISION,
  });
  const app = boot({
    writeHandler(call) {
      body = JSON.parse(call.options.body);
      return writeResponse(after);
    },
  });
  await flush();

  clickPoolAction(app, 'agentos-superior', 'top', 1);
  await flush();
  assert.deepEqual(body.targets, [
    { provider: 'alpha', model: 'a2' },
    { provider: 'alpha', model: 'a1' },
  ]);
  assert.equal(app.writeCalls().length, 1);
});

test('bottom moves to the end and boundary actions do not write', async () => {
  let body;
  const after = makeConfig({
    superior: [['alpha', 'a2'], ['alpha', 'a1']],
    revision: NEXT_REVISION,
  });
  const app = boot({
    writeHandler(call) {
      body = JSON.parse(call.options.body);
      return writeResponse(after);
    },
  });
  await flush();

  clickPoolAction(app, 'agentos-superior', 'bottom', 0);
  await flush();
  assert.deepEqual(body.targets, [
    { provider: 'alpha', model: 'a2' },
    { provider: 'alpha', model: 'a1' },
  ]);

  // New operation: a boundary click must not create a second write.
  clickPoolAction(app, 'agentos-superior', 'top', 0);
  clickPoolAction(app, 'agentos-superior', 'bottom', 1);
  await flush();
  assert.equal(app.writeCalls().length, 1);
});

// --------------------------------------------------------------------------- Failure / concurrency

test('non-2xx keeps the last confirmed order and never shows success', async () => {
  const app = boot({
    writeHandler: () => response(422, { detail: 'targets must be a nonempty ordered list' }),
  });
  await flush();
  const before = app.list.innerHTML;

  clickPoolAction(app, 'agentos-superior', 'remove', 1);
  await flush();

  assert.match(app.toast.innerText, /targets must be a nonempty ordered list/);
  assert.doesNotMatch(app.toast.innerText, /Candidate saved/);
  assert.equal(app.toast.classList.contains('error'), true);
  assert.equal(app.list.innerHTML, before);
});

test('409 reloads candidates and never applies a false success', async () => {
  const app = boot({
    writeHandler: () => response(409, { detail: 'Candidate revision conflict: another writer changed the candidate; refresh and retry' }),
  });
  await flush();
  const getsBefore = app.modelGets().length;

  clickPoolAction(app, 'agentos-superior', 'up', 1);
  await flush();

  assert.match(app.toast.innerText, /revision conflict/);
  assert.doesNotMatch(app.toast.innerText, /Candidate saved/);
  assert.ok(app.modelGets().length > getsBefore, 'Reload the candidate after HTTP 409');
});

test('pending write disables controls and blocks duplicate writes', async () => {
  let resolveWrite;
  const pending = new Promise(resolve => { resolveWrite = resolve; });
  const after = makeConfig({
    superior: [['alpha', 'a2'], ['alpha', 'a1']],
    revision: NEXT_REVISION,
  });
  const app = boot({ writeHandler: () => pending });
  await flush();

  clickPoolAction(app, 'agentos-superior', 'up', 1);
  await flush();
  assert.equal(app.writeCalls().length, 1);
  assert.match(app.status.innerText, /Saving candidate/);
  assert.match(buttonTag(app.list.innerHTML, 'agentos-superior', 'up', 1), /disabled/);

  clickPoolAction(app, 'agentos-superior', 'remove', 0);
  await flush();
  assert.equal(app.writeCalls().length, 1);
  assert.match(app.toast.innerText, /Saving/);

  resolveWrite(writeResponse(after));
  await flush();
  assert.doesNotMatch(app.status.innerText, /Saving candidate/);
  assert.match(app.list.innerHTML, /1\. alpha \/ a2/);
});

test('malformed 2xx response is treated as failure and keeps confirmed state', async () => {
  const app = boot({
    writeHandler: () => response(200, { saved: true, notice: 'Candidate saved, running config unchanged' }),
  });
  await flush();
  const before = app.list.innerHTML;

  clickPoolAction(app, 'agentos-superior', 'up', 1);
  await flush();

  assert.match(app.toast.innerText, /Malformed save response/);
  assert.doesNotMatch(app.toast.innerText, /Candidate saved/);
  assert.equal(app.list.innerHTML, before);
});

// --------------------------------------------------------------------------- Escaping

test('provider and model names are HTML-escaped in pool rows and options', async () => {
  const evilProvider = 'evil"<img src=x onerror=alert(1)>';
  const evilModel = 'm"<b>';
  const evilConfig = makeConfig({
    superior: [[evilProvider, evilModel]],
    subordinate: [['beta', 'b1']],
  });
  // Include a malicious name in the candidate provider list to exercise the add dropdown.
  evilConfig.candidate.providers = [
    { id: evilProvider, models: [evilModel] },
    { id: 'beta', models: ['b1'] },
  ];
  const app = boot({ modelConfig: evilConfig });
  await flush();

  const html = app.list.innerHTML;
  assert.ok(html.includes('&lt;img src=x'));
  assert.ok(html.includes('&quot;&lt;b&gt;'));
  assert.ok(!html.includes('<img src=x'));
  // JSON in option values is escaped too, so quotes cannot break out of attributes.
  assert.ok(html.includes('&quot;'));
  assert.equal(app.writeCalls().length, 0);
});
