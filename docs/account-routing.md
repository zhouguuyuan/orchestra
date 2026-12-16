# CPA account routing

## Same-Account Concurrency and Quota Direction (2026-11-23, Reservation Removed)

An account is not a single-slot cache. The account-ownership reservation, the `flock` call mutex, the 30-second lock wait, the shared downgrade and the recent-role separation preference have all been removed; super/sub, different sessions and different gateway instances may call the same account at the same time. A request is no longer rejected, queued or moved to another account because the account is in use.

Request path: session identification → existing routing and quota/cost admission → CPA account selection → actual HTTP/SSE → existing budget settlement and stream close.

- **Session stickiness is kept**: a binding uses the entry alias × session; different bindings may point to the same account, which does not mean the account is exclusive. A healthy binding takes priority and does not move because of a role change.
- **Quota direction is kept**: for a new binding or a necessary account change, super or an unspecified role takes the highest available 5% quota tier, and sub takes the lowest available tier; within the same tier, the choice is made by active binding count, last-used time and configuration order. The role comes from `x-agentos-role` (super/superior and sub/subordinate are supported); when it is missing it is inferred from the superior/subordinate alias suffix. Unknown quota stays unknown and is not passed off as full quota.
- **Real limits are kept**: exhausted, disabled, authentication-failed and truly cooling-down accounts still take part in admission and account switching; a short cooldown is still waited out within the request deadline. An upstream 429, genuinely insufficient quota or a cost budget limit cannot be bypassed by "allowing concurrency".
- **A budget reservation is not an account reservation**: the token/cost reservation in `QuotaManager` / `Ledger`, release on cancellation and settlement on SSE close remain in effect.

### Sub account selection on a shared ledger

Codex models sharing a `quota_key` and `cliproxy.group` use one `auth-files` snapshot. Each reads its own `model_quotas` plus account `quota`; active probes are deduplicated by credential. Compare `account_pools` in `GET /admin/quota`. A known unavailable account must not appear as `unknown` for Sub. Before the first byte, a wrapped `last upstream error: unauthorized:` indicates account authentication failure; `no auth available` alone does not. Never replay after output.

