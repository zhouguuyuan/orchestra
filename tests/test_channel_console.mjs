// 浏览器回归使用合成 API；不启动原生登录，不访问真实账号或模型。
import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { createServer } from 'node:http';
import { readFile, mkdir } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { execFileSync } from 'node:child_process';
import { homedir } from 'node:os';
import { join } from 'node:path';
const artifacts = process.env.ORCHESTRA_TEST_ARTIFACTS ?? join(homedir(), '.cache', 'orchestra', 'browser-tests');
const require = createRequire(new URL('../package.json', import.meta.url));
const { chromium } = require('@playwright/test');
let browser, server, base;
const official = { id: 'claude-personal', model: 'claude-opus-5-5', agent: 'claude_code', provider: null,
  gateway: 'claude-official', channel: 'claude-official', capabilities: ['native_session', 'native_task'] };
const cpa = { id: 'cpa-luna', model: 'gpt-test', agent: 'claude_code', provider: 'cpa', channel: 'gateway' };
const fixture = () => ({ revision: 'a'.repeat(64), published: false,
  running: { execution_targets: [cpa, official], model_pools: { 'agentos-superior': ['cpa-luna'], 'agentos-subordinate': ['cpa-luna'] } },
  candidate: { providers: [{ id: 'cpa', models: ['gpt-test'] }], execution_targets: [cpa, official],
    model_pools: { 'agentos-superior': ['cpa-luna'], 'agentos-subordinate': ['cpa-luna'] } } });
