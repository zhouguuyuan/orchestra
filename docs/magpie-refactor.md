# Gateway core inspired by magpie

Orchestra adapts foundational concepts from [`yetone/magpie`](https://github.com/yetone/magpie), a local LLM gateway written in Go. This document records adopted boundaries, intentionally omitted features and verification paths.

## Separate account, credentials, protocol and routing

The original `ProviderSpec` coupled four identities:

| Identity | Original representation | magpie concept |
| --- | --- | --- |
| Vendor account/quota | `provider` + `quota_key` | Account |
| Credentials | `api_key_env` | Key |
| Protocol endpoint | One `adapter` per provider | Per-protocol provider endpoints |
| Routing unit | `(provider, model)` | Account × key × model × inbound/outbound protocol candidate |

One cliproxy account consequently required `cliproxy_codex` and `cliproxy_codex_anthropic`, with separate quota ledgers, while protocol-mismatch checks excluded each from the other entry. The new candidate/group/rest/IR boundaries separate these concerns.

## Layers

```text
orchestra/core/          Pure logic; no FastAPI/httpx/ledger imports
├── ir.py                Part / Message / Tool / Request / Event / Usage / Result / Collector
├── protocols/
│   ├── base.py          Codec contract and SSE helpers
│   ├── anthropic.py     Anthropic Messages <-> IR, including streaming
│   └── openai.py        OpenAI Chat Completions <-> IR, including streaming
├── candidates.py        Native endpoint or explicitly translated request eligibility
├── groups.py            Ordered, nestable groups: order / smart
├── rest.py              Failure deadline, reason and scope
├── sessions.py          Native headers > metadata.user_id > stable-prefix hash
├── tools.py             Pairing repair and reversible tool-ID encoding
├── usage.py             Sole IR Usage <-> ledger Usage conversion boundary
├── fidelity.py          Report unrepresentable cross-protocol fields
├── middleware.py        Fail-open IR rewriting hooks
└── stream.py            SSE framing and realtime cross-protocol translation
```

- **Same protocol**, including declared native `protocols` entries: preserve original bytes without constructing IR.
- **Cross protocol:** inbound codec → IR → outbound codec. `StreamTranslator` emits frames per event without whole-response buffering.
- **Routing:** `Decision` adds `protocol`/`base_url`; exact-protocol candidates precede translated routes within a tier.

## Retained contracts

Existing regressions cover HTTP entry paths/shapes `/v1/messages`, `/v1/chat/completions`, `/v1/models` and `/admin/*`; `x-gateway-request-id/provider/model/reason` headers; quota ledgers, official readings, CPA/cliproxy, pools, lifecycle, spending gates and notifications; and existing `providers/model_aliases/pool/control/settings` YAML fields.

All added fields are optional. Translation stays disabled by default. The original refactor retained its then-current retry budget `min(8, max(max_attempts, candidate_count))`, rescue and authentication-failure precedence. Later [failover recovery](failover-state-machine.md) supersedes the eight-route truncation; use that document for current round behavior.

## Configuration

### One account, multiple native protocols

```yaml
providers:
  deepseek:
    adapter: openai_compatible
    base_url: https://api.deepseek.com
    api_key_env: DEEPSEEK_API_KEY
    cache_domain: deepseek
    protocols:
      anthropic: https://api.deepseek.com/anthropic
    models: {deepseek-flash: {capabilities: [tool_calling]}}
```

One provider/key/ledger serves Anthropic directly at `https://api.deepseek.com/anthropic/v1/messages`, bypassing IR.

### Explicit cross-protocol translation

```yaml
providers:
  openai_only:
    adapter: openai_compatible
    base_url: https://api.example.com
    api_key_env: EXAMPLE_KEY
    cache_domain: example
    translate: true
    models: {some-model: {}}
```

Anthropic clients may use this OpenAI Chat upstream through IR. Translated routes remain behind exact-protocol candidates within their tier and become eligible only when those exact candidates are unavailable.

### Routing groups

```yaml
groups:
  inner:
    members: [b/m, c/n]
    routing: order
  claude-anywhere:
    members: [a/m, group/inner, d/deepseek]
    routing: order
```

`order` follows member order, retaining admission/quota/breaker checks for every route. `smart` uses existing alias scoring. Loading rejects unknown members, cycles, alias-name collisions and unsupported policies.

### Middleware

```yaml
middleware:
  - max_tokens_floor
```

Version 1 includes `max_tokens_floor`, a minimum answer budget for reasoning-model streams. Hook failures disable only the hook, not the request.

**Middleware operates on translated IR paths only.** Native passthrough preserves bytes without constructing IR. Use provider outbound headers/adapter configuration to affect native routes.

## Consolidating split protocol routes

```yaml
# Before: two routes and ledgers for one account
providers:
  deepseek:            {adapter: openai_compatible, base_url: https://api.deepseek.com, ...}
  deepseek_anthropic:  {adapter: anthropic,         base_url: https://api.deepseek.com/anthropic, ...}

# After: one provider with two native entries
providers:
  deepseek:
    adapter: openai_compatible
    base_url: https://api.deepseek.com
    protocols: {anthropic: https://api.deepseek.com/anthropic}
```

These abbreviated before/after sketches are alternatives, not a complete combined configuration. Replace alias member `deepseek_anthropic/deepseek-flash` with `deepseek/deepseek-flash`.

Ledger keys change when routes merge. Without explicit ledger migration, usage begins under the new key; historical usage is not automatically transferred. Preserve a consistent backup and follow the existing migration procedure rather than treating this configuration example as authorization to modify a live ledger.

## Verification

Run at most three files per batch:

```bash
.venv/bin/python -m pytest tests/test_codec_anthropic.py tests/test_codec_openai.py tests/test_core_translation.py -q
.venv/bin/python -m pytest tests/test_core_usage.py tests/test_core_tools.py tests/test_groups.py -q
.venv/bin/python -m pytest tests/test_gateway_translation.py -q
.venv/bin/python -m pytest tests/test_router.py tests/test_config.py tests/test_gateway_e2e.py -q
.venv/bin/python -m pytest tests/test_quota.py -q

# Validate your explicit configuration without starting a service.
.venv/bin/python -m orchestra.cli check --config /path/to/providers.yaml
```

Translation tests use mock upstreams to verify an Anthropic-client/OpenAI-upstream round trip; they do not establish live model eligibility.

## Intentionally omitted from this refactor

- `rotate/usage/pace/weight/drain/cheapest/fastest` group policies; groups support `order/smart`.
- Full Rest accounting such as sinks, guessed delays, window renewal and manual Unrest. Existing Breaker owns cooldown; only deadline/scope semantics were adopted.
- magpie’s JS middleware/plugin accounts/MCP runtime and GUI/TUI.
- Responses/Gemini codecs: IR translation supports Anthropic Messages and OpenAI Chat. Later native Responses passthrough is described in [Native channels](native-channels.md).
- Cross-protocol preservation of unrepresentable vendor semantics such as cache-control breakpoints, sealed thinking and reasoning_content. Fidelity reports losses; same-protocol bytes remain intact.

## Rollback

Omitting optional `translate/protocols/groups/middleware` restores the corresponding pre-refactor route/forwarding behavior. A complete source rollback must restore the engine’s matching integration changes, not remove imports blindly. The original integration touched candidates, sessions, middleware and stream boundaries; preserve unrelated later work and follow the established release process.
