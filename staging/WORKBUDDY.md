# WorkBuddy integration archive

**Retired.** WorkBuddy providers, matching aliases and its Super fallback were removed from active targets. This page preserves the former integration's evidence and limits; it does not authorize reinstalling, enabling or probing the removed service. Current targets come from the [selected standalone instance](../docs/local-entry.md), not the historical orders below.

The approved removal scope covered WorkBuddy and its corresponding gateway entries, **not** CPA, SeatMux or other retained models. Runtime uninstall and private offline rollback backups require their own confirmed execution evidence; this source archive does not claim those operations completed.

## Reused upstream and protocol

The historical integration reused [workbuddy2api-hub](https://github.com/ardeyouxipianyi/workbuddy2api-hub), MIT, reviewed at `15ec7fc4abd8c3eb9f1d554dace1a3d3b285f035`. Original licensing remained intact. Source inspection and GitHub access were available; an independent search API failed, so that work did not establish the absence of other options.

It reused Orchestra's existing `openai_compatible` adapter with `translate: true`, without a new adapter, CPA dependency or experimental upstream Anthropic interface. Anthropic input passed through IR/codec to OpenAI chat at historical loopback port `8788`. `WORKBUDDY_API_KEY` remained an environment reference; loopback used `proxy: none`.

The tested accounts were in `intl`. Supplying `X-Realm: cn` returned `503 no usable account for realm 'cn'`; omitting that header let the model select egress. Local-service API authentication and upstream-account authorization were separate contracts. A fabricated service key or successful browser authorization could not substitute for a real authenticated request.

## Historical model and pool choices

On 2026-11-09, the catalog identified `hy4-preview-f` as the free `x0.00` variant, supporting tools/images/reasoning with 1,000,000 input and 64,000 output tokens; thinking could not be disabled. `hy4-preview`, `hy4-preview-dev` and `hy4-preview-x` were `x0.29` paid variants, not interchangeable aliases.

The dated pool revision placed Gemini then HY4 in Sub, with no cash fallback. Super retained its existing CPA/Opus legs, then WorkBuddy `deepseek-v4.1-flash-sg`, then official DeepSeek PAYG. A later removal record mentioned `hydrogen4 → cpa-luna`; none of these dated orders describe today's configured pool. Ordered plan selection, sticky healthy sessions, quota/capability/breaker checks and the existing paid-admission rule remained authoritative.

Historical intl measurements returned HY4 chat HTTP 200 in 3.4 seconds with 171 thinking tokens and a tool response with `stop_reason=tool_use`, arguments `{"city":"Paris"}`. Isolated Gateway translation also returned the intended model/provider. Upstream `usage.credit=0.03` was a metering field despite catalog multiplier `x0.00`; this was **not** proof of zero credit consumption. `windows: []` meant no integrated official window data, not unlimited capacity.

Anthropic thinking budgets were not semantically equivalent to OpenAI reasoning; unsigned reasoning was never fabricated into signed Anthropic thinking. Tool arguments could buffer until stream completion.

## Evidence and its limits

Original full notes remain at the [retirement revision](https://github.com/zhouguuyuan/orchestra/blob/bc39fa89d8212a39b7c2ebef4808ee53771df73a/staging/WORKBUDDY.md). Historical local logs below may be private/unavailable in a clean checkout; they are evidence references, not files users must invent:

- `staging/results/workbuddy-candidate-check-20261109.log`: candidate loaded and reported a missing API key. This was **not** availability acceptance.
- `workbuddy-route-check-20261109.log`: real Router plus temporary ledger checked first/second-leg selection, protocol conversion and unchanged unrelated aliases, without upstream HTTP.
- `workbuddy-candidate-tests-20261109.log`: six synthetic candidate/Gateway cases, 0.31 seconds, covering non-streaming, SSE, tools, real model identity, absence of X-Realm and Bearer/path contracts.
- `workbuddy-integration-regression-20261109.log`, `workbuddy-http-regression-20261109.log`, `workbuddy-dashboard-pools-20261109.log`: two serial three-file batches reported 50 and 90 Python cases, plus 21 Node cases. E2E used temporary fake upstreams and MockTransport, not real account quota. These are dated scoped results, not a current whole-repository claim.

The historical gateway review addressed SSE errors before/after first output, truncated/empty streams, actual usage settlement on thinking-only retries, unknown usage, cache accounting, CPA shared deadlines, cancellation reservations, empty HTTP 200/error shape rejection, multimodal/tool-result accounting, ordered paid pools and finite Retry-After parsing. It did not constitute a complete third-party security audit.

One explicitly unresolved legacy risk remained: `antigravity_limits` aggregate remaining quota could misclassify an account quota error as capacity shedding. Changing its short-cooldown/PAYG-blocking behavior required a separate policy decision. The historical installation used `cpa_antigravity`; that did not prove the older format safe, and aggregate capacity could not refute a per-leg 429.

## Historical release records

The 2026-11-09 13:07 record cited `accept-20261109-130537.txt`, `verify-20261109-130707.txt`, `cpa_verify=PASS_WITH_DEGRADED` for actual Codex 503/Opus 429/503 exhaustion, and `cpa_binding=PASS`. A generation budget of 64 initially produced thinking-only HY4 output; raising the isolated per-leg budget to 1024 yielded visible text. The original failure was retained rather than rewritten as a pass.

That record cited backup `providers.live.yaml.bak-20261109-130752`, configuration prefix `ed5cc11a…`, restart/health checks and target-specific requests. The 13:21 order adjustment cited `accept-20261109-131908.txt`, `verify-20261109-132036.txt`, backup `providers.live.yaml.bak-20261109-132116`, prefix `8993052227…`, and Super selecting WorkBuddy after exhausted plan legs without reaching official PAYG. These are historical reports, not acceptance of today's processes or zero-downtime guarantees.

The associated mechanism accepted explicit upstream `429/502/503` degradation while retaining failures; other transport/identity errors stayed fatal. Runtime checkpoint could align a valid config's stale manifest SHA without falsely claiming key rotation. Current contracts are documented once in [cpa_verify.md](cpa_verify.md), [cpa_release.md](cpa_release.md) and [cpa_runtime.md](cpa_runtime.md).

## Retained regression and recovery boundaries

```bash
python -m pytest -o addopts= -q tests/test_workbuddy_candidate.py tests/test_workbuddy_removal.py
```

These retained tests use synthetic candidate copies, temporary ledgers and transport substitutes; they do not enable WorkBuddy or prove runtime uninstall. The [archived release shell](../docs/archive/legacy-stage.sh.txt) is a temporary-fixture input only. The active staging entrypoint rejects execution.

For historical failures, missing keys meant absent service wiring; connection failure meant unavailable service/listener, not an invalid account; 401/403 required distinguishing local API and account auth; missing `hy4-preview-f` required checking actual catalog/realm rather than silently using a paid variant. Thinking-only output remained failure. Aggregate 200 could be another healthy leg, so target-specific identity was essential; disabling production's healthy first leg was not an acceptable test shortcut.

Do not run old installation scripts, restore default panel passwords, switch paid variants or revive `stage.sh promote/rollback`. Historical rollback preserved private backups, unrelated candidate work and evidence. Current source changes preserve that history while leaving operational credentials, services and authorization untouched.
