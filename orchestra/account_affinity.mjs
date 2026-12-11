// Account affinity for the local Antigravity proxy. The database is private and
// stores a hash of the gateway session ID, never the ID or request contents.
import { createHash } from 'node:crypto';
import { mkdirSync, chmodSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';

// 与网关 router/affinity.py 的 TTL 对齐：超过 6 小时没再出现的绑定不再算
// 「在跑的会话」，只作为历史痕迹保留在库里。
const ACTIVE_BINDING_TTL_MS = 6 * 60 * 60 * 1000;
// 额度读数有噪声（同一档 100% / 99% 没有实质区别），先按 5% 分桶再比较；
// 桶相同时才用「绑定数、最近使用」分流，避免新会话在相邻读数之间来回跳。
const QUOTA_BUCKET = 0.05;

function remainingFraction(account, model) {
    // 两个来源：`/account-limits` 的响应用 `limits`；代理在内存里刷新的是
    // `account.quota.models`（server.js 的 /account-limits handler 写入，并异步
    // 落盘到 accounts.json）。⛔ 不要只读 `limits`：账户对象上没有这个字段，
    // 实测会让分流静默退回全局 sticky 指针。
    const entry = account?.limits?.[model] || account?.quota?.models?.[model];
    if (!entry) return null;
    if (typeof entry.remainingFraction === 'number') {
        // 非有限读数是未知，不夹成满额／零，也不让 NaN 进入额度分桶。
        return Number.isFinite(entry.remainingFraction)
            ? Math.max(0, Math.min(1, entry.remainingFraction)) : null;
    }
    if (typeof entry.remaining === 'string') {
        const pct = Number.parseFloat(entry.remaining);
        if (Number.isFinite(pct)) return Math.max(0, Math.min(1, pct / 100));
    }
    return null;
}

/**
 * 给**没有旧前缀**的会话挑账号：先看剩余额度档位，再让绑定数少的账号接手。
 *
 * 为什么不直接调用代理自带的 sticky 策略：那个策略是**全局** `#currentIndex`
 * ——所有新会话都会绑到同一个「当前账号」，直到它被打空才换下一个。实测
 * 2026-11-02：5 个账号、165 个绑定 = 48/38/35/26/18，三个账号被依次打光，
 * 另外两个还剩 93%~100% ⇒ 「明明还有额度」却已经在新会话上失败。
 *
 * 这里只改**新会话**的落点；`select()` 上半段对已有绑定直接返回，老会话
 * 一个都不搬家（「新 session 才分流，老 session 不搬家」）。
 */
function chooseByQuota(accounts, model, strategy, counts, choose) {
    const entries = typeof strategy.getUsableAccounts === 'function'
        ? strategy.getUsableAccounts(accounts, model)
        : accounts
            .map((account, index) => ({ account, index }))
            .filter(({ account }) => strategy.isAccountUsable(account, model));

    let best = null;
    for (const entry of entries) {
        const fraction = remainingFraction(entry.account, model);
        // 没有额度读数的账号不参与分流：否则一个还没拉到 limits 的账号会
        // 永远抢不到新会话。所有账号都没读数时才退回 choose()（见函数末尾）。
        if (fraction === null) continue;
        const candidate = {
            ...entry,
            bucket: Math.round(fraction / QUOTA_BUCKET),
            count: counts.get(entry.account.email) || 0,
            lastUsed: Number(entry.account.lastUsed) || 0,
        };
        if (!best
            || candidate.bucket > best.bucket
            || (candidate.bucket === best.bucket && candidate.count < best.count)
            || (candidate.bucket === best.bucket && candidate.count === best.count
                && candidate.lastUsed < best.lastUsed)
            || (candidate.bucket === best.bucket && candidate.count === best.count
                && candidate.lastUsed === best.lastUsed && candidate.index < best.index)) {
            best = candidate;
        }
    }

    if (!best) return choose();
    best.account.lastUsed = Date.now();
    return { account: best.account, index: best.index, waitMs: 0 };
}

export class AccountAffinity {
    constructor(directory = process.env.ANTIGRAVITY_AFFINITY_DIR || join(homedir(), '.local/state/antigravity-affinity')) {
        mkdirSync(directory, { recursive: true, mode: 0o700 });
        chmodSync(directory, 0o700);
        this.db = new DatabaseSync(join(directory, 'sessions.sqlite'));
        chmodSync(join(directory, 'sessions.sqlite'), 0o600);
        this.db.exec('PRAGMA busy_timeout=5000; CREATE TABLE IF NOT EXISTS bindings (session TEXT PRIMARY KEY, account TEXT NOT NULL)');
        // 旧库没有 updated_at：补一列。已有行的值为 NULL，只作为历史痕迹，
        // 不参与「活跃绑定数」——升级后的第一轮会从 0 开始重新计数。
        const columns = this.db.prepare('PRAGMA table_info(bindings)').all();
        if (!columns.some(column => column.name === 'updated_at')) {
            this.db.exec('ALTER TABLE bindings ADD COLUMN updated_at REAL');
        }
        this.get = this.db.prepare('SELECT account FROM bindings WHERE session = ?');
        this.put = this.db.prepare('INSERT INTO bindings(session, account, updated_at) VALUES (?, ?, ?) ON CONFLICT(session) DO UPDATE SET account=excluded.account, updated_at=excluded.updated_at');
        this.touch = this.db.prepare('UPDATE bindings SET updated_at = ? WHERE session = ?');
        this.active = this.db.prepare('SELECT account, COUNT(*) AS n FROM bindings WHERE updated_at >= ? GROUP BY account');
    }

    #counts(now) {
        return new Map(this.active.all(now - ACTIVE_BINDING_TTL_MS).map(row => [row.account, row.n]));
    }

    select(sessionId, accounts, model, strategy, choose, attempt = 0) {
        if (!sessionId) return choose();
        const key = createHash('sha256').update(sessionId).digest('hex');
        const now = Date.now();
        const bound = this.get.get(key)?.account;
        const index = accounts.findIndex(a => a.email === bound);
        if (index >= 0) {
            const account = accounts[index];
            if (strategy.isAccountUsable(account, model)) {
                this.touch.run(now, key);
                return { account, index, waitMs: 0 };
            }
            // Preserve cache across short cooldowns; only a real longer outage or
            // explicit account invalidation/disable justifies switching.
            const limit = account.modelRateLimits?.[model];
            const delay = Math.max(limit?.isRateLimited ? limit.resetTime - now : 0,
                (account.coolingDownUntil || 0) - now);
            const allowed = !model || !Array.isArray(account.allowedModels) || account.allowedModels.includes(model);
            if (!account.isInvalid && account.enabled !== false && allowed) {
                if (delay > 0 && delay <= 120000) return { account: null, index, waitMs: delay };
                // A cached long limit can be stale. Probe the bound account once;
                // retries after an actual failure honor the proxy's current state.
                if (attempt === 0 && delay > 120000) {
                    this.touch.run(now, key);
                    return { account, index, waitMs: 0 };
                }
            }
        }
        const result = chooseByQuota(accounts, model, strategy, this.#counts(now), choose);
        if (result.account?.email) this.put.run(key, result.account.email, now);
        return result;
    }
    close() { this.db.close(); }
}
