import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { execFileSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';

const source = process.env.ANTIGRAVITY_PROXY_SOURCE;
test('patched real proxy manager and both request handlers carry session identity', {timeout: 15000, skip: !source && 'Explicit ANTIGRAVITY_PROXY_SOURCE pointing to reviewed dependency source is required'}, async (t) => {
    // The imported legacy proxy owns a module-level cleanup interval; control it only in tests so passing assertions can exit.
    t.mock.timers.enable({apis: ['setInterval']});
    const pendingSaves = [];
    const root = mkdtempSync(join(tmpdir(), 'gw-proxy-test-'));
    const old = process.env.ANTIGRAVITY_AFFINITY_DIR;
    process.env.ANTIGRAVITY_AFFINITY_DIR = join(root, 'state');
    try {
        const dest = join(root, 'proxy');
        execFileSync(process.execPath, ['scripts/build_affinity_proxy.mjs', source, dest]);
        const server = readFileSync(join(dest, 'src/server.js'), 'utf8');
        assert.match(server, /request\.gatewaySession = req\.get\('x-gateway-session'\)/);
        const accountFile = join(root, 'accounts.json');
        writeFileSync(accountFile, JSON.stringify({activeIndex: 0, accounts: [{email:'one@example.invalid'}, {email:'two@example.invalid'}]}));
        const { AccountManager } = await import(pathToFileURL(join(dest, 'src/account-manager/index.js')));
        const manager = new AccountManager(accountFile);
        const saveToDisk = manager.saveToDisk.bind(manager);
        manager.saveToDisk = (...args) => {
            const pending = saveToDisk(...args);
            pendingSaves.push(pending);
            return pending;
        };
        await manager.initialize('sticky');
        assert.equal(manager.selectAccount('test-model', {sessionId:'session-one'}).account.email, 'one@example.invalid');
        manager.markInvalid('one@example.invalid', 'test');
        assert.equal(manager.selectAccount('test-model', {sessionId:'session-one'}).account.email, 'two@example.invalid');
        assert.equal(manager.selectAccount('test-model', {sessionId:'session-two'}).account.email, 'two@example.invalid');
        const sentinel = Error('selection reached');
        let seen;
        const fake = {getAccountCount: () => 1, clearExpiredLimits() {}, getAvailableAccounts: () => [{}], selectAccount(model, options) { seen = [model, options.sessionId]; throw sentinel; }};
        const {sendMessage} = await import(pathToFileURL(join(dest, 'src/cloudcode/message-handler.js')));
        await assert.rejects(sendMessage({model:'test-model', gatewaySession:'expected'}, fake), e => e === sentinel);
        assert.deepEqual(seen, ['test-model', 'expected']);
        const {sendMessageStream} = await import(pathToFileURL(join(dest, 'src/cloudcode/streaming-handler.js')));
        await assert.rejects(sendMessageStream({model:'test-model', gatewaySession:'expected'}, fake).next(), e => e === sentinel);
        assert.deepEqual(seen, ['test-model', 'expected']);
    } finally {
        await Promise.all(pendingSaves);
        t.mock.timers.reset();
        if (old === undefined) delete process.env.ANTIGRAVITY_AFFINITY_DIR; else process.env.ANTIGRAVITY_AFFINITY_DIR = old;
        rmSync(root, {recursive:true, force:true});
    }
});
