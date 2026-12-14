// Build a separate patched proxy; the installed package is never overwritten.
// Usage: node scripts/build_affinity_proxy.mjs INSTALLED_PACKAGE NEW_DIRECTORY
import { cpSync, existsSync, lstatSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const [sourceArg, targetArg] = process.argv.slice(2);
if (!sourceArg || !targetArg) throw Error('Usage: node scripts/build_affinity_proxy.mjs INSTALLED_PACKAGE NEW_DIRECTORY');
const source = resolve(sourceArg), target = resolve(targetArg);
if (existsSync(target) || target.startsWith(source + sep) || source.startsWith(target + sep)) throw Error('Target must be a new directory outside the installed package');
const pkg = JSON.parse(readFileSync(join(source, 'package.json'), 'utf8'));
if (pkg.name !== 'antigravity-claude-proxy' || pkg.version !== '2.9.1') throw Error('Unsupported proxy version; revalidate patch before upgrading');
const edits = new Map();
function patch(path, oldText, newText) {
    // cpSync preserves links; later writes could follow copied links into the original package or outside the directory.
    // Check files and parents before copying; never expand copy scope through automatic dereferencing.
    let current = source;
    for (const part of path.split('/')) {
        current = join(current, part);
        if (lstatSync(current).isSymbolicLink()) {
            throw Error(`Symbolic link patch path rejected: ${path}; use a stable source copy without links in its path`);
        }
    }
    const text = edits.get(path) ?? readFileSync(join(source, path), 'utf8');
    const i = text.indexOf(oldText);
    if (i < 0 || text.indexOf(oldText, i + oldText.length) >= 0) throw Error(`Unexpected proxy source: ${path}`);
    edits.set(path, text.slice(0, i) + newText + text.slice(i + oldText.length));
}
patch('src/server.js', '        logger.info(`[API] Request for model: ${request.model}, stream: ${!!stream}`);',
`        request.gatewaySession = req.get('x-gateway-session');
        logger.info(\`[API] Request for model: \${request.model}, stream: \${!!stream}\`);`);
for (const path of ['src/cloudcode/message-handler.js', 'src/cloudcode/streaming-handler.js']) {
    patch(path, 'accountManager.selectAccount(model);', 'accountManager.selectAccount(model, { sessionId: anthropicRequest.gatewaySession, attempt });');
    patch(path,
`                                    const tierIndex = Math.min(capacityRetryCount, CAPACITY_BACKOFF_TIERS_MS.length - 1);
                                    const waitMs = resetMs || CAPACITY_BACKOFF_TIERS_MS[tierIndex];`,
`                                    const tierIndex = Math.min(capacityRetryCount, CAPACITY_BACKOFF_TIERS_MS.length - 1);
                                    const waitMs = Math.min(resetMs && resetMs < 30000 ? resetMs : CAPACITY_BACKOFF_TIERS_MS[tierIndex], 10000);`);
}
patch('src/cloudcode/rate-limit-state.js',
`export function isModelCapacityExhausted(errorText) {
    const lower = (errorText || '').toLowerCase();
    return lower.includes('model_capacity_exhausted') ||
        lower.includes('capacity_exhausted') ||
        lower.includes('model is currently overloaded') ||
        lower.includes('service temporarily unavailable');
}`,
`export function isModelCapacityExhausted(errorText) {
    const lower = (errorText || '').toLowerCase();
    return lower.includes('model_capacity_exhausted') ||
        lower.includes('capacity_exhausted') ||
        lower.includes('exhausted your capacity') ||
        lower.includes('resource has been exhausted') ||
        lower.includes('model is currently overloaded') ||
        lower.includes('service temporarily unavailable');
}`);
patch('src/cloudcode/rate-limit-state.js',
`export function calculateSmartBackoff(errorText, serverResetMs, consecutiveFailures = 0) {
    // If server provides a reset time, use it (with minimum floor to prevent loops)
    if (serverResetMs && serverResetMs > 0) {
        return Math.max(serverResetMs, MIN_BACKOFF_MS);
    }`,
`export function calculateSmartBackoff(errorText, serverResetMs, consecutiveFailures = 0) {
    const isCap = isModelCapacityExhausted(errorText);
    // If server provides a reset time, use it (with minimum floor to prevent loops)
    // Ignore phantom quota reset (>30s) during capacity shedding
    if (serverResetMs && serverResetMs > 0 && !(isCap && serverResetMs > 30000)) {
        return Math.max(serverResetMs, MIN_BACKOFF_MS);
    }`);
patch('src/cloudcode/rate-limit-parser.js',
`    // Check for quota exhaustion (daily/hourly limits)
    if (lower.includes('quota_exhausted') ||
        lower.includes('quotaresetdelay') ||
        lower.includes('quotaresettimestamp') ||
        lower.includes('resource_exhausted') ||
        lower.includes('daily limit') ||
        lower.includes('quota exceeded')) {
        return 'QUOTA_EXHAUSTED';
    }

    // Check for model capacity issues (temporary, retry quickly)
    if (lower.includes('model_capacity_exhausted') ||
        lower.includes('capacity_exhausted') ||
        lower.includes('model is currently overloaded') ||
        lower.includes('service temporarily unavailable')) {
        return 'MODEL_CAPACITY_EXHAUSTED';
    }`,
`    // Check for model capacity issues (temporary, retry quickly)
    // Prioritized over QUOTA_EXHAUSTED because Google returns:
    // "RESOURCE_EXHAUSTED: You have exhausted your capacity on gemini-3..."
    if (lower.includes('model_capacity_exhausted') ||
        lower.includes('capacity_exhausted') ||
        lower.includes('exhausted your capacity') ||
        lower.includes('resource has been exhausted') ||
        lower.includes('model is currently overloaded') ||
        lower.includes('service temporarily unavailable')) {
        return 'MODEL_CAPACITY_EXHAUSTED';
    }

    // Check for quota exhaustion (daily/hourly limits)
    if (lower.includes('quota_exhausted') ||
        lower.includes('quotaresetdelay') ||
        lower.includes('quotaresettimestamp') ||
        lower.includes('resource_exhausted') ||
        lower.includes('daily limit') ||
        lower.includes('quota exceeded')) {
        return 'QUOTA_EXHAUSTED';
    }`);
patch('src/account-manager/index.js', "import { ACCOUNT_CONFIG_PATH } from '../constants.js';", "import { AccountAffinity } from '../account_affinity.mjs';\nimport { ACCOUNT_CONFIG_PATH } from '../constants.js';");
patch('src/account-manager/index.js', '    #accounts = [];', '    #affinity = null;\n    #accounts = [];');
patch('src/account-manager/index.js', `        const result = this.#strategy.selectAccount(this.#accounts, modelId, {
            currentIndex: this.#currentIndex,
            onSave: () => this.saveToDisk(),
            ...options
        });`, `        const choose = () => this.#strategy.selectAccount(this.#accounts, modelId, {
            currentIndex: this.#currentIndex,
            onSave: () => this.saveToDisk(),
            ...options
        });
        if (options.sessionId && !this.#affinity) this.#affinity = new AccountAffinity();
        const result = options.sessionId
            ? this.#affinity.select(options.sessionId, this.#accounts, modelId, this.#strategy, choose, options.attempt)
            : choose();`);
mkdirSync(target, { recursive: false });
cpSync(source, target, { recursive: true });
for (const [path, text] of edits) writeFileSync(join(target, path), text);
cpSync(join(dirname(fileURLToPath(import.meta.url)), '../orchestra/account_affinity.mjs'), join(target, 'src/account_affinity.mjs'));
console.log(`Built affinity proxy: ${target}`);
