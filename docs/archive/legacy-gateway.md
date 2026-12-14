# Historical gateway guide

This page indexes the gateway's pre-retirement documentation. **It is not the current installation, routing configuration or release procedure.** Use the [current README](../../README.md) and [standalone instance guide](../local-entry.md).

The complete original guide, including dated routing tables, measurements and incident explanations, remains unchanged in [the retirement revision](https://github.com/zhouguuyuan/orchestra/blob/bc39fa89d8212a39b7c2ebef4808ee53771df73a/docs/archive/legacy-gateway.md). This English index replaces duplicated operational instructions rather than presenting old ports, accounts, prices or model availability as current facts.

## What the historical gateway did

The local HTTP gateway combined configured channels behind one endpoint, preserving session affinity, explicit model identity, subscription quota accounting and bounded failover. It later became one module of Orchestra's broader Harness execution, Super/Sub dispatch, authentication and resource scheduling surface.

Orchestra remains an independent MIT project. PraxisMesh integration is optional; SeatMux independently owns its accounts, authentication and quota. CLI discovery, a model list or a model turn ending never establish user-task completion. Skill/prompt delegation requirements do not override native client permissions or prove enforcement across every Harness path.

## Old deployment versus current instances

| Historical assumption | Current reference |
| --- | --- |
| Fixed gateway `127.0.0.1:8000` and client-switching helpers | Read the selected instance through `orchestra url`; no guessed fallback. See [local entry](../local-entry.md). |
| Production config at `config/providers.live.yaml` with staging candidate | Selected standalone instance owns config/ledger and established `orchestra publish` flow. |
| Legacy `stage.sh` accept/verify/promote gate | [Archived release protocol](legacy-staging.md), offline evidence only; live entry point refuses. |
| Old Node proxy/CPA services | Independently owned installations; source development grants no restart/takeover authority. |
| Global client-setting switches | Native clients retain settings/auth/permissions; explicit session/target binding is documented in [native channels](../native-channels.md). |
| Bundled legacy platform gateway | `orchestra-harness` distribution, `orchestra` import/CLI, optional [PraxisMesh adapter](../praxismesh.md). |

The historical mock example used three synthetic upstreams and a seven-request sequence demonstrating Plan affinity, 429 exhaustion, second-Plan selection and PAYG fallback. It established that synthetic flow only, not current account capacity or authorization for paid requests. See current examples in the root README rather than starting archived commands.

## Routing contracts retained in current documentation

- Preserve valid sticky bindings to avoid unnecessary cache misses; compatibility and admission still apply. Affinity does not prove a provider's actual prompt-cache hit.
- Plan selection uses configured priorities/tiers, pacing and quota units. Unknown, stale, busy and explicitly exhausted are distinct states.
- PAYG is paid, not a free substitute. Existing payment mode, hard limits, authorization and settlement remain authoritative, including sticky continuations and thinking-only retries.
- One routing round considers every eligible provider at most once; a short historical fixed attempt budget must not truncate a longer legal chain. Extra rescue rounds are bounded and recheck admission.
- Authentication failures, true exhaustion, model retirement and request-local capacity shedding do not become repeated rescue targets. Fresh remaining quota may distinguish transient capacity from exhaustion, but stale/missing data does not justify optimism.
- Thinking-only responses can use the existing same-provider token-budget mechanism, subject to payment admission. Optional thinking echo inserts protocol placeholders only, never fabricated reasoning.
- Error classification, half-open probes, Retry-After, provider disabling, bounded rescue, last-resort handling and recovery clocks have one current home: [failover state machine](../failover-state-machine.md).

Historical `smart`, `smart-cc`, `gemini-cc`, `opus-cc`, `agentos-superior` and `agentos-subordinate` are configuration/protocol identities, not proof of today's selected model or pool order. Dated GPT/Gemini/Opus/DeepSeek/Go routing tables in the original snapshot must not be copied into live configuration or treated as current prices, availability or deployment approval.

## Protocols and provider setup

The original guide covered Anthropic Messages, OpenAI Chat Completions, Responses, same-protocol passthrough and explicit IR translation. The current contracts are documented in [native channels](../native-channels.md), [IR architecture](../magpie-refactor.md) and [server-side search](../server-search.md).

Provider roots, per-channel proxies, outbound headers, thinking-echo requirements and quota `meter` determine actual behavior. A token window, credit window and dollar meter are not interchangeable. Credential references belong to instance producers; examples must never overwrite live secrets/configuration.

Account pools represent one underlying account quota once. Active slugs sharing trimmed credentials reject duplicate capacity; different keys alone do not prove independent accounts. Account import identifies headers, deduplicates and writes atomically. Legacy localized column aliases remain compatibility data, not interface language.

CPA synchronization treats the owning platform's account inventory as authoritative, preserving explicit disable/model-exclusion and session identity. Derived routing prefixes are metadata, not OAuth credentials. New login adoption, refresh-writer handoff and vault/runtime operations require their own documented ownership and service authorization; source inspection or fake-vault tests do not perform migration.

The [optional legacy affinity proxy](../../scripts/affinity-proxy.md) retains a separate implementation/rollback boundary from Python CPA affinity. Do not merge persistent stores or restart that independent proxy as a side effect of gateway source work.

## Quota, costs and observation

Official quota percentages are observed upstream values, not locally inferred balances. Nonfinite, missing or stale readings stay unknown. Multiple-account maximum remaining quota indicates that at least one observed account has capacity, not total pool balance or the selected account's precise remainder.

Local reserve/settle accounting preserves configured meter units and one settlement per generation. Unknown usage remains `usage=null`/`usage_known=false`, not measured zero. Actual cash cost, reported native cost and estimates are distinct. Multi-window summaries cannot label partially unknown quota healthy.

Headers identify the final routing decision, not the whole attempt chain. Inspect health/recent attempts and [persisted request-attempt records](../../scripts/agentos-integration.md) for per-provider/model/status/error evidence. Caller correlation headers grant no permission and establish no served model.

The dashboard distinguishes preferred, degraded, reselect and unknown bindings; stale/failed health invalidates dependent views while quota reads remain independent. Manual provider controls persist in the ledger. Candidate model/pool edits use the existing producer, validation and revision checks: saving candidates does not hot-apply production configuration.

## Historical evidence and its limits

The original guide records measurements from October–November 2026: synthetic failover, actual selected-channel requests, regional model availability differences, quota-versus-capacity conflicts, stale dashboard state, OAuth refresh transients, account distribution and release-window behavior. Those observations belong to their stated dates, configurations and evidence, not current service health.

In particular:

- A successful model-list request is not successful inference; inference is not business acceptance.
- HTTP 200, process exit zero, a terminal ending, or a successful restart request proves neither correct task artifacts nor the code actually loaded by a running service.
- Subscription allowance, provider-reported usage, local quota meters and cash charges must not be collapsed into one figure.
- Isolated MockTransport, fake services and synthetic native processes test contracts without proving production providers, native permissions or model quality.
- A bounded Chromium component check is not complete desktop/mobile/live-service acceptance.
- Historical socket-based availability observations are not a general zero-downtime or lossless-migration guarantee.

Use targeted current tests, at most three files per local batch, with current resource measurements. Never revive retired accept/promote commands merely because an old guide or receipt mentions them. Preserve actual failures, raw receipts, original exit codes and undelivered work; do not replay started, unknown or denied tasks through another model/account/channel.
