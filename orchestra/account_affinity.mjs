// Account affinity for the local Antigravity proxy. The database is private and
// stores a hash of the gateway session ID, never the ID or request contents.
import { createHash } from 'node:crypto';
import { mkdirSync, chmodSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';

// Match router/affinity.py TTL: bindings unseen for six hours no longer count as
// active sessions; retain them in the database for historical provenance only.
const ACTIVE_BINDING_TTL_MS = 6 * 60 * 60 * 1000;
// Bucket noisy quota readings by 5% before comparison; 100% and 99% are effectively equivalent.
// Break bucket ties by binding count/last use, avoiding oscillation between adjacent readings.
const QUOTA_BUCKET = 0.05;

function remainingFraction(account, model) {
    // Two sources: /account-limits responses use limits; in-memory proxy refreshes use
    // account.quota.models, populated by the server.js handler and asynchronously
    // persisted to accounts.json. Reading only limits misses account objects and
    // was observed to silently revert distribution to the global sticky pointer.
    const entry = account?.limits?.[model] || account?.quota?.models?.[model];
    if (!entry) return null;
    if (typeof entry.remainingFraction === 'number') {
        // Nonfinite readings are unknown, never clamped to full/zero or allowed into quota buckets.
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
 * Choose accounts for sessions without existing prefixes by remaining-quota bucket, then fewer bindings.
 *
 * The proxy's original sticky strategy uses global #currentIndex:
 * all new sessions bind the current account until it empties. Observed on
 * 2026-11-02: five accounts had 165 bindings, distributed 48/38/35/26/18; three emptied sequentially
 * while two retained 93%–100%, yet new sessions already failed despite available capacity.
 *
 * Change new-session selection only; the first half of select() returns existing bindings directly,
 * preserving every existing session's account.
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
        // Accounts without readings do not enter quota comparisons; otherwise missing limits would
        // prevent fair selection. If all accounts lack readings, fall back to choose() below.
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
        // Add updated_at to legacy databases. Existing NULL rows retain historical provenance but
        // do not count as active bindings; the first postupgrade round recounts from zero.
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
