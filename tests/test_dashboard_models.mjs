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

function makeSide(models, aliasTargets) {
  const targets = aliasTargets || models.map(model => ({ provider: 'alpha', model }));
  return {
    providers: [{ id: 'alpha', models }],
    aliases: { smart: targets },
  };
}

const BASE_CONFIG = {
  revision: REVISION,
  running: makeSide(['m1']),
  candidate: makeSide(['m1']),
  diff: { providers: [], aliases: [], changed: false },
  candidate_error: null,
  candidate_initialized_from_live: false,
};

const AFTER_ADD = {
  revision: NEXT_REVISION,
  running: makeSide(['m1']),
  candidate: makeSide(['m1', 'm2']),
  diff: {
    providers: [{ id: 'alpha', added: ['m2'], removed: [] }],
    aliases: [{ name: 'smart', added: [{ provider: 'alpha', model: 'm2' }], removed: [] }],
    changed: true,
  },
  candidate_error: null,
  candidate_initialized_from_live: false,
  saved: true,
  published: false,
  notice: '候选已保存，运行中未变',
};

const AFTER_DELETE = {
  revision: 'c'.repeat(64),
  running: makeSide(['m1']),
  candidate: makeSide([]),
  diff: {
    providers: [{ id: 'alpha', added: [], removed: ['m1'] }],
    aliases: [{ name: 'smart', added: [], removed: [{ provider: 'alpha', model: 'm1' }] }],
    changed: true,
  },
  candidate_error: null,
  candidate_initialized_from_live: false,
  saved: true,
  published: false,
  notice: '候选已保存，运行中未变',
};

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

function boot({
  providers = [],
  modelConfig = BASE_CONFIG,
  modelConfigHandler,
  writeHandler,
} = {}) {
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
    fetchCalls,
    list: elements.get('model-candidate-list'),
    status: elements.get('model-config-status'),
    form: elements.get('model-add-form'),
    select: elements.get('model-provider'),
    modelInput: elements.get('model-name'),
    aliasInput: elements.get('model-alias'),
    addButton: elements.get('model-add-btn'),
    toast: elements.get('toast'),
    modelGets: () => fetchCalls.filter(call => call.url === '/admin/model-config' && !call.options.method),
    writeCalls: () => fetchCalls.filter(call => call.options && call.options.method && call.options.method !== 'GET'),
  };
}

async function flush() {
  for (let i = 0; i < 6; i += 1) {
    await new Promise(resolve => setImmediate(resolve));
  }
}

function submitAdd(app, { provider = 'alpha', model = 'm2', alias = 'smart' } = {}) {
  app.select.value = provider;
  app.modelInput.value = model;
  app.aliasInput.value = alias;
  app.form.dispatch('submit', { preventDefault() {} });
}

function deleteButton(provider, model) {
  return {
    getAttribute(name) {
      if (name === 'data-model-provider') return provider;
      if (name === 'data-model-name') return model;
      return null;
    },
    closest(selector) {
      return selector === 'button[data-model-delete]' ? this : null;
    },
  };
}

// --------------------------------------------------------------------------- 结构

test('dashboard script is extracted from the real get_dashboard_html()', () => {
  assert.ok(dashboardHtml.includes('id="model-add-form"'));
  assert.ok(dashboardHtml.includes('id="model-candidate-list"'));
  assert.ok(dashboardScript.includes("fetch('/admin/model-config')"));
  assert.ok(dashboardScript.includes("'Content-Type': 'application/json'"));
});

// --------------------------------------------------------------------------- 只读加载

test('initial load renders candidate providers, aliases and models without writing', async () => {
  const app = boot();
  await flush();

  assert.match(app.status.innerText, /候选与运行中一致/);
  assert.match(app.select.innerHTML, /<option value="alpha">alpha<\/option>/);
  assert.match(app.list.innerHTML, /候选模型：m1/);
  assert.match(app.list.innerHTML, /alias 引用：smart → m1/);
  assert.match(app.list.innerHTML, /data-model-provider="alpha"/);
  assert.match(app.list.innerHTML, /data-model-name="m1"/);
  assert.equal(app.addButton.disabled, false);
  assert.equal(app.writeCalls().length, 0);
});

