import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { AccountAffinity } from '../orchestra/account_affinity.mjs';

function account(email, source, fraction) {
    const entry = { m: { remainingFraction: fraction } };
    return source === 'limits'
        ? { email, limits: entry }
        : { email, quota: { models: entry } };
}

function withAffinity(run) {
    const dir = mkdtempSync(join(tmpdir(), 'gw-affinity-numeric-'));
    let affinity;
    try {
        affinity = new AccountAffinity(dir);
        run(affinity);
    } finally {
        affinity?.close();
        rmSync(dir, { recursive: true, force: true });
    }
}

const strategy = { isAccountUsable: () => true };
for (const source of ['limits', 'quota']) {
    for (const value of [NaN, Infinity, -Infinity]) {
        test(`${source} ${value} must not outrank actual healthy readings`, () => {
            withAffinity(affinity => {
                const accounts = [account('bad', source, value), account('healthy', source, 0.25)];
                let fallbacks = 0;
                const choose = () => {
                    fallbacks += 1;
                    return { account: accounts[0], index: 0, waitMs: 0 };
                };
                const result = affinity.select('new', accounts, 'm', strategy, choose);
                assert.equal(result.account.email, 'healthy');
                assert.equal(fallbacks, 0);
            });
        });
        test(`${source} with only ${value} and missing readings retains unknown fallback`, () => {
            withAffinity(affinity => {
                const accounts = [account('bad', source, value), { email: 'unknown' }];
                let fallbacks = 0;
                const choose = () => {
                    fallbacks += 1;
                    return { account: accounts[1], index: 1, waitMs: 7 };
                };
                const result = affinity.select('new', accounts, 'm', strategy, choose);
                assert.equal(fallbacks, 1);
                assert.equal(result.account.email, 'unknown');
                assert.equal(result.waitMs, 7);
            });
        });
    }
    for (const value of [0, 0.5, 1]) {
        test(`${source} finite reading ${value} preserves existing selection semantics`, () => {
            withAffinity(affinity => {
                const accounts = [account('known', source, value), { email: 'unknown' }];
                const choose = () => assert.fail('Actual readings must not use unknown fallback');
                const result = affinity.select('new', accounts, 'm', strategy, choose);
                assert.equal(result.account.email, 'known');
            });
        });
    }
}
