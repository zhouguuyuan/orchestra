// Synthetic deployment diagnostics only: no real settings writes, restarts or model calls.
import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { createServer } from 'node:http';
import { readFile, mkdir } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { homedir } from 'node:os';
import { join } from 'node:path';
const require = createRequire(new URL('../package.json', import.meta.url));
const { chromium } = require('@playwright/test');
let browser, server, base;
before(async () => {
  const html = await readFile(new URL('../orchestra/web/channels.html', import.meta.url));
  server = createServer((_, res) => { res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' }); res.end(html); });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  base = `http://127.0.0.1:${server.address().port}`;
  browser = await chromium.launch({ headless: true });
});
after(async () => { await browser?.close(); await new Promise(resolve => server.close(resolve)); });
function fixture() {
  return { schema: 'orchestra.deployment.v1', instance: { registered: true, status: 'ready', url: 'http://127.0.0.1:45678', home: '/synthetic/orchestra', config: '/synthetic/orchestra/providers.yaml', version: 'test-version', running_version: 'test-version' },
    configuration: { status: 'configured', candidate_pending: false }, client: { mode: 'local', status: 'bound', path: '/synthetic/claude/settings.json', reason: null, drift: [], backup: '/synthetic/backups/settings.json' },
    runtime: { generation_verified: false, restart_safe: true, active_native_sessions: 0 }, commands: { deploy_local: "orchestra deploy --home '/synthetic/orchestra' --mode local", deploy_service_only: "orchestra deploy --home '/synthetic/orchestra' --mode service-only", check: "orchestra doctor --home '/synthetic/orchestra'" }, warnings: [] };
}
async function open(options = {}) {
  const page = await browser.newPage({ viewport: options.mobile ? { width: 390, height: 844 } : { width: 1440, height: 1100 } });
  if (options.mobile) await page.emulateMedia({ colorScheme: 'dark' });
  const calls = [], errors = []; let attempt = 0; const data = fixture();
  options.modify?.(data);
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/admin/**', async route => {
    const path = new URL(route.request().url()).pathname, method = route.request().method(); calls.push({ path, method });
    let body = {}, status = 200;
    if (path === '/admin/deployment') {
      attempt++;
      if (options.failOnce && attempt === 1) { status = 404; body = { detail: 'Legacy version lacks deployment diagnostics' }; } else body = data;
    } else if (path === '/admin/model-config') body = { revision: 'a'.repeat(64), running: {}, candidate: { providers: [], execution_targets: [], model_pools: {} }, diff: { changed: false } };
    else if (path === '/admin/quota') body = { providers: {}, official: {} };
    await route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
  });
  await page.route('**/v1/execution-targets', route => route.fulfill({ contentType: 'application/json', body: JSON.stringify({ schema: 'orchestra.execution-targets.v1', source: 'running', channels: [], targets: [] }) }));
  await page.goto(base + '/channels');
  return { page, calls, errors, data };
}
test('Local status is layered; opening performs no writes or model calls', async () => {
  const { page, calls, errors } = await open();
  try {
    await page.locator('#deployment-client').filter({ hasText: 'Connection fields match this instance' }).waitFor();
    assert.match(await page.locator('#deployment-command').inputValue(), /--mode local$/);
    assert.match(await page.locator('#deployment-generation').textContent(), /Unverified/);
    assert.match(await page.locator('#deployment-details').textContent(), /Private settings backup/);
    assert.equal(calls.some(call => call.method !== 'GET'), false);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});
test('Drift exposes key names only; active sessions prevent a safe-restart claim', async () => {
  const { page, errors } = await open({ modify(data) { data.client.status = 'drifted'; data.client.drift = ['env.ANTHROPIC_BASE_URL']; data.runtime.restart_safe = false; data.runtime.active_native_sessions = 1; } });
  try {
    await page.locator('#deployment-client').filter({ hasText: 'env.ANTHROPIC_BASE_URL' }).waitFor();
    assert.match(await page.locator('#deployment-warnings').textContent(), /Do not restart/);
    assert.equal(await page.getByRole('button', { name: 'Restart service', exact: true }).count(), 0);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});
test('Service-only and sidecar modes never promise to modify the visitor computer', async () => {
  const { page, calls } = await open({ modify(data) { data.client.mode = 'service-only'; data.client.status = 'skipped'; data.client.reason = 'service_only'; } });
  try {
    await page.locator('#deployment-command').filter({ visible: true }).waitFor();
    await page.waitForFunction(() => document.getElementById('deployment-command').value.endsWith('--mode service-only'));
    assert.equal(await page.locator('#deployment-scenario').inputValue(), 'remote');
    assert.match(await page.locator('#deployment-scenario-help').textContent(), /browser cannot modify the visitor computer/);
    await page.locator('#deployment-scenario').selectOption('sidecar');
    assert.match(await page.locator('#deployment-command').inputValue(), /--mode service-only$/);
    assert.match(await page.locator('#deployment-scenario-help').textContent(), /does not take over/);
    assert.equal(calls.some(call => call.method !== 'GET'), false);
  } finally { await page.close(); }
});
test('Legacy API failure clears state; retry recovers without guessing from cached values', async () => {
  const { page, calls, errors } = await open({ failOnce: true });
  try {
    await page.locator('#deployment-error').filter({ hasText: 'Legacy version lacks deployment diagnostics' }).waitFor();
    assert.equal(await page.locator('#deployment-command').inputValue(), '');
    assert.equal(await page.locator('#copy-deployment').isDisabled(), true);
    await page.locator('#retry-deployment').click();
    await page.locator('#deployment-client').filter({ hasText: 'Connection fields match this instance' }).waitFor();
    assert.equal(await page.locator('#deployment-error').isVisible(), false);
    assert.equal(calls.filter(call => call.path === '/admin/deployment').length, 2);
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});
test('Initial empty configuration has a next action, not fake generation or binding success', async () => {
  const { page } = await open({ modify(data) { data.configuration.status = 'setup'; data.client.status = 'skipped'; data.client.reason = 'canonical_pools_unavailable'; } });
  try {
    await page.locator('#deployment-configuration').filter({ hasText: 'First setup' }).waitFor();
    assert.match(await page.locator('#deployment-client').textContent(), /not ready to serve as a Messages/);
    assert.match(await page.locator('#deployment-generation').textContent(), /Unverified/);
  } finally { await page.close(); }
});
test('Dark mobile layout has no horizontal overflow and dynamic content cannot execute HTML', async () => {
  const { page, errors } = await open({ mobile: true, modify(data) { data.warnings = ['<img src=x onerror="window.injected=true">']; } });
  try {
    await page.locator('#deployment-client').filter({ hasText: 'Connection fields match this instance' }).waitFor();
    await page.locator('#deployment').scrollIntoViewIfNeeded();
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
    assert.equal(await page.evaluate(() => window.injected), undefined);
    const artifacts = join(homedir(), '.cache/orchestra/browser-tests'); await mkdir(artifacts, { recursive: true });
    await page.screenshot({ path: join(artifacts, 'deployment-mobile-dark.png'), fullPage: true });
    assert.deepEqual(errors, []);
  } finally { await page.close(); }
});
