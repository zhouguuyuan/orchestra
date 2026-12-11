// 浏览器回归使用合成 API；不启动原生登录，不访问真实账号或模型。
import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { createServer } from 'node:http';
import { readFile, mkdir } from 'node:fs/promises';
import { createRequire } from 'node:module';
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
  let loggedIn = false;
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/admin/**', async route => {
    const request = route.request(), path = new URL(request.url()).pathname, method = request.method();
    calls.push({ path, method, body: request.postDataJSON(), origin: request.headers().origin });
    let data, status = 200;
    if (path === '/admin/model-config' && method === 'GET') data = state;
    else if (path === '/admin/model-config/execution-targets') {
      const body = request.postDataJSON();
      assert.equal(body.revision, state.revision); assert.equal(body.target.provider, null);
      state.candidate.execution_targets.push({ id: body.id, ...body.target, channel: 'claude-official' });
      state.revision = 'b'.repeat(64); data = { ...state, saved: true };
    } else if (path === '/admin/model-config/pools') {
      const body = request.postDataJSON();
      assert.equal(body.revision, state.revision);
      state.candidate.model_pools[body.pool] = body.targets; data = { ...state, saved: true };
    } else if (path === '/admin/sub-dispatch') {
      assert.equal(new URL(request.url()).searchParams.get('harness'), 'claude-code');
      assert.equal(new URL(request.url()).searchParams.get('host_channel'), 'claude-official');
      data = { executed: false, order: ['claude-personal'], targets: [{ target_id: 'claude-personal', recommended: 'native_agent', methods: ['native_agent', 'native_teammate', 'headless_cli'] }] };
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
  await page.goto(base + '/channels');
  await page.getByText('已登记目标', { exact: true }).waitFor();
  return { page, state, calls, errors };
}

test('桌面页面可读且初次打开不启动认证', async () => {
  const { page, calls, errors } = await open();
  try {
    assert.equal(await page.getByRole('heading', { name: '渠道与认证', exact: true }).count(), 1);
    assert.equal(calls.some(call => call.path.includes('official-auth')), false);
    await mkdir('/tmp/praxismesh-super-official', { recursive: true });
    await page.screenshot({ path: '/tmp/praxismesh-super-official/channels-desktop.png', fullPage: true });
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

test('手机宽度无页面横向溢出，操作保持可达', async () => {
  const { page, errors } = await open({ width: 390, height: 844 });
  try {
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
    await page.getByRole('button', { name: '现有网关', exact: false }).click();
    assert.equal(await page.getByRole('heading', { name: '已有渠道，继续使用。' }).isVisible(), true);
    assert.equal(await page.locator('.directory').evaluate(el => el.scrollWidth <= el.clientWidth && el.scrollLeft === 0), true);
    assert.equal(await page.locator('.channel').evaluateAll(elements => elements.every(el => el.scrollWidth <= el.clientWidth)), true);
    await page.screenshot({ path: '/tmp/praxismesh-super-official/channels-mobile.png', fullPage: true });
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});
