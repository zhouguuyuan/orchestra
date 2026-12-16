// Browser regression uses synthetic APIs; no native sign-in, real accounts or models.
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
      if (options.quotaErrorOnce && quotaAttempts === 1) { status = 503; data = { detail: 'Quota temporarily unavailable; retry' }; }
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
      data = { backends: [{ label: 'SeatMux', configured: true, enabled: true, discovered: true, note: 'SeatMux still manages external authentication and accounts.' }] };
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
      if (options.loginError) { status = 409; data = { detail: 'Official client missing; install Claude Code first.' }; }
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
    const codex = { id: 'codex-super', model: 'test-codex', channel: 'codex-official', task_supported: false, super_supported: true, available: false, reason: 'Codex Sub result parsing remains blocked' };
    const disabled = { id: 'seatmux-paused', model: 'test-agy', channel: 'seatmux', task_supported: true, super_supported: false, available: false, reason: 'SeatMux backend disabled' };
    const targets = options.emptyCatalog ? [] : [...state.running.execution_targets.map(target => ({ ...target, task_supported: true, available: true, super_supported: true })), codex, disabled];
    const channels = ['claude-native', 'codex-native', 'gemini-native', 'claude-official', 'codex-official', 'gateway', 'codex-gateway'].map(id => ({ id, cli_available: !(id === 'gemini-native' && options.geminiMissing), native_task_supported: !options.legacyTaskCatalog && ['claude-native', 'claude-official', 'gemini-native'].includes(id) }));
    await route.fulfill({ status: options.catalogError ? 404 : 200, contentType: 'application/json', body: JSON.stringify(options.catalogError ? { detail: 'Upgrade the Orchestra service' } : { schema: 'orchestra.execution-targets.v1', source: 'running', targets, channels, default_pool: options.emptyCatalog ? null : { id: 'agentos-subordinate', selection: null, targets: ['cpa-luna'], available: true } }) });
  });
  await page.goto(base + '/channels');
  await page.getByText('Registered targets', { exact: true }).waitFor();
  return { page, state, calls, errors };
}

