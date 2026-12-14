# Optional account affinity proxy

This legacy optional adapter passes existing gateway session identity to an Antigravity proxy, binding Gemini/Opus requests to Google accounts. Healthy bindings remain stable across unrelated sessions. Model/account cooldowns of at most 120 seconds wait; longer cached rate limits probe the original account once before switching after an actual request failure.

Bindings persist in private local SQLite across proxy restart, without request bodies or raw session IDs. Identity prefers `x-session-id`, then `metadata.user_id` or request-prefix derivation. Without unique IDs, sessions can collide. First enablement cannot reconstruct previously unknown account bindings, and binding alone proves no actual Google prompt-cache hit.

## Explicit service operations

These commands affect the independently installed proxy, **not** ordinary source development. Enable/update/disable may restart it and interrupt in-flight requests; run only with service-change authorization.

```bash
bash scripts/affinity-proxy.sh status
bash scripts/affinity-proxy.sh enable
bash scripts/affinity-proxy.sh update   # Rebuild from installed source; restore previous override on failure
bash scripts/affinity-proxy.sh disable  # Restore original proxy; retain the binding database
```

`enable` builds an independent patched copy from installed antigravity-claude-proxy 2.9.1 and selects it through the user-service override, without replacing the original installation. `update` rebuilds current patches, atomically replaces the override and restarts; startup failure restores the previous directory. Old version directories remain for explicit rollback.

New sessions rank accounts by remaining-quota bucket, active bindings and last use. Existing bindings do not move merely because another account has more quota. A historical five-account observation found 48/38/35/26/18 requests, with three exhausted and two at 93–100% remaining; this motivated the policy, not a current balance or general performance guarantee.

Both gateway Antigravity providers need `x-gateway-session: "{session_id}"`. Use the selected standalone instance's established validation/publication flow; the archived `staging/stage.sh` process is retired and does not authorize deployment.

The builder rejects symlinks in patch files/ancestors before copying, preventing source write-through. On `symbolic link` errors, select reviewed source with no links in the path and no concurrent writers. Never automatically dereference the entire dependency tree. This check is not a filesystem sandbox against malicious concurrent relinking.

Version/anchor mismatch must fail rather than force installation. Review upgraded source/update tests first. For service failures inspect `journalctl --user -u antigravity-claude-proxy.service` and explicitly disable if appropriate. Default state is `~/.local/state/antigravity-affinity/`, not total-quota or cache-hit statistics.

## Verification

```bash
# Offline: temporary synthetic package/SQLite only, no installed proxy-source reads.
node --disable-warning=ExperimentalWarning --test tests/test_affinity_proxy_build.mjs tests/test_account_affinity.mjs tests/test_account_affinity_numeric.mjs
# Actual dependency wiring only with explicitly reviewed ANTIGRAVITY_PROXY_SOURCE; otherwise skips.
node --disable-warning=ExperimentalWarning --test tests/test_proxy_affinity_integration.mjs
python -m pytest -q tests/test_smart_cc_candidate.py
```

Offline tests cover file/ancestor link rejection, normal copies, module-link replacement, existing targets, anchor mismatch, persistence, cooldowns and unknown quota. They do not execute synthetic proxy files or prove actual dependency wiring. The last two commands separately cover handler integration and outgoing session headers; unrun/skipped remains unverified. Actual inference requires its own authorization and acceptance.