before(async () => {
  const html = await readFile(new URL('../orchestra/web/channels.html', import.meta.url));
  server = createServer((_, response) => { response.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' }); response.end(html); });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  base = `http://127.0.0.1:${server.address().port}`;
  browser = await chromium.launch({ headless: true });
});
after(async () => { await browser?.close(); await new Promise(resolve => server.close(resolve)); });
async function open(viewport = { width: 1440, height: 1100 }, options = {}) {
  const page = await browser.newPage({ viewport }); const state = fixture(), calls = [], errors = [];
  let loggedIn = false, quotaAttempts = 0;
  if (options.proFirst) state.running.model_pools = {
    'agentos-superior': ['claude-personal', 'cpa-luna'],
    'agentos-subordinate': ['claude-personal', 'cpa-luna'] };
  if (options.dark) await page.emulateMedia({ colorScheme: 'dark' });
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/admin/**', async route => {
    const request = route.request(), path = new URL(request.url()).pathname, method = request.method();
    calls.push({ path, method, body: request.postDataJSON(), origin: request.headers().origin });
    let data, status = 200;
    if (path === '/admin/model-config' && method === 'GET') data = state;
    else if (path === '/admin/quota') {
      quotaAttempts++;
      if (options.quotaErrorOnce && quotaAttempts === 1) { status = 503; data = { detail: '额度暂不可用，请重试' }; }
      else data = { providers: {
        cpa: { billing: 'plan', windows: [{ window: '5h', source: 'official_api', official_percent: 25, used: 25, remaining: 75, limit: 100, fetched_age_s: 10, stale: false, reset_in_s: 3600 }] },
        unavailable: { billing: 'plan', headroom: 1, windows: [{ window: 'week', source: 'official_unavailable', used: 0, remaining: 100, limit: 100, headroom: 1, fetched_at: null, stale: true, reset_in_s: null }] },
        estimate: { billing: 'plan', windows: [{ window: 'day', source: 'local_ledger', used: 3, remaining: 7, limit: 10, stale: true, fetched_age_s: 800, reset_in_s: null }] },
        payg: { billing: 'payg', metered: true, headroom: 1, windows: [] }
      }, official: { last_refresh_age_s: 10, refresh_s: 60, stale_after_s: 300 } };
    }
    else if (path === '/admin/model-config/execution-targets') {
      const body = request.postDataJSON();
      assert.equal(body.revision, state.revision);
      if (body.target.provider !== null) assert.equal(body.target.account.ref, body.target.provider);
      state.candidate.execution_targets.push({ id: body.id, ...body.target, channel: body.target.agent === 'codex' && body.target.provider ? 'codex-gateway' : body.target.gateway, capabilities: body.target.agent === 'codex' ? (body.target.provider ? ['responses', 'native_session'] : ['native_session']) : ['native_session', 'native_task'] });
      state.revision = 'b'.repeat(64); data = { ...state, saved: true };
    } else if (path === '/admin/model-config/pools') {
      const body = request.postDataJSON();
      assert.equal(body.revision, state.revision);
      state.candidate.model_pools[body.pool] = body.targets; data = { ...state, saved: true };
    } else if (path === '/admin/sub-dispatch') {
      assert.equal(new URL(request.url()).searchParams.get('harness'), 'claude-code');
      assert.equal(new URL(request.url()).searchParams.get('host_channel'), 'claude-official');
      data = { executed: false, order: ['claude-personal'], targets: [{ target_id: 'claude-personal', recommended: 'native_agent', methods: ['native_agent', 'native_teammate', 'headless_cli'] }] };
    } else if (path === '/admin/execution-policy') {
      data = { policy: { allowed_channels: ['claude-official', 'codex-official'], allowed_methods: ['headless_cli', 'interactive_cli'], max_task_seconds: 120, prefer_same_harness: true, resources: options.legacyPolicy ? undefined : { enabled: true, max_concurrent_tasks: 2, min_available_memory_mb: 2048, max_load_per_cpu: 1.5 } } };
    } else if (path === '/admin/backends') {
      data = { backends: [{ label: 'SeatMux', configured: true, enabled: true, discovered: true, note: '外部认证与账号仍由 SeatMux 管理。' }] };
    } else if (path === '/admin/model-config/backend-plugins') {
      const body = request.postDataJSON();
      assert.equal(body.revision, state.revision);
      state.candidate.backend_plugins = { seatmux: { enabled: body.enabled } }; data = { ...state, saved: true };
    } else if (path === '/admin/codex-auth/status') {
      data = { status: 'authenticated', generation_verified: false };
    } else if (path === '/admin/codex-auth/login') {
      const body = request.postDataJSON();
      data = { id: 'synthetic-codex', phase: 'waiting', authorization_url: 'https://auth.openai.com/codex/device', user_code: body.mode === 'device' ? 'TEST-1234' : null };
    } else if (path.startsWith('/admin/codex-auth/sessions/')) {
      data = { id: 'synthetic-codex', phase: method === 'DELETE' ? 'cancelled' : 'authenticated', generation_verified: false };
    } else if (path === '/admin/official-auth/status') {
      data = { status: 'authenticated', authentication_status: { logged_in: true, method: 'claude.ai' }, generation_verified: false };
    } else if (path === '/admin/official-auth/login') {
      if (options.loginDelay) await new Promise(resolve => setTimeout(resolve, options.loginDelay));
      if (options.loginError) { status = 409; data = { detail: '未安装官方客户端，请先安装 Claude Code。' }; }
      else data = { id: 'synthetic-login', phase: 'waiting', authorization_url: options.evilUrl ?? 'https://claude.ai/oauth/authorize?state=SYNTHETIC' };
    } else if (path.endsWith('/reply')) { loggedIn = true; data = { id: 'synthetic-login', phase: 'waiting' }; }
    else if (path.includes('/sessions/')) {
      data = { id: 'synthetic-login', phase: method === 'DELETE' ? 'cancelled' : loggedIn ? 'authenticated' : 'waiting',
        authorization_url: loggedIn ? null : 'https://claude.ai/oauth/authorize?state=SYNTHETIC' };
    } else { status = 404; data = { detail: 'Unknown test request' }; }
    await route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
  });
  await page.route('**/v1/execution-targets', async route => {
    calls.push({ path: '/v1/execution-targets', method: route.request().method() });
    const codex = { id: 'codex-super', model: 'test-codex', channel: 'codex-official', task_supported: false, super_supported: true, available: false, reason: 'Codex Sub 结果解析仍阻塞' };
    const disabled = { id: 'seatmux-paused', model: 'test-agy', channel: 'seatmux', task_supported: true, super_supported: false, available: false, reason: 'SeatMux 后端已停用' };
    const targets = options.emptyCatalog ? [] : [...state.running.execution_targets.map(target => ({ ...target, task_supported: true, available: true, super_supported: true })), codex, disabled];
    const channels = ['claude-native', 'codex-native', 'gemini-native', 'claude-official', 'codex-official', 'gateway', 'codex-gateway'].map(id => ({ id, cli_available: !(id === 'gemini-native' && options.geminiMissing), native_task_supported: !options.legacyTaskCatalog && ['claude-native', 'claude-official', 'gemini-native'].includes(id) }));
    await route.fulfill({ status: options.catalogError ? 404 : 200, contentType: 'application/json', body: JSON.stringify(options.catalogError ? { detail: '请升级 Orchestra 服务' } : { schema: 'orchestra.execution-targets.v1', source: 'running', targets, channels, default_pool: options.emptyCatalog ? null : { id: 'agentos-subordinate', selection: null, targets: ['cpa-luna'], available: true } }) });
  });
  await page.goto(base + '/channels');
  await page.getByText('已登记目标', { exact: true }).waitFor();
  return { page, state, calls, errors };
}