test('Desktop page is readable and initial opening never starts authentication', async () => {
  const { page, calls, errors } = await open();
  try {
    assert.equal(await page.getByRole('heading', { name: 'Connections and execution', exact: true }).count(), 1);
    assert.equal(calls.some(call => call.path.includes('official-auth')), false);
    await mkdir(artifacts, { recursive: true });
    await page.screenshot({ path: join(artifacts, 'channels-desktop.png'), fullPage: true });
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('Registering targets and reordering members save candidates only, without publication or authentication', async () => {
  const { page, calls, state, errors } = await open();
  try {
    await page.getByLabel('Target ID', { exact: true }).fill('claude-second');
    await page.getByRole('button', { name: 'Save candidate target' }).click();
    await page.getByRole('status').filter({ hasText: 'Official target registered as a candidate' }).waitFor();
    const pool = page.getByRole('region', { name: 'Super Candidate pool' });
    await pool.getByLabel('Add to Super').selectOption('claude-second');
    await pool.getByRole('button', { name: 'Add', exact: true }).click();
    await pool.getByRole('button', { name: 'Move up claude-second', exact: true }).click();
    await pool.getByRole('button', { name: 'Save Super Candidate' }).click();
    await page.getByRole('status').filter({ hasText: 'Candidate saved; running configuration unchanged' }).waitFor();
    assert.deepEqual(state.candidate.model_pools['agentos-superior'], ['claude-second', 'cpa-luna']);
    assert.deepEqual(state.running.model_pools['agentos-superior'], ['cpa-luna']);
    assert.equal(calls.some(call => call.path.includes('official-auth')), false);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('Browser official sign-in accepts one callback code and confirms success', async () => {
  const { page, calls, errors } = await open();
  try {
    await page.getByRole('button', { name: 'Check status', exact: true }).click();
    await page.getByText('Official native authentication confirmed', { exact: true }).waitFor();
    await page.getByRole('button', { name: 'Open official sign-in', exact: true }).click();
    const dialog = page.getByRole('dialog');
    await dialog.getByRole('link', { name: 'Open official authorization page' }).waitFor();
    assert.match(await dialog.getByRole('link').getAttribute('href'), /^https:\/\/claude\.ai\//);
    await dialog.getByLabel('Callback code from the official page').fill('SYNTHETIC_CALLBACK');
    await dialog.getByRole('button', { name: 'Send to the official client' }).click();
    assert.equal(await dialog.getByLabel('Callback code from the official page').inputValue(), '');
    await dialog.getByText('Official native authentication confirmed. No model tasks submitted.').waitFor();
    await dialog.getByRole('button', { name: 'Close', exact: true }).click();
    assert.equal(await dialog.isVisible(), false);
    assert.equal(calls.filter(call => call.path.endsWith('/reply')).length, 1);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('Cancelling sign-in sends cleanup without background retries', async () => {
  const { page, calls } = await open();
  try {
    await page.getByRole('button', { name: 'Open official sign-in', exact: true }).click();
    await page.getByRole('dialog').getByRole('link').waitFor();
    await page.getByRole('button', { name: 'Cancel sign-in', exact: true }).click();
    await page.getByRole('dialog').waitFor({ state: 'hidden' });
    assert.equal(await page.getByRole('dialog').isVisible(), false);
    assert.equal(calls.filter(call => call.method === 'DELETE').length, 1);
    assert.equal(calls.filter(call => call.path === '/admin/official-auth/login').length, 1);
  } finally { await page.close(); }
});

test('Authentication failures are actionable and never show unofficial links', async () => {
  let view = await open(undefined, { loginError: true });
  try {
    await view.page.getByRole('button', { name: 'Open official sign-in', exact: true }).click();
    await view.page.getByRole('alert').getByText('Official client missing; install Claude Code first.').waitFor();
    assert.equal(await view.page.getByRole('dialog').getByRole('link').isVisible(), false);
  } finally { await view.page.close(); }
  view = await open(undefined, { evilUrl: 'https://claude.ai.evil.invalid/oauth/authorize' });
  try {
    await view.page.getByRole('button', { name: 'Open official sign-in', exact: true }).click();
    await view.page.getByRole('dialog').getByText('Official client started; waiting for authorization.').waitFor();
    assert.equal(await view.page.getByRole('dialog').getByRole('link').isVisible(), false);
  } finally { await view.page.close(); }
});

test('Dispatch declarations consume running targets and show native methods without execution', async () => {
  const { page, calls, errors } = await open();
  try {
    await page.getByLabel('Current host', { exact: true }).selectOption('claude-code');
    await page.getByLabel('Current host connection', { exact: true }).selectOption('claude-official');
    await page.getByRole('button', { name: 'Inspect dispatch declaration' }).click();
    await page.getByText('claude-personal: Host-native Agent; available methods: Host-native Agent, Host teammate, Independent headless CLI', { exact: true }).waitFor();
    assert.equal(calls.filter(call => call.path === '/admin/sub-dispatch').length, 1);
    assert.equal(calls.some(call => call.path.includes('official-auth')), false);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('Closing dialog during login startup cancels the returned session immediately', async () => {
  const { page, calls, errors } = await open(undefined, { loginDelay: 250 });
  try {
    await page.getByRole('button', { name: 'Open official sign-in', exact: true }).click();
    await page.getByRole('button', { name: 'Cancel sign-in', exact: true }).click();
    await page.getByRole('dialog').waitFor({ state: 'hidden' });
    assert.equal(await page.getByRole('dialog').isVisible(), false);
    await page.waitForResponse(response => response.request().method() === 'DELETE');
    assert.equal(calls.filter(call => call.method === 'DELETE').length, 1);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('Codex device-code sign-in uses its independent official protocol without callback codes', async () => {
  const { page, calls, errors } = await open();
  try {
    await page.getByRole('button', { name: /^Official Codex/ }).click();
    await page.getByRole('button', { name: 'Device-code sign-in', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: 'Sign in to official Codex', exact: true });
    await dialog.getByText('TEST-1234', { exact: true }).waitFor();
    assert.match(await dialog.getByRole('link').getAttribute('href'), /^https:\/\/auth\.openai\.com\//);
    assert.equal(await dialog.locator('input').count(), 0);
    await dialog.getByText('Native Codex authentication confirmed. No model tasks submitted.', { exact: true }).waitFor();
    assert.equal(await dialog.locator('#codex-user-code').textContent(), '');
    await dialog.getByRole('button', { name: 'Close Codex sign-in' }).click();
    await dialog.waitFor({ state: 'hidden' });
    assert.deepEqual(calls.find(call => call.path === '/admin/codex-auth/login').body, { mode: 'device' });
    assert.equal(calls.some(call => call.path.startsWith('/admin/official-auth/')), false);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('Codex registration enables Super only; native direct copy requires no gateway', async () => {
  const { page, state, calls, errors } = await open();
  try {
    await page.getByRole('button', { name: /^Official Codex/ }).click();
    await page.getByLabel('Codex requested model', { exact: true }).fill('gpt-synthetic');
    await page.getByRole('button', { name: 'Save Codex candidate' }).click();
    await page.getByRole('status').filter({ hasText: 'Codex Super target saved as a candidate' }).waitFor();
    assert.equal(state.candidate.execution_targets.find(target => target.id === 'codex-personal').agent, 'codex');
    assert.equal(await page.getByLabel('Add to Sub').locator('option[value="codex-personal"]').count(), 0);
    await page.getByRole('button', { name: /^Retain native configuration/ }).click();
    await page.getByRole('heading', { name: 'Collaborate without changing connections.' }).waitFor();
    assert.equal(calls.some(call => call.path.includes('-auth')), false);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('Execution policy and SeatMux enablement consume backend producers without changing running configuration', async () => {
  const { page, state, errors } = await open();
  try {
    await page.getByRole('button', { name: 'View service-plan policy' }).click();
    await page.getByText('Sub task timeout: 120 seconds; prefer same connection: Yes', { exact: true }).waitFor();
    await page.getByRole('button', { name: 'Discover backend status' }).click();
    await page.getByText('SeatMux: Registered / Adapter enabled / Independent installation detected', { exact: true }).waitFor();
    await page.getByRole('button', { name: 'Register candidate with SeatMux disabled' }).click();
    await page.getByRole('status').filter({ hasText: 'SeatMux candidate registered (disabled)' }).waitFor();
    assert.equal(state.candidate.backend_plugins.seatmux.enabled, false);
    assert.equal(state.running.backend_plugins, undefined);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('Codex gateway candidates reuse upstream models and account references without official sign-in', async () => {
  const { page, state, calls, errors } = await open();
  try {
    await page.getByRole('button', { name: /^Existing gateway/ }).click();
    await page.getByLabel('Configured API model', { exact: true }).selectOption(JSON.stringify(['cpa', 'gpt-test']));
    await page.getByRole('button', { name: 'Save Codex gateway candidate' }).click();
    await page.getByRole('status').filter({ hasText: 'Codex gateway Super candidate saved' }).waitFor();
    const saved = calls.find(call => call.path === '/admin/model-config/execution-targets').body;
    assert.deepEqual(saved.target, { agent: 'codex', gateway: 'cpa', model: 'gpt-test', account: { mode: 'configured', ref: 'cpa' }, provider: 'cpa' });
    assert.equal(state.candidate.execution_targets.find(target => target.id === 'codex-api').channel, 'codex-gateway');
    assert.equal(await page.getByLabel('Add to Sub').locator('option[value="codex-api"]').count(), 0);
    assert.equal(calls.some(call => call.path.includes('-auth')), false);
    assert.deepEqual(state.running.model_pools['agentos-superior'], ['cpa-luna']);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('Gemini native registration reuses candidates; Super and task commands do not proxy authentication', async () => {
  const { page, state, calls, errors } = await open({ width: 390, height: 844 });
  try {
    await page.getByRole('button', { name: /^Retain native configuration/ }).click();
    await page.getByLabel('Native client', { exact: true }).selectOption('gemini-native');
    await page.getByLabel('Native target ID', { exact: true }).fill('gemini-personal');
    await page.getByLabel('Native target requested model', { exact: true }).fill('native-gemini-model');
    await page.getByRole('button', { name: 'Save native target candidate' }).click();
    await page.locator('#feedback').getByText(/Native target candidate saved/).waitFor();
    assert.deepEqual(state.candidate.execution_targets.find(target => target.id === 'gemini-personal').account, { mode: 'configured', ref: 'gemini-cli' });
    assert.equal(state.candidate.execution_targets.find(target => target.id === 'gemini-personal').agent, 'gemini_cli');
    assert.equal(await page.getByLabel('Add to Sub').locator('option[value="gemini-personal"]').count(), 1);
    assert.equal(state.running.execution_targets.some(target => target.id === 'gemini-personal'), false);
    await page.getByLabel('Launch target', { exact: true }).selectOption('channel:gemini-native');
    await page.getByLabel('Project directory', { exact: true }).fill('/workspace/gemini project');
    assert.deepEqual(parseCommand(await page.locator('#launch-command').inputValue()), ['orchestra', 'super', '--cwd=/workspace/gemini project', '--channel=gemini-native']);
    await page.getByLabel('Session purpose', { exact: true }).selectOption('sub');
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
    await missing.page.getByRole('button', { name: /^Retain native configuration/ }).click();
    await missing.page.locator('#native-client-status').getByText(/Gemini CLI.*Local client not found/).waitFor();
  } finally { await missing.page.close(); }
});

function parseCommand(command) {
  return JSON.parse(execFileSync('python3', ['-I', '-c', 'import json,shlex,sys; print(json.dumps(shlex.split(sys.argv[1])))', command], { encoding: 'utf8' }));
}

test('Optional resource policy preserves exact paths and does not claim a plan has enforced limits', async () => {
  const { page, calls, errors } = await open({ width: 390, height: 844 });
  try {
    await page.getByRole('button', { name: 'View service-plan policy' }).click();
    await page.locator('#policy-result').getByText(/concurrency limit 2; minimum available memory 2048 MiB; maximum load per CPU 1.5/).waitFor();
    await page.getByLabel('Session purpose', { exact: true }).selectOption('sub');
    await page.getByLabel('Launch target', { exact: true }).selectOption('channel:claude-native');
    await page.getByLabel('Project directory', { exact: true }).fill('/workspace/project');
    const policy = "/private/team's policy; $(touch NEVER).yaml";
    await page.getByLabel('Execution-policy file (optional)', { exact: true }).fill(policy);
    let args = parseCommand(await page.locator('#launch-command').inputValue());
    assert.deepEqual(args, ['orchestra', 'task', '--cwd=/workspace/project', '--policy=' + policy, '--channel=claude-native']);
    await page.getByLabel('Session purpose', { exact: true }).selectOption('super');
    args = parseCommand(await page.locator('#launch-command').inputValue());
    assert.equal(args[1], 'super'); assert.equal(args.includes('--policy=' + policy), true);
    await page.getByLabel('Execution-policy file (optional)', { exact: true }).fill('');
    assert.equal(parseCommand(await page.locator('#launch-command').inputValue()).some(x => x.startsWith('--policy=')), false);
    assert.equal(calls.some(call => call.method !== 'GET'), false);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
    await mkdir(artifacts, { recursive: true });
    await page.locator('#launcher').screenshot({ path: join(artifacts, 'resource-policy-mobile.png') });
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
  const old = await open(undefined, { legacyPolicy: true });
  try {
    await old.page.getByRole('button', { name: 'View service-plan policy' }).click();
    await old.page.locator('#policy-result').getByText(/This service declares no resource-admission capability/).waitFor();
    assert.deepEqual(old.errors, []);
  } finally { await old.page.close(); }
});

test('Launch entry points use the running catalog and safely preserve exact targets and quoted paths', async () => {
  const { page, state, calls, errors } = await open();
  try {
    await page.getByLabel('Launch target', { exact: true }).selectOption('channel:codex-native');
    const cwd = "/workspace/team's project; $(touch NEVER)";
    await page.getByLabel('Project directory', { exact: true }).fill(cwd);
    assert.deepEqual(parseCommand(await page.locator('#launch-command').inputValue()), ['orchestra', 'super', '--cwd=' + cwd, '--channel=codex-native']);
    await page.getByLabel('Session purpose', { exact: true }).selectOption('sub');
    await page.getByLabel('Launch target', { exact: true }).selectOption('target:cpa-luna');
    await page.getByLabel('Configuration file for the same instance', { exact: true }).fill('/config/private project.yaml');
    assert.deepEqual(parseCommand(await page.locator('#launch-command').inputValue()), ['orchestra', 'sub', '--config=/config/private project.yaml', '--cwd=' + cwd, '--model=cpa-luna', '--gateway-url=' + base]);
    const select = page.getByLabel('Launch target', { exact: true });
    assert.equal(await select.locator('option[value="target:codex-super"]').isDisabled(), true);
    assert.equal(await select.locator('option[value="target:seatmux-paused"]').isDisabled(), true);
    await page.locator('#launch-status').getByText(/Codex Sub result parsing remains blocked/).waitFor();
    await select.selectOption('pool');
    assert.equal(parseCommand(await page.locator('#launch-command').inputValue()).some(arg => arg.startsWith('--model')), false);
    // Candidate updates must not become running execution targets early.
    state.candidate.execution_targets.push({ id: 'candidate-only', model: 'not-running' });
    await page.getByRole('button', { name: 'Refresh catalog' }).click();
    assert.equal(await select.locator('option[value="target:candidate-only"]').count(), 0);
    assert.equal(calls.some(call => call.path.includes('-auth')), false);
    assert.equal(calls.some(call => call.method !== 'GET'), false);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('Native session entry points work without configuration; old catalog failures fabricate no targets', async () => {
  let view = await open(undefined, { emptyCatalog: true });
  try {
    await view.page.getByLabel('Launch target', { exact: true }).selectOption('channel:claude-native');
    await view.page.getByLabel('Project directory', { exact: true }).fill('/workspace/project');
    assert.deepEqual(parseCommand(await view.page.locator('#launch-command').inputValue()), ['orchestra', 'super', '--cwd=/workspace/project', '--channel=claude-native']);
    await view.page.getByLabel('Session purpose', { exact: true }).selectOption('sub');
    assert.deepEqual(parseCommand(await view.page.locator('#launch-command').inputValue()), ['orchestra', 'task', '--cwd=/workspace/project', '--channel=claude-native']);
    await view.page.getByLabel('Requested model for this run (optional)', { exact: true }).fill('native-test');
    assert.deepEqual(parseCommand(await view.page.locator('#launch-command').inputValue()), ['orchestra', 'task', '--cwd=/workspace/project', '--channel=claude-native', '--model=native-test']);
    assert.equal(await view.page.locator('#launch-config').isVisible(), false);
    await view.page.setViewportSize({ width: 390, height: 844 });
    assert.equal(await view.page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
    await mkdir(artifacts, { recursive: true });
    await view.page.locator('#launcher').screenshot({ path: join(artifacts, 'native-task-mobile.png') });
    assert.equal(await view.page.locator('#launch-target option[value="channel:codex-native"]').count(), 0);
    await view.page.getByLabel('Requested model for this run (optional)', { exact: true }).fill('');
    await view.page.getByLabel('Launch target', { exact: true }).selectOption('channel:claude-official');
    await view.page.locator('#launch-status').getByText(/The official entry requests claude-opus-5-5 by default/).waitFor();
    assert.deepEqual(view.errors, []);
  } finally { await view.page.close(); }
  view = await open(undefined, { emptyCatalog: true, legacyTaskCatalog: true });
  try {
    await view.page.getByLabel('Session purpose', { exact: true }).selectOption('sub');
    assert.equal(await view.page.locator('#copy-launch').isDisabled(), true);
    await view.page.locator('#launch-status').getByText(/No entry points available/).waitFor();
  } finally { await view.page.close(); }
  view = await open(undefined, { catalogError: true });
  try {
    await view.page.locator('#launch-status').getByText(/Candidates and old cache are not substituted/).waitFor();
    assert.equal(await view.page.locator('#launch-command').inputValue(), '');
    assert.equal(await view.page.getByLabel('Launch target', { exact: true }).isDisabled(), true);
    assert.deepEqual(view.errors, []);
  } finally { await view.page.close(); }
});

test('Quota shows running Pro priority without presenting unknown or stale readings as full quota', async () => {
  const { page, calls, errors } = await open({ width: 390, height: 844 }, { proFirst: true, dark: true });
  try {
    await page.locator('#quota-tbody').getByText('No official reading yet', { exact: true }).first().waitFor();
    assert.match(await page.locator('#running-preferred').textContent(), /^Super: claude-personal \/ claude-opus-5-5/);
    const rows = page.locator('#quota-tbody tr');
    assert.match(await rows.first().textContent(), /claude-personal.*remaining quota is not readable yet/);
    const missing = rows.filter({ hasText: 'unavailable' });
    assert.match(await missing.textContent(), /No official reading yet.*Stale.*Unknown/);
    assert.doesNotMatch(await missing.textContent(), /100|Remaining 100%|Used 0/);
    assert.match(await rows.filter({ hasText: 'cpa' }).textContent(), /Used 25%.*remaining 75 \/ 100.*Official reading.*in 1h/);
    assert.match(await rows.filter({ hasText: 'estimate' }).textContent(), /Local estimate.*Stale/);
    assert.doesNotMatch(await rows.filter({ hasText: 'payg' }).textContent(), /100%/);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await mkdir(artifacts, { recursive: true });
    await page.locator('#quota').screenshot({ path: join(artifacts, 'quota-dark-mobile.png') });
    assert.equal(calls.some(call => call.method !== 'GET' || call.path.includes('-auth')), false);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('Quota failures retry independently with GET only, without affecting catalog or upstream refresh', async () => {
  const { page, calls, errors } = await open(undefined, { quotaErrorOnce: true });
  try {
    await page.locator('#quota-error').waitFor({ state: 'visible' });
    assert.equal(await page.getByText('Registered targets', { exact: true }).isVisible(), true);
    await page.getByRole('button', { name: 'Retry', exact: true }).click();
    await page.locator('#quota-tbody').getByText('Official reading', { exact: true }).waitFor();
    assert.equal(await page.locator('#quota-error').isVisible(), false);
    assert.equal(calls.filter(call => call.path === '/admin/quota').length, 2);
    assert.equal(calls.some(call => call.method !== 'GET'), false);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('Phone width has no horizontal page overflow and controls remain reachable', async () => {
  const { page, errors } = await open({ width: 390, height: 844 });
  try {
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
    await page.getByRole('button', { name: 'Existing gateway', exact: false }).click();
    assert.equal(await page.getByRole('heading', { name: 'Keep using existing channels.' }).isVisible(), true);
    assert.equal(await page.locator('.directory').evaluate(el => el.scrollWidth <= el.clientWidth && el.scrollLeft === 0), true);
    assert.equal(await page.locator('.channel').evaluateAll(elements => elements.every(el => el.scrollWidth <= el.clientWidth)), true);
    await page.screenshot({ path: join(artifacts, 'channels-mobile.png'), fullPage: true });
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});

test('pool order switches catalogs locally and charts only reported official percentages', async () => {
  const {page, calls, errors} = await open(undefined, {proFirst:true});
  try {
    const priorities = page.getByRole('list', {name:'Super target priority'});
    await priorities.getByText('claude-personal', {exact:true}).waitFor();
    assert.deepEqual(await priorities.locator('strong').allTextContents(), ['claude-personal', 'cpa-luna']);
    const target = priorities.locator('button').last();
    await target.click();
    const marked = page.locator('.route-target[aria-pressed="true"]');
    assert.equal(await marked.count(), await page.locator('.route-target[data-target="cpa-luna"]').count());
    await target.click();
    assert.equal(await marked.count(), 0);
    await target.click();
    await page.getByRole('button', {name:'Candidate', exact:true}).click();
    assert.equal(await marked.count(), 0);
    assert.deepEqual(await priorities.locator('strong').allTextContents(), ['cpa-luna']);
    assert.match(await page.locator('#running-preferred').textContent(), /claude-personal/);
    const meter = page.locator('#quota .quota-used');
    await meter.first().waitFor();
    assert.equal(await meter.count(), 1);
    assert.equal(await meter.getAttribute('value'), '25');
    assert.ok(calls.every(call => call.method === 'GET'));
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});
