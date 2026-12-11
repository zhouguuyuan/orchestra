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
        // 代理内存里的读数在 `quota.models`，不是 `limits`；两种都要能读。
        {email: 'high-a', quota: {models: {m: {remainingFraction: 0.9}}}, lastUsed: 2000},
        {email: 'high-b', limits: {m: {remainingFraction: 0.9}}, lastUsed: 1000},
    ];
    const strategy = {
        isAccountUsable: () => true,
        getUsableAccounts: (all, model) => all.map((account, index) => ({account, index})),
    };
    // 代理自带的 sticky 策略永远返回第一个账号；新会话必须绕开它。
    const choose = () => ({account: accounts[0], index: 0, waitMs: 0});
    try {
        const affinity = new AccountAffinity(dir);
        assert.equal(affinity.select('n1', accounts, 'm', strategy, choose).account.email, 'high-b',
            '同额度档位时选最近最少使用的账号');
        assert.equal(affinity.select('n2', accounts, 'm', strategy, choose).account.email, 'high-a',
            '同档位且最近使用时间接近时，绑定数少的账号接手');
        assert.equal(affinity.select('n1', accounts, 'm', strategy, choose).account.email, 'high-b',
            '已有绑定不因别的账号额度更高而搬家');
        assert.equal(affinity.select('n3', accounts, 'm', strategy, choose).account.email.startsWith('high-'), true,
            '低额度账号不接新会话');
        accounts[1].quota.models.m.remainingFraction = 0;
        accounts[2].limits.m.remainingFraction = 0;
        assert.equal(affinity.select('n4', accounts, 'm', strategy, choose).account.email, 'low',
            '高额度账号都空了才轮到低额度账号');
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