test('polling/loading never writes the candidate', async () => {
  const app = boot();
  await flush();
  const getsAfterBoot = app.modelGets().length;

  await vm.runInContext('loadModelConfig()', app.context);
  await flush();
  await vm.runInContext('loadAllData()', app.context);
  await flush();

  assert.ok(app.modelGets().length > getsAfterBoot);
  assert.equal(app.writeCalls().length, 0);
});

test('candidate_error disables add/delete and shows a readable message', async () => {
  const broken = {
    revision: REVISION,
    running: makeSide(['m1']),
    candidate: null,
    diff: null,
    candidate_error: '候选配置 YAML 无法解析：expected <block end>',
    candidate_initialized_from_live: false,
  };
  const app = boot({ modelConfig: broken });
  await flush();

  assert.match(app.status.innerText, /YAML 无法解析/);
  assert.equal(app.addButton.disabled, true);
  assert.equal(app.modelInput.disabled, true);
  assert.equal(app.select.disabled, true);
  assert.equal(app.list.innerHTML, '');

  submitAdd(app);
  await flush();
  assert.equal(app.writeCalls().length, 0);
});

// --------------------------------------------------------------------------- 添加

test('adding a model POSTs strict JSON with revision and shows candidate-only success', async () => {
  let writeCall;
  const app = boot({
    writeHandler(call) {
      writeCall = call;
      return response(200, AFTER_ADD);
    },
  });
  await flush();

  submitAdd(app);
  await flush();

  assert.equal(app.writeCalls().length, 1);
  assert.equal(writeCall.url, '/admin/model-config');
  assert.equal(writeCall.options.method, 'POST');
  assert.equal(writeCall.options.headers['Content-Type'], 'application/json');
  assert.deepEqual(JSON.parse(writeCall.options.body), {
    provider: 'alpha',
    model: 'm2',
    alias: 'smart',
    revision: REVISION,
  });

  assert.match(app.list.innerHTML, /data-model-name="m2"/);
  assert.match(app.status.innerText, /候选与运行中不同/);
  assert.match(app.status.innerText, /不会热生效/);
  assert.match(app.toast.innerText, /候选已保存，运行中未变/);
  assert.equal(app.toast.classList.contains('error'), false);
  assert.equal(app.modelInput.value, '');
});

test('additional models can be added with the same alias', async () => {
  let body;
  const app = boot({
    writeHandler(call) {
      body = JSON.parse(call.options.body);
      return response(200, AFTER_ADD);
    },
  });
  await flush();

  submitAdd(app);
  await flush();
  assert.equal(body.alias, 'smart');
});

// --------------------------------------------------------------------------- 失败路径

test('409 reports a revision conflict, refreshes and never shows success', async () => {
  const app = boot({
    writeHandler: () => response(409, { detail: '候选 revision 冲突：候选已被其他修改，请刷新后重试' }),
  });
  await flush();
  const getsBefore = app.modelGets().length;

  submitAdd(app);
  await flush();

  assert.match(app.toast.innerText, /revision 冲突/);
  assert.match(app.toast.innerText, /刷新/);
  assert.doesNotMatch(app.toast.innerText, /候选已保存/);
  assert.equal(app.toast.classList.contains('error'), true);
  assert.ok(app.modelGets().length > getsBefore, '409 后应重新加载候选');
});

test('non-2xx shows the server detail and does not update the list', async () => {
  const app = boot({
    writeHandler: () => response(422, { detail: '模型已存在：alpha/m1' }),
  });
  await flush();

  submitAdd(app, { model: 'm1' });
  await flush();

  assert.match(app.toast.innerText, /模型已存在：alpha\/m1/);
  assert.equal(app.toast.classList.contains('error'), true);
  assert.equal((app.list.innerHTML.match(/data-model-name="m1"/g) || []).length, 1);
  assert.equal(app.modelInput.value, 'm1'); // 失败不清空输入，便于修正
});

