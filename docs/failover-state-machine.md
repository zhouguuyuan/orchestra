# Failover and affinity recovery

Clients keep their existing endpoints, aliases and sessions. Pool order, priority, quota and paid-admission rules remain unchanged; recovery requires no manual pool edits.

## Observe routing state

`/admin/health` exposes `routing_state` on each `sessions` entry:

| State | Meaning | Next action |
| --- | --- | --- |
| `preferred` | Preferred binding, not invalidated by a call failure | Retain healthy affinity; failures enter `reselect` |
| `degraded` | Fallback binding, not invalidated by a call failure | Retain minimum dwell, then periodically inspect all earlier eligible members |
| `reselect` | The bound provider experienced a call failure | Remove dwell protection and select from the start; retain the old binding for provenance only |

For unordered pools, `preferred` means no ordered-fallback marker; it does not promise the highest-scoring candidate. The static `degraded` marker survives failures, so read it alongside `routing_state`. `age_s` and `dwell_age_s` measure binding age, not a failed route’s right to dwell protection.

New sessions and reselection both enforce capability, protocol, manual-disable, lifecycle, quota, spending and breaker-probe admission. No eligible route produces an explanatory error, never a bypass.

## State transitions

1. **Healthy affinity:** reuse the current cache domain without request-level round-robin balancing.
2. **Healthy fallback recovery:** after `recovery_min_dwell_s`, inspect earlier eligible members every `recovery_check_interval_s`. An unsuccessful check does not reset the dwell start.
3. **Provider-scoped call failure:** `Router.on_error` invalidates that provider’s affected bindings for `RETRYABLE` classes, matching breaker scope. Other providers remain unchanged. Request-local `invalid_request` and `empty_text` do not invalidate other sessions. Invalidation itself proves neither exhaustion nor disablement; classification, quota and breakers still decide those states.
4. **Failover:** exclude failed providers within the current round and try other eligible routes. A route does not regain affinity merely because its breaker threshold was not reached. After ordinary Plans are exhausted, an existing session may reselect its own Plan through continuation admission, such as a DRAINING route with 5% remaining that rejects new sessions. This restores neither sticky priority nor eligibility against round exclusions, actual exhaustion, manual disablement or breakers. New sessions cannot enter through this exception.
5. **Round exhausted:** safely retryable transient failures permit bounded rescue rounds after backoff. Clear round exclusions for retryable routes and select from the beginning again. Do not repeatedly hit authentication failures, actual exhaustion or capacity shedding already confirmed within this request.
6. **Still unavailable:** return the actual error after the request retry limit. The last failed binding stays `reselect`; later requests reconsider candidates. Recovered earlier routes need no pool edit, affinity reset or restart.
7. **Recovered route selected:** establish a new binding and dwell start. Subsequent healthy requests regain cache affinity. Success in another session does not revive this session’s invalidated binding.

Retries occur only while switching routes remains safe. Once streaming bytes reach a client, no background provider switch or task replay is allowed.

Transient jitter receives bounded in-request retries; sustained exhaustion waits for an actual reset or later request. Defaults allow one initial round plus `RESCUE_RETRIES=2` rescue rounds, at most one call per provider per round. `max_attempts <= 1` retains single-round failover without rescue. Rounds are no longer truncated to eight routes, preventing long chains from repeatedly exhausting their prefix without reaching a healthy tail.

Inter-route backoff is capped at `retry_backoff_s * 8`, 1.6 seconds by default. Rescue rounds wait 0.5 and 1 second. Breaker cooldowns can still leave later rounds without callable routes; rescue never forces calls through them.

## Verification

From the repository root, run at most three test files per batch:

```bash
.venv/bin/python -m pytest -q tests/test_failover_binding.py tests/test_recovery_schedule.py tests/test_affinity_scope.py
.venv/bin/python -m pytest -q tests/test_failover_rounds.py tests/test_router.py tests/test_model_pools.py
.venv/bin/python -m pytest -q tests/test_gateway_e2e.py tests/test_failover_outage_e2e.py
.venv/bin/python -m pytest -q tests/test_empty_native_stream.py tests/test_cliproxy_gateway.py
```

Coverage includes simultaneous recovery of earlier/later routes after total failure, multisession invalidation, isolation from other sessions’ successes, tail-only recovery and restored dwell, ordinary tier-pool recovery from the beginning, and retry order/bounds. Existing dwell, check-interval, quota, breaker, manual-disable and spending protections must continue passing.

Historical development evidence was stored under `tmp/failover-state-20261119/`, with finite-model source and checks in `model/`. These are local development artifacts, not bundled release prerequisites or current acceptance evidence. The two-route, three-round model checks healthy affinity, no duplicate calls within a round, admission, bounded rounds, invalidation after total failure and deadlock freedom. It abstracts real waiting, readings, concurrency and SSE transport, so model checking does not replace Python regressions.

When those artifacts are available, reproduce in an independent scratch output directory using the official `tla2tools.jar` and Java:

```bash
TLA2TOOLS=/path/to/tla2tools.jar JAVA=/usr/bin/java JAVA_TOOL_OPTIONS=-Xmx512m \
  /path/to/statechart/scripts/statechart \
  "$PWD/tmp/failover-state-20261119/model/Failover.tla" \
  --config "$PWD/tmp/failover-state-20261119/model/Failover.cfg" \
  --view "$PWD/tmp/failover-state-20261119/model/view.mjs" \
  --out /tmp/gateway-failover-recheck
```

## Design and rollback

The original investigation considered [LiteLLM](https://github.com/BerriAI/litellm) and its [fallback/cooldown routing](https://docs.litellm.ai/docs/routing). Exa search hit its service limit and native search lacked model support; neither failure established verification of the external implementation. The selected design extends existing affinity, `Router.on_error` and bounded rescue instead of adding a state-machine dependency or another persistent task store.

That implementation round changed no production configuration and performed no deployment/restart. Rollback should reverse only its failed/routing_state fields, failure invalidation and engine retry-round changes, preserving unrelated uncommitted work. Never reset entire files to HEAD.