test('桌面页面可读且初次打开不启动认证', async () => {
  const { page, calls, errors } = await open();
  try {
    assert.equal(await page.getByRole('heading', { name: '连接与执行', exact: true }).count(), 1);
    assert.equal(calls.some(call => call.path.includes('official-auth')), false);
    await mkdir(artifacts, { recursive: true });
    await page.screenshot({ path: join(artifacts, 'channels-desktop.png'), fullPage: true });
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('登记目标和排序成员只保存候选，不发布或认证', async () => {
  const { page, calls, state, errors } = await open();
  try {
    await page.getByLabel('目标 ID', { exact: true }).fill('claude-second');
    await page.getByRole('button', { name: '保存为候选目标' }).click();
    await page.getByRole('status').filter({ hasText: '官方目标已登记为候选' }).waitFor();
    const pool = page.getByRole('region', { name: 'Super 候选池' });
    await pool.getByLabel('添加到 Super').selectOption('claude-second');
    await pool.getByRole('button', { name: '添加', exact: true }).click();
    await pool.getByRole('button', { name: '上移 claude-second', exact: true }).click();
    await pool.getByRole('button', { name: '保存 Super 候选' }).click();
    await page.getByRole('status').filter({ hasText: '候选已保存，运行中配置未改变' }).waitFor();
    assert.deepEqual(state.candidate.model_pools['agentos-superior'], ['claude-second', 'cpa-luna']);
    assert.deepEqual(state.running.model_pools['agentos-superior'], ['cpa-luna']);
    assert.equal(calls.some(call => call.path.includes('official-auth')), false);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('浏览器官方登录可发送单次回调码并确认成功', async () => {
  const { page, calls, errors } = await open();
  try {
    await page.getByRole('button', { name: '检查状态', exact: true }).click();
    await page.getByText('官方原生认证已确认', { exact: true }).waitFor();
    await page.getByRole('button', { name: '打开官方登录', exact: true }).click();
    const dialog = page.getByRole('dialog');
    await dialog.getByRole('link', { name: '打开官方授权页' }).waitFor();
    assert.match(await dialog.getByRole('link').getAttribute('href'), /^https:\/\/claude\.ai\//);
    await dialog.getByLabel('官方页面给出的回调码').fill('SYNTHETIC_CALLBACK');
    await dialog.getByRole('button', { name: '发送到官方客户端' }).click();
    assert.equal(await dialog.getByLabel('官方页面给出的回调码').inputValue(), '');
    await dialog.getByText('官方原生认证已确认。未提交任何模型任务。').waitFor();
    await dialog.getByRole('button', { name: '关闭', exact: true }).click();
    assert.equal(await dialog.isVisible(), false);
    assert.equal(calls.filter(call => call.path.endsWith('/reply')).length, 1);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('取消登录发送清理请求，不在后台重试', async () => {
  const { page, calls } = await open();
  try {
    await page.getByRole('button', { name: '打开官方登录', exact: true }).click();
    await page.getByRole('dialog').getByRole('link').waitFor();
    await page.getByRole('button', { name: '取消登录', exact: true }).click();
    await page.getByRole('dialog').waitFor({ state: 'hidden' });
    assert.equal(await page.getByRole('dialog').isVisible(), false);
    assert.equal(calls.filter(call => call.method === 'DELETE').length, 1);
    assert.equal(calls.filter(call => call.path === '/admin/official-auth/login').length, 1);
  } finally { await page.close(); }
});

test('认证失败可操作且不显示非官方链接', async () => {
  let view = await open(undefined, { loginError: true });
  try {
    await view.page.getByRole('button', { name: '打开官方登录', exact: true }).click();
    await view.page.getByRole('alert').getByText('未安装官方客户端，请先安装 Claude Code。').waitFor();
    assert.equal(await view.page.getByRole('dialog').getByRole('link').isVisible(), false);
  } finally { await view.page.close(); }
  view = await open(undefined, { evilUrl: 'https://claude.ai.evil.invalid/oauth/authorize' });
  try {
    await view.page.getByRole('button', { name: '打开官方登录', exact: true }).click();
    await view.page.getByRole('dialog').getByText('官方客户端已启动，等待你完成授权。').waitFor();
    assert.equal(await view.page.getByRole('dialog').getByRole('link').isVisible(), false);
  } finally { await view.page.close(); }
});

test('派工声明消费运行中目标，展示原生方式而不执行', async () => {
  const { page, calls, errors } = await open();
  try {
    await page.getByLabel('当前宿主', { exact: true }).selectOption('claude-code');
    await page.getByLabel('宿主当前连接', { exact: true }).selectOption('claude-official');
    await page.getByRole('button', { name: '查看派工声明' }).click();
    await page.getByText('claude-personal：宿主原生 Agent；可用方式：宿主原生 Agent、宿主 teammate、独立无头 CLI', { exact: true }).waitFor();
    assert.equal(calls.filter(call => call.path === '/admin/sub-dispatch').length, 1);
    assert.equal(calls.some(call => call.path.includes('official-auth')), false);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('登录启动中关闭弹窗，收到会话后立即取消而不遗留登录', async () => {
  const { page, calls, errors } = await open(undefined, { loginDelay: 250 });
  try {
    await page.getByRole('button', { name: '打开官方登录', exact: true }).click();
    await page.getByRole('button', { name: '取消登录', exact: true }).click();
    await page.getByRole('dialog').waitFor({ state: 'hidden' });
    assert.equal(await page.getByRole('dialog').isVisible(), false);
    await page.waitForResponse(response => response.request().method() === 'DELETE');
    assert.equal(calls.filter(call => call.method === 'DELETE').length, 1);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('Codex 设备码登录使用独立官方协议且不要求回调码', async () => {
  const { page, calls, errors } = await open();
  try {
    await page.getByRole('button', { name: /^Codex 官方/ }).click();
    await page.getByRole('button', { name: '设备码登录', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: '登录官方 Codex', exact: true });
    await dialog.getByText('TEST-1234', { exact: true }).waitFor();
    assert.match(await dialog.getByRole('link').getAttribute('href'), /^https:\/\/auth\.openai\.com\//);
    assert.equal(await dialog.locator('input').count(), 0);
    await dialog.getByText('Codex 原生认证已确认。未提交模型任务。', { exact: true }).waitFor();
    assert.equal(await dialog.locator('#codex-user-code').textContent(), '');
    await dialog.getByRole('button', { name: '关闭 Codex 登录' }).click();
    await dialog.waitFor({ state: 'hidden' });
    assert.deepEqual(calls.find(call => call.path === '/admin/codex-auth/login').body, { mode: 'device' });
    assert.equal(calls.some(call => call.path.startsWith('/admin/official-auth/')), false);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('Codex 登记仅开放 Super，原生直连文案不要求网关', async () => {
  const { page, state, calls, errors } = await open();
  try {
    await page.getByRole('button', { name: /^Codex 官方/ }).click();
    await page.getByLabel('Codex 请求模型', { exact: true }).fill('gpt-synthetic');
    await page.getByRole('button', { name: '保存 Codex 候选' }).click();
    await page.getByRole('status').filter({ hasText: 'Codex Super 目标已保存为候选' }).waitFor();
    assert.equal(state.candidate.execution_targets.find(target => target.id === 'codex-personal').agent, 'codex');
    assert.equal(await page.getByLabel('添加到 Sub').locator('option[value="codex-personal"]').count(), 0);
    await page.getByRole('button', { name: /^沿用原生配置/ }).click();
    await page.getByRole('heading', { name: '不改变连接，也能协作。' }).waitFor();
    assert.equal(calls.some(call => call.path.includes('-auth')), false);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('执行策略和 SeatMux 启停消费后端 producer，不修改运行配置', async () => {
  const { page, state, errors } = await open();
  try {
    await page.getByRole('button', { name: '查看服务计划策略' }).click();
    await page.getByText('Sub 任务时限：120 秒；同连接优先：是', { exact: true }).waitFor();
    await page.getByRole('button', { name: '发现后端状态' }).click();
    await page.getByText('SeatMux：已登记 / 适配已启用 / 检测到独立安装', { exact: true }).waitFor();
    await page.getByRole('button', { name: '登记停用 SeatMux 候选' }).click();
    await page.getByRole('status').filter({ hasText: 'SeatMux 停用候选已登记' }).waitFor();
    assert.equal(state.candidate.backend_plugins.seatmux.enabled, false);
    assert.equal(state.running.backend_plugins, undefined);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('Codex 网关候选复用上游模型和账号引用，不触发官方登录', async () => {
  const { page, state, calls, errors } = await open();
  try {
    await page.getByRole('button', { name: /^现有网关/ }).click();
    await page.getByLabel('已配置的 API 模型', { exact: true }).selectOption(JSON.stringify(['cpa', 'gpt-test']));
    await page.getByRole('button', { name: '保存 Codex 网关候选' }).click();
    await page.getByRole('status').filter({ hasText: 'Codex 网关 Super 候选已保存' }).waitFor();
    const saved = calls.find(call => call.path === '/admin/model-config/execution-targets').body;
    assert.deepEqual(saved.target, { agent: 'codex', gateway: 'cpa', model: 'gpt-test', account: { mode: 'configured', ref: 'cpa' }, provider: 'cpa' });
    assert.equal(state.candidate.execution_targets.find(target => target.id === 'codex-api').channel, 'codex-gateway');
    assert.equal(await page.getByLabel('添加到 Sub').locator('option[value="codex-api"]').count(), 0);
    assert.equal(calls.some(call => call.path.includes('-auth')), false);
    assert.deepEqual(state.running.model_pools['agentos-superior'], ['cpa-luna']);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('Gemini 原生登记复用候选，Super与task命令不代理认证', async () => {
  const { page, state, calls, errors } = await open({ width: 390, height: 844 });
  try {
    await page.getByRole('button', { name: /^沿用原生配置/ }).click();
    await page.getByLabel('原生客户端', { exact: true }).selectOption('gemini-native');
    await page.getByLabel('原生目标 ID', { exact: true }).fill('gemini-personal');
    await page.getByLabel('原生目标请求模型', { exact: true }).fill('native-gemini-model');
    await page.getByRole('button', { name: '保存原生目标候选' }).click();
    await page.locator('#feedback').getByText(/原生目标候选已保存/).waitFor();
    assert.deepEqual(state.candidate.execution_targets.find(target => target.id === 'gemini-personal').account, { mode: 'configured', ref: 'gemini-cli' });
    assert.equal(state.candidate.execution_targets.find(target => target.id === 'gemini-personal').agent, 'gemini_cli');
    assert.equal(await page.getByLabel('添加到 Sub').locator('option[value="gemini-personal"]').count(), 1);
    assert.equal(state.running.execution_targets.some(target => target.id === 'gemini-personal'), false);
    await page.getByLabel('启动目标', { exact: true }).selectOption('channel:gemini-native');
    await page.getByLabel('项目目录', { exact: true }).fill('/workspace/gemini project');
    assert.deepEqual(parseCommand(await page.locator('#launch-command').inputValue()), ['orchestra', 'super', '--cwd=/workspace/gemini project', '--channel=gemini-native']);
    await page.getByLabel('会话用途', { exact: true }).selectOption('sub');
    assert.deepEqual(parseCommand(await page.locator('#launch-command').inputValue()), ['orchestra', 'task', '--cwd=/workspace/gemini project', '--channel=gemini-native']);
    assert.equal(calls.some(call => call.path.includes('-auth')), false);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
    await mkdir(artifacts, { recursive: true });
    await page.locator('#native-detail').screenshot({ path: join(artifacts, 'gemini-native-mobile.png') });
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
  const missing = await open(undefined, { geminiMissing: true });
  try {
    assert.equal(await missing.page.locator('#launch-target option[value="channel:gemini-native"]').isDisabled(), true);
    await missing.page.getByRole('button', { name: /^沿用原生配置/ }).click();
    await missing.page.locator('#native-client-status').getByText(/Gemini CLI.*未发现本地客户端/).waitFor();
  } finally { await missing.page.close(); }
});

function parseCommand(command) {
  return JSON.parse(execFileSync('python3', ['-I', '-c', 'import json,shlex,sys; print(json.dumps(shlex.split(sys.argv[1])))', command], { encoding: 'utf8' }));
}

test('可选资源策略透传精确路径，计划展示不冒充执行限制已生效', async () => {
  const { page, calls, errors } = await open({ width: 390, height: 844 });
  try {
    await page.getByRole('button', { name: '查看服务计划策略' }).click();
    await page.locator('#policy-result').getByText(/并发上限 2；最少可用内存 2048 MiB；每 CPU 负载上限 1.5/).waitFor();
    await page.getByLabel('会话用途', { exact: true }).selectOption('sub');
    await page.getByLabel('启动目标', { exact: true }).selectOption('channel:claude-native');
    await page.getByLabel('项目目录', { exact: true }).fill('/workspace/project');
    const policy = "/private/team's policy; $(touch NEVER).yaml";
    await page.getByLabel('执行策略文件（可选）', { exact: true }).fill(policy);
    let args = parseCommand(await page.locator('#launch-command').inputValue());
    assert.deepEqual(args, ['orchestra', 'task', '--cwd=/workspace/project', '--policy=' + policy, '--channel=claude-native']);
    await page.getByLabel('会话用途', { exact: true }).selectOption('super');
    args = parseCommand(await page.locator('#launch-command').inputValue());
    assert.equal(args[1], 'super'); assert.equal(args.includes('--policy=' + policy), true);
    await page.getByLabel('执行策略文件（可选）', { exact: true }).fill('');
    assert.equal(parseCommand(await page.locator('#launch-command').inputValue()).some(x => x.startsWith('--policy=')), false);
    assert.equal(calls.some(call => call.method !== 'GET'), false);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
    await mkdir(artifacts, { recursive: true });
    await page.locator('#launcher').screenshot({ path: join(artifacts, 'resource-policy-mobile.png') });
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
  const old = await open(undefined, { legacyPolicy: true });
  try {
    await old.page.getByRole('button', { name: '查看服务计划策略' }).click();
    await old.page.locator('#policy-result').getByText(/此服务未声明资源准入能力/).waitFor();
    assert.deepEqual(old.errors, []);
  } finally { await old.page.close(); }
});

test('启动入口使用运行目录，精确目标与含引号路径安全透传', async () => {
  const { page, state, calls, errors } = await open();
  try {
    await page.getByLabel('启动目标', { exact: true }).selectOption('channel:codex-native');
    const cwd = "/workspace/team's project; $(touch NEVER)";
    await page.getByLabel('项目目录', { exact: true }).fill(cwd);
    assert.deepEqual(parseCommand(await page.locator('#launch-command').inputValue()), ['orchestra', 'super', '--cwd=' + cwd, '--channel=codex-native']);
    await page.getByLabel('会话用途', { exact: true }).selectOption('sub');
    await page.getByLabel('启动目标', { exact: true }).selectOption('target:cpa-luna');
    await page.getByLabel('同一实例的配置文件', { exact: true }).fill('/config/private project.yaml');
    assert.deepEqual(parseCommand(await page.locator('#launch-command').inputValue()), ['orchestra', 'sub', '--config=/config/private project.yaml', '--cwd=' + cwd, '--model=cpa-luna', '--gateway-url=' + base]);
    const select = page.getByLabel('启动目标', { exact: true });
    assert.equal(await select.locator('option[value="target:codex-super"]').isDisabled(), true);
    assert.equal(await select.locator('option[value="target:seatmux-paused"]').isDisabled(), true);
    await page.locator('#launch-status').getByText(/Codex Sub 结果解析仍阻塞/).waitFor();
    await select.selectOption('pool');
    assert.equal(parseCommand(await page.locator('#launch-command').inputValue()).some(arg => arg.startsWith('--model')), false);
    // 候选更新不能提前成为运行中可执行目标。
    state.candidate.execution_targets.push({ id: 'candidate-only', model: 'not-running' });
    await page.getByRole('button', { name: '刷新目录' }).click();
    assert.equal(await select.locator('option[value="target:candidate-only"]').count(), 0);
    assert.equal(calls.some(call => call.path.includes('-auth')), false);
    assert.equal(calls.some(call => call.method !== 'GET'), false);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('无配置仍能生成原生会话入口，旧服务目录失败不伪造目标', async () => {
  let view = await open(undefined, { emptyCatalog: true });
  try {
    await view.page.getByLabel('启动目标', { exact: true }).selectOption('channel:claude-native');
    await view.page.getByLabel('项目目录', { exact: true }).fill('/workspace/project');
    assert.deepEqual(parseCommand(await view.page.locator('#launch-command').inputValue()), ['orchestra', 'super', '--cwd=/workspace/project', '--channel=claude-native']);
    await view.page.getByLabel('会话用途', { exact: true }).selectOption('sub');
    assert.deepEqual(parseCommand(await view.page.locator('#launch-command').inputValue()), ['orchestra', 'task', '--cwd=/workspace/project', '--channel=claude-native']);
    await view.page.getByLabel('本次请求模型（可选）', { exact: true }).fill('native-test');
    assert.deepEqual(parseCommand(await view.page.locator('#launch-command').inputValue()), ['orchestra', 'task', '--cwd=/workspace/project', '--channel=claude-native', '--model=native-test']);
    assert.equal(await view.page.locator('#launch-config').isVisible(), false);
    await view.page.setViewportSize({ width: 390, height: 844 });
    assert.equal(await view.page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
    await mkdir(artifacts, { recursive: true });
    await view.page.locator('#launcher').screenshot({ path: join(artifacts, 'native-task-mobile.png') });
    assert.equal(await view.page.locator('#launch-target option[value="channel:codex-native"]').count(), 0);
    await view.page.getByLabel('本次请求模型（可选）', { exact: true }).fill('');
    await view.page.getByLabel('启动目标', { exact: true }).selectOption('channel:claude-official');
    await view.page.locator('#launch-status').getByText(/官方入口默认请求 claude-opus-5-5/).waitFor();
    assert.deepEqual(view.errors, []);
  } finally { await view.page.close(); }
  view = await open(undefined, { emptyCatalog: true, legacyTaskCatalog: true });
  try {
    await view.page.getByLabel('会话用途', { exact: true }).selectOption('sub');
    assert.equal(await view.page.locator('#copy-launch').isDisabled(), true);
    await view.page.locator('#launch-status').getByText(/当前没有可选入口/).waitFor();
  } finally { await view.page.close(); }
  view = await open(undefined, { catalogError: true });
  try {
    await view.page.locator('#launch-status').getByText(/不使用候选配置或旧缓存替代/).waitFor();
    assert.equal(await view.page.locator('#launch-command').inputValue(), '');
    assert.equal(await view.page.getByLabel('启动目标', { exact: true }).isDisabled(), true);
    assert.deepEqual(view.errors, []);
  } finally { await view.page.close(); }
});

test('额度区显示运行中 Pro 优先，未知与过期读数不冒充满额', async () => {
  const { page, calls, errors } = await open({ width: 390, height: 844 }, { proFirst: true, dark: true });
  try {
    await page.locator('#quota-tbody').getByText('暂无官方读数', { exact: true }).first().waitFor();
    assert.match(await page.locator('#running-preferred').textContent(), /^Super：claude-personal \/ claude-opus-5-5/);
    const rows = page.locator('#quota-tbody tr');
    assert.match(await rows.first().textContent(), /claude-personal.*剩余额度暂不可读/);
    const missing = rows.filter({ hasText: 'unavailable' });
    assert.match(await missing.textContent(), /暂无官方读数.*已过期.*未知/);
    assert.doesNotMatch(await missing.textContent(), /100|余量 100%|已用 0/);
    assert.match(await rows.filter({ hasText: 'cpa' }).textContent(), /已用 25%.*余 75 \/ 100.*官方读数.*1小时后/);
    assert.match(await rows.filter({ hasText: 'estimate' }).textContent(), /本地估算.*已过期/);
    assert.doesNotMatch(await rows.filter({ hasText: 'payg' }).textContent(), /100%/);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await mkdir(artifacts, { recursive: true });
    await page.locator('#quota').screenshot({ path: join(artifacts, 'quota-dark-mobile.png') });
    assert.equal(calls.some(call => call.method !== 'GET' || call.path.includes('-auth')), false);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('额度失败可独立重试，仅 GET 读取，不影响目录或触发上游刷新', async () => {
  const { page, calls, errors } = await open(undefined, { quotaErrorOnce: true });
  try {
    await page.locator('#quota-error').waitFor({ state: 'visible' });
    assert.equal(await page.getByText('已登记目标', { exact: true }).isVisible(), true);
    await page.getByRole('button', { name: '重试', exact: true }).click();
    await page.locator('#quota-tbody').getByText('官方读数', { exact: true }).waitFor();
    assert.equal(await page.locator('#quota-error').isVisible(), false);
    assert.equal(calls.filter(call => call.path === '/admin/quota').length, 2);
    assert.equal(calls.some(call => call.method !== 'GET'), false);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('手机宽度无页面横向溢出，操作保持可达', async () => {
  const { page, errors } = await open({ width: 390, height: 844 });
  try {
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
    await page.getByRole('button', { name: '现有网关', exact: false }).click();
    assert.equal(await page.getByRole('heading', { name: '已有渠道，继续使用。' }).isVisible(), true);
    assert.equal(await page.locator('.directory').evaluate(el => el.scrollWidth <= el.clientWidth && el.scrollLeft === 0), true);
    assert.equal(await page.locator('.channel').evaluateAll(elements => elements.every(el => el.scrollWidth <= el.clientWidth)), true);
    await page.screenshot({ path: join(artifacts, 'channels-mobile.png'), fullPage: true });
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});
