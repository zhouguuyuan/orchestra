import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { AccountAffinity } from '../orchestra/account_affinity.mjs';

test('sessions remain on their accounts, survive restart and fail over only when needed', () => {
    const dir = mkdtempSync(join(tmpdir(), 'gw-affinity-test-'));
    const accounts = [{email: 'a'}, {email: 'b'}];
    const strategy = { isAccountUsable: (a, m) => !a.isInvalid && a.enabled !== false && !(a.modelRateLimits?.[m]?.resetTime > Date.now()) };
    let current = 0;
    const choose = () => ({account: accounts[current], index: current, waitMs: 0});
    try {
        let affinity = new AccountAffinity(dir);
        assert.equal(affinity.select('one', accounts, 'm', strategy, choose).account.email, 'a');
        current = 1;
        assert.equal(affinity.select('two', accounts, 'm', strategy, choose).account.email, 'b');
        assert.equal(affinity.select('one', accounts, 'm', strategy, choose).account.email, 'a');
        affinity.close();
        affinity = new AccountAffinity(dir);
        assert.equal(affinity.select('one', accounts, 'm', strategy, choose).account.email, 'a');
        accounts[0].modelRateLimits = {m: {isRateLimited: true, resetTime: Date.now() + 10000}};
        const waiting = affinity.select('one', accounts, 'm', strategy, choose);
        assert.equal(waiting.account, null);
        assert.ok(waiting.waitMs > 0);
        accounts[0].modelRateLimits.m.resetTime = Date.now() + 300000;
        assert.equal(affinity.select('one', accounts, 'm', strategy, choose, 0).account.email, 'a', 'probe stale limit once');
        assert.equal(affinity.select('one', accounts, 'm', strategy, choose, 1).account.email, 'b', 'switch after real failure');
        accounts[0].modelRateLimits = {};
        assert.equal(affinity.select('one', accounts, 'm', strategy, choose).account.email, 'b');
        assert.equal(affinity.select('', accounts, 'm', strategy, choose).account.email, 'b');
        affinity.close();
    } finally { rmSync(dir, {recursive: true, force: true}); }
});

test('new sessions spread by remaining quota; existing bindings never move', () => {
    const dir = mkdtempSync(join(tmpdir(), 'gw-affinity-test-'));
    const accounts = [
        {email: 'low', limits: {m: {remainingFraction: 0.05}}, lastUsed: 1},
        // In-memory proxy readings use quota.models rather than limits; support both sources.
        {email: 'high-a', quota: {models: {m: {remainingFraction: 0.9}}}, lastUsed: 2000},
        {email: 'high-b', limits: {m: {remainingFraction: 0.9}}, lastUsed: 1000},
    ];
    const strategy = {
        isAccountUsable: () => true,
        getUsableAccounts: (all, model) => all.map((account, index) => ({account, index})),
    };
    // The proxy's sticky strategy always returns the first account; new sessions must use the quota-aware selector.
    const choose = () => ({account: accounts[0], index: 0, waitMs: 0});
    try {
        const affinity = new AccountAffinity(dir);
        assert.equal(affinity.select('n1', accounts, 'm', strategy, choose).account.email, 'high-b',
            'Choose the least recently used account within the same quota bucket');
        assert.equal(affinity.select('n2', accounts, 'm', strategy, choose).account.email, 'high-a',
            'Choose fewer active bindings when quota buckets and recent usage tie');
        assert.equal(affinity.select('n1', accounts, 'm', strategy, choose).account.email, 'high-b',
            'Existing bindings stay even when another account has higher quota');
        assert.equal(affinity.select('n3', accounts, 'm', strategy, choose).account.email.startsWith('high-'), true,
            'Low-quota accounts do not receive new sessions');
        accounts[1].quota.models.m.remainingFraction = 0;
        accounts[2].limits.m.remainingFraction = 0;
        assert.equal(affinity.select('n4', accounts, 'm', strategy, choose).account.email, 'low',
            'Use lower-quota accounts only after higher-quota accounts empty');
        affinity.close();
    } finally { rmSync(dir, {recursive: true, force: true}); }
});

test('an existing bindings table without updated_at is migrated in place', async () => {
    const { DatabaseSync } = await import('node:sqlite');
    const dir = mkdtempSync(join(tmpdir(), 'gw-affinity-test-'));
    const db = new DatabaseSync(join(dir, 'sessions.sqlite'));
    db.exec('CREATE TABLE bindings (session TEXT PRIMARY KEY, account TEXT NOT NULL)');
    db.exec("INSERT INTO bindings(session, account) VALUES ('legacy', 'a')");
    db.close();
    const accounts = [{email: 'a'}, {email: 'b'}];
    const strategy = {isAccountUsable: () => true};
    const choose = () => ({account: accounts[1], index: 1, waitMs: 0});
    try {
        const affinity = new AccountAffinity(dir);
        assert.equal(affinity.select('new-session', accounts, 'm', strategy, choose).account.email, 'b');
        affinity.close();
    } finally { rmSync(dir, {recursive: true, force: true}); }
});