Run `python -m pytest -q tests/test_codex_account_gateway.py tests/test_cliproxy_gateway.py tests/test_cpa_live_recovery.py -k 'shared_ledger or wrapped_invalid_refresh or short_server_error'`. For rollback, drain sessions and restore the previous wheel, not accounts, credentials or ledgers. [CPA quota observation](https://github.com/router-for-me/CLIProxyAPI/pull/5211) and [transient unavailability](https://github.com/router-for-me/CLIProxyAPI/issues/6851) are behavioral references; the collector and router remain local.

### Caching Basis and Correction of Responsibility

[Anthropic prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) and [OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching) both reuse the cache by matching prompt prefix. Concurrent calls on the same account do not mean caches overwrite each other. For Anthropic, the first write to a cold cache can be read by later requests once the first response begins; the next call does not have to wait for the whole SSE to end. Extra routing behavior of third-party proxies needs independent measurement and cannot be turned into an account-exclusivity requirement.

Implementing the reservation earlier without verifying the premise that "concurrency necessarily defeats the cache" was a design error. Lock tests, HTTP 200, account separation or an empty error log do not prove any cache benefit. A real cache hit should be verified with the cache-read field in the upstream usage; this round only ran free concurrency and routing regressions and does not claim an improved real cache hit rate.

### Claude Code cache identity for CPA Codex

Only Anthropic-to-Anthropic requests with `cliproxy.discover.provider: codex` forward `X-Claude-Code-Session-Id` and `X-Claude-Code-Agent-Id`. Each accepts 1–128 ASCII letters, digits, dots, underscores or hyphens. Explicit outbound headers win. Manual mappings or a group named `codex` alone do not enable forwarding.

[CPA v8.1.27](https://github.com/router-for-me/CLIProxyAPI/blob/v8.1.27/internal/runtime/executor/helps/claude_code_session.go) keys by model, session and agent; missing IDs fall back to `metadata.user_id` for session and `main` for agent. The headers neither select accounts nor enter the request ledger. Check scope with `python -m pytest -o addopts= -q tests/test_cpa_prompt_cache.py`, then compare cache reads on the same upstream and model. Separate keys do not guarantee hits. Revert the code to restore filtering without resetting ledgers or accounts.

### Usage, Release and Rollback

Clients need no API to acquire, release or reserve an account. The old `settings.account_reservations_path` and `LLM_GATEWAY_ACCOUNT_RESERVATIONS_PATH` are no longer consumed by running code; the old user-level reservation database and lock files are not read, migrated or deleted, and are kept as historical evidence. There is no need to add accounts to lift the local serialization limit.

Local verification entry points (at most three test files per batch):

```bash
.venv/bin/python -m pytest -o addopts='' -q tests/test_account_concurrency.py tests/test_cliproxy_gateway.py tests/test_codex_account_gateway.py
.venv/bin/python -m pytest -o addopts='' -q tests/test_cliproxy_affinity.py tests/test_affinity_scope.py tests/test_stream_response_close.py
```

The concurrency tests use fake credentials and a MockTransport. A barrier proves that two same-account requests enter the upstream at the same time, and that the second request can complete while the first SSE is not closed; they also verify the super/sub quota direction, real-cooldown rejection and that the old reservation files stay unchanged. The tests do not verify real vendor caching.

This round only modified and verified local code; it does not automatically restart production or send real inference. Release requires explicit authorization in the round, then use `./gw.sh restart --gateway-only` and confirm that health, PID, CPA and configuration are unchanged. To roll back, drain requests and restore the matching earlier source; do not roll back by deleting old state or restoring a database/token snapshot. Restoring old source that contains the reservation would reintroduce the wrong limit and is not recommended as a routine option.

### Historical Evidence (Not a Current Guarantee)

On 2026-11-22 the first version introduced `account_occupied` rejection with a 6-hour ownership hard gate; the historical observation window had 401 HTTP 429s, but not every one of them can be attributed to the local reservation. The later "hard lock + preference + timeout sharing" was still built on the wrong premise and has been removed together in this change.

The original log is kept at `tmp/account-reservations/prod-after-restart.log`; `acceptance.json` and `acceptance-v2.json` are marked `SUPERSEDED_INVALID_CACHE_PREMISE` and only record the mechanical tests and operations of that time; they do not represent cache benefit or the current production state. This round's evidence is in `tmp/account-reservations/removal-20261123/progress.json`.

## Decision (2026-11-11)

The gateway owns model routing and, for explicitly configured CPA pools, account routing. Reuse `CpaAccountAffinity`; do not introduce another selector. CPA executes a unique `prefix/model` target. Its runtime must retain zero internal retries and unique account prefixes. A missing prefix must fail, not fall back to an unprefixed pool.

The account observation consumed by selection and the admin view must be the same snapshot. Unknown or stale observations are not full quota. A confirmed exhausted or invalid account cannot retain traffic merely because a session is sticky. Healthy sessions remain sticky; short transient throttles may wait within the request deadline. Confirmed cooldowns are not shortened by that deadline. Never replay a stream after output starts.

### Alternatives rejected

- CPA-native session affinity alone: smaller gateway surface, but the deployed round-robin runtime does not consume the gateway's official account quota observations; reactive failure isolation alone cannot avoid an already-known exhausted credential.
- One provider per account: duplicates model routing and abandons the existing account-affinity implementation.
- Invented auth-index inference header: upstream SDK pinning is not a public HTTP header contract. Use the existing prefix transport instead.

### Data boundary

`UsageRead` retains account windows and metadata, in addition to its backward-compatible coherent aggregate. Configured pools key accounts by their existing opaque prefix. Only configured accounts contribute to pool admission. The admin API exposes opaque IDs, per-window observations, freshness, eligibility and cooldown; never credentials or raw management responses.

Codex runtime prefixes and gateway account maps are derived by the existing materialize/candidate generators. Do not hand-edit generated manifests or live YAML. Legacy runtimes without prefixes remain visibly unmanaged until regenerated; do not pretend to pin accounts.

### Acceptance

1. With A exhausted and B healthy, both new sessions and a session previously bound to A send only `B/model` after refresh; repeated requests do not probe A.
2. Authentication and confirmed long quota cooldowns do not receive one probe per request. Short transient throttling still preserves bounded waiting.
3. A request does not retry the same failed account while an untried account is available. Account failure does not prematurely poison the whole model pool.
4. Account windows remain coherent; unknown, stale, disabled and exhausted states stay distinguishable in the API and UI.
5. Codex and Google use one account-selection implementation and truthful per-account UI. The two Codex protocol legs share observations and bindings.
6. Runtime/candidate generation, bounded unit/integration batches, and a local browser rendering are checked. Production restart and private-runtime regeneration require explicit approval; offline tests are not production acceptance.

### Accepted deviations

- Extend `UsageRead.complete_accounts` to distinguish a fully observed week-only Pro account from a partial/unknown snapshot. CPA's primary/secondary slots are normalized by their declared duration, not position.
- Short transient rate-limit/server failures are the deliberate exception to per-request failed-account exclusion: a bounded wait preserves the existing binding and avoids unnecessary cache loss.
- A newly adopted official login without its runtime prefix is persisted but excluded from `manifest.codex.accounts` until materialize has produced the prefix. `pending_codex_prefixes` reports this honestly; checkpoint never becomes another credential writer.

## Operation

Keep using `staging/cpa_ops.py serve` for checkpoint + materialize and `staging/cpa_ops.py candidate --manifest ... --candidate ... --expected-sha ...` for the matched gateway configuration. Publish through `staging/stage.sh accept`, `verify --cpa-manifest ...`, then `promote`. Regeneration changes the CPA target namespace, so drain/coordinate the two services; never leave a legacy unprefixed gateway pointed at a prefixed runtime. Account quota refresh is read-only; ordinary dashboard polling must not trigger inference probes.

New official logins are backed up by checkpoint but report `pending_codex_prefixes` until the managed materialize/release flow activates their prefixes. This deliberately avoids writing OAuth files from a second process.

Reversal: set `CPA_CODEX_ACCOUNT_ROUTING=0` on the managed CPA service and restart it to regenerate the legacy unprefixed Codex runtime, then restore the matching prior gateway configuration through `stage.sh rollback`. The default is `1`. Never restore an old raw token snapshot: checkpoint preserves the newest refresh tokens. Remove the temporary environment override before retrying the account-routing release; persistent session bindings need not be deleted.

## Verification

Local verification on 2026-11-11 (before production application): 378 Python tests passed in four sequential batches of at most three files; all 63 dashboard Node tests passed. The real FastAPI app was launched on an isolated local port with a fake CPA transport and inspected in Chromium at 1440px and 390px: exhausted A was ineligible, healthy B showed all windows, no JavaScript errors and no mobile page overflow. Screenshots: `/tmp/cpa-account-desktop.png`, `/tmp/cpa-account-mobile.png`; batch evidence: `/tmp/cpa-account-verification.json`.

An additional 101-test runtime/operations/release batch passed after adding the rollback-mode test.

Production application on 2026-11-12, with explicit user approval: the managed CPA runtime and gateway configuration were regenerated through `cpa_ops candidate`, then real per-leg verification passed (`staging/results/verify-20261112-202329.txt`, `RESULT=PASS`) and `stage.sh promote` completed with `/healthz` 200. Production checks recorded in `staging/results/account-routing-deployment-20261112.txt`:

- `smart-cc` via Anthropic and `gpt6` via OpenAI each returned visible `OK` with `x-gateway-account: c-c0d45b02061bfa6e`.
- A repeat `gpt6` request for the same session returned `sticky` on the same account.
- The account pool rendered in the real production dashboard with no JavaScript errors and no horizontal overflow at 390px.

Two earlier apply attempts were rejected and automatically restored the legacy runtime; production configuration was not modified by either. The first used a nonexistent `gpt` verification alias. The second exposed a verification-start race: the isolated probe reached CPA before its model registry was warm, producing Google `unknown provider for model` errors. Pre-warming the registry before verification made the real check pass. The historical promotion receipt `promotion-20261112-202425.txt` carries the `--approved-degraded` label even though its referenced verify result is `PASS`; a later normal promote succeeded, and this note keeps the label from being misread as a failed verification.

One Codex account (`c-8dcd27ff571db6b4`) has no quota observation after the CPA restart. It is displayed as `Quota unknown`, never as full quota; selection prefers the known healthy account. The gateway learns that account's real state on first use or refresh and then isolates it if exhausted.