test('network failure does not show a false success', async () => {
  const app = boot({
    writeHandler: () => { throw new Error('network down'); },
  });
  await flush();

  submitAdd(app);
  await flush();

  assert.match(app.toast.innerText, /network down/);
  assert.doesNotMatch(app.toast.innerText, /候选已保存/);
  assert.equal(app.toast.classList.contains('error'), true);
});

test('malformed 2xx response is treated as failure and keeps last confirmed state', async () => {
  const app = boot({
    writeHandler: () => response(200, { saved: true, notice: '候选已保存，运行中未变' }),
  });
  await flush();

  submitAdd(app);
  await flush();

  assert.match(app.toast.innerText, /响应格式错误/);
  assert.doesNotMatch(app.toast.innerText, /^候选已保存/);
  assert.equal(app.toast.classList.contains('error'), true);
  assert.doesNotMatch(app.list.innerHTML, /data-model-name="m2"/);
});

test('pending write disables duplicate submits', async () => {
  let resolveWrite;
  const pending = new Promise(resolve => { resolveWrite = resolve; });
  const app = boot({ writeHandler: () => pending });
  await flush();

  submitAdd(app);
  await flush();

  assert.equal(app.writeCalls().length, 1);
  assert.equal(app.addButton.disabled, true);
  assert.equal(app.modelInput.disabled, true);
  assert.equal(app.select.disabled, true);

  submitAdd(app);
  await flush();
  assert.equal(app.writeCalls().length, 1);
  assert.match(app.toast.innerText, /保存中/);

  resolveWrite(response(200, AFTER_ADD));
  await flush();
  assert.equal(app.addButton.disabled, false);
  assert.equal(app.modelInput.disabled, false);
});

// --------------------------------------------------------------------------- 删除

test('delete button sends DELETE with provider/model/revision and updates the list', async () => {
  let writeCall;
  const app = boot({
    writeHandler(call) {
      writeCall = call;
      return response(200, AFTER_DELETE);
    },
  });
  await flush();

  app.list.dispatch('click', { target: deleteButton('alpha', 'm1') });
  await flush();

  assert.equal(app.writeCalls().length, 1);
  assert.equal(writeCall.url, '/admin/model-config');
  assert.equal(writeCall.options.method, 'DELETE');
  assert.deepEqual(JSON.parse(writeCall.options.body), {
    provider: 'alpha',
    model: 'm1',
    revision: REVISION,
  });
  assert.doesNotMatch(app.list.innerHTML, /data-model-name="m1"/);
  assert.match(app.toast.innerText, /已从候选删除 alpha\/m1，运行中未变/);
  assert.equal(app.toast.classList.contains('error'), false);
});

test('delete is ignored while another write is pending', async () => {
  const app = boot({
    writeHandler: () => new Promise(() => {}),
  });
  await flush();

  submitAdd(app);
  await flush();
  app.list.dispatch('click', { target: deleteButton('alpha', 'm1') });
  await flush();

  assert.equal(app.writeCalls().length, 1);
  assert.match(app.toast.innerText, /保存中/);
});

// --------------------------------------------------------------------------- 转义 / 安全

test('provider and model names are HTML-escaped in the list and select', async () => {
  const evilProvider = 'evil"<img src=x onerror=alert(1)>';
  const evilModel = 'm"<b>';
  const app = boot({
    modelConfig: {
      revision: REVISION,
      running: {
        providers: [{ id: evilProvider, models: [evilModel] }],
        aliases: { smart: [{ provider: evilProvider, model: evilModel }] },
      },
      candidate: {
        providers: [{ id: evilProvider, models: [evilModel] }],
        aliases: { smart: [{ provider: evilProvider, model: evilModel }] },
      },
      diff: { providers: [], aliases: [], changed: false },
      candidate_error: null,
      candidate_initialized_from_live: false,
    },
  });
  await flush();

  const html = app.list.innerHTML;
  assert.ok(html.includes('&lt;img src=x'));
  assert.ok(html.includes('&quot;&lt;b&gt;'));
  assert.ok(!html.includes('<img src=x'));
  assert.match(app.select.innerHTML, /&lt;img src=x/);
  // 写请求固定打同一路径，provider/model 只进 JSON body。
  assert.equal(app.modelGets()[0].url, '/admin/model-config');
});
