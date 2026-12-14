# Native web search

Native `WebSearch` requires server-side search capability, not merely a local function named `web_search`. Inspection of installed Claude Code 2.1.322 on 2026-11-10 found typed `web_search_20250305` declarations. Later API versions include `web_search_20260209` and `web_search_20260318`, the latter adding response-inclusion controls for agentic workflows. Admission recognizes typed `web_search_*` names rather than assuming two fixed date versions.

Ordinary `tool_calling` does not imply native search. Renaming a model alias cannot make an incompatible upstream execute it.

## Client MCP integration: historical 2026-11-10 result

The user-level `web-search` MCP was registered through the official CLI using Exa’s anonymous interface, exposing `web_search_exa` without an API key or changes to model pools/production services. The main session consumed actual user configuration and received HTTP 200, isError=false and three source links for the original research query. Local evidence: `staging/results/web-search-client-z4ki8m98/summary.json`.

This established client-side search, not native WebSearch compatibility or success disguised as a diagnostic 400. Compatible model clients should prefer their configured search MCP from the outset, never switch tools to bypass an actual refusal. Existing sessions may require `/mcp` reconnection or a fresh session; historical registration does not establish hot loading into another session’s tool registry.

User configuration owns MCP installation/rollback. Search services requiring keys have a credential boundary; not all public search services require keys. Historical success does not prove a new installation is connected. Timeouts, permission denials and missing terminal evidence remain unknown/failure.

## Native full-pool bridge: historical 2026-12-04 result

The original 400 diagnostic requiring unique tool names and input_schema came from `native_messages.py` validating schema-free server tools as ordinary functions. The repair distinguishes those categories and bridges basic search to registered Exa MCP inside the gateway. It changes no Claude Code binary and does not claim Hydrogen itself implements Anthropic-native search.

The legal end-to-end path is:

**Claude Code WebSearch declaration → SeatMux internal search call → gateway Exa MCP → same model’s completed answer → client consumption of `server_tool_use`/`web_search_tool_result` and actual source URLs.**

A direct successful Exa call cannot substitute for this acceptance path.

### Supported contract

- The full-pool SeatMux path supports `web_search_20250305`, `max_uses` from 1–100 with default 5, either `allowed_domains` or `blocked_domains`, `allowed_callers: ["direct"]` and transport `cache_control`.
- Domain constraints enter the search objective and deterministically filter actual sources, including subdomains/optional paths. Allowed domains need not produce hits; filtered results may be empty.
- `user_location`, dynamic-filtering versions, code execution and unknown parameters explicitly return `unsupported_server_tool`. HTTP successors do not currently provide this bridge. It neither skips Hydrogen nor replays started tasks.
- Read the existing HTTPS `web-search` HTTP MCP endpoint from `~/.claude.json`; send query/objective only, never model authentication headers or conversation history. Local egress uses the configured proxy. No new search key is required.
- MCP contract, network, rate-limit and response-format failures remain search failures with `unavailable` result blocks. Exceeded calls report `max_uses_exceeded`. Return actual titles, URLs and text, never fabricated encrypted content/citations.

Historical isolated verification used installed CLI 2.1.336 and selected `canonical-native:hydrogen4`. The client received five public sources with exit_code=0, subtype=success and no permission denial. Evidence: `tmp/websearch-fix-20261204-2216/native-search-real-2.json`. The first verifier’s omitted-SSE failure remains in `native-search-real.json`/`.log`; it was not rewritten as success. Isolated evidence alone did not establish release-bound configuration/code acceptance.

After user approval, historical `accept-20261204-223247.txt` and `verify-20261204-223624.txt` both passed, followed by same-configuration `promote --native-messages` and gateway-only restart. A real CLI search against the then-production gateway at `http://127.0.0.1:8000` received five sources, client_received_sources=true and no stream errors/permission denials; evidence: `tmp/websearch-fix-20261204-2216/native-search-production.json`. Both CPA process PIDs were unchanged and production/candidate configuration matched byte for byte.

**These are dated deployment records, not the current instance address, current health, bundled evidence or permission to revive retired staging services.** Discover the actual selected instance through its established entry point.

### Reproduction boundaries

Offline contract tests:

```bash
.venv/bin/python -m pytest tests/test_native_messages.py tests/test_server_search_bridge.py tests/test_server_search_capability.py
```

The historical live verifier and release commands were:

```bash
# Requires explicit live model/cost authorization and the intended isolated instance.
.venv/bin/python staging/verify_native_messages.py --search --output tmp/native-search-check.json
# Historical release entries, not instructions to bypass the current release process.
staging/stage.sh verify --native-messages --cpa-manifest staging/cpa-v8.manifest.json
staging/stage.sh promote --native-messages
```

The native-messages release gate requires present, passing, current evidence that the client consumed sources, alongside existing file-tool acceptance. Rollback restores only this task’s backed-up source through the applicable release process, preserving other sessions’ work and failure evidence. Configuration-only rollback cannot undo code changes.

## HTTP gateway paths without the bridge

- Typed `web_search_*` requires an explicitly declared `web_search` capability and existing protocol/other-capability admission.
- If no candidate under the requested alias declares it, return HTTP 400 `unsupported_server_tool` before contacting upstream, with an actionable message.
- An ordinary custom function named `web_search` without a typed server-tool declaration is unaffected.
- Do not change pools, enable paid routes, remove safety policy or rewrite/retry genuine refusals as success.
- **Capability labels require actual upstream support and returned-search evidence.** A label alone produces no search results.

```bash
# No model quota consumed.
.venv/bin/python -m pytest tests/test_server_search_capability.py
```

Temporary configuration and mock upstreams verify zero calls on denial, ordinary-function handling and routing only to capable candidates. This proves the routing contract, not actual public-web availability.

## Failure handling

| Observation | Action |
| --- | --- |
| HTTP 400 `unsupported_server_tool` | Check actual upstream support. Declare capability through existing configuration/acceptance paths only with evidence. Otherwise integrate a supported client search service within existing credential/cost authorization; never silently upgrade roles/models. |
| CLI `can't help with this ... legal/aup` | Preserve message ID and upstream `stop_reason`/`stop_details`. Installed clients use this wording for refusal; wording alone proves neither user-policy violation nor mere incompatibility. Do not bypass genuine refusal. |
| Missing search-service credentials | Prepare integration/verification while leaving credential authorization to the user. Do not demand task forms, signatures or manual hash transfer, and do not claim restored results before obtaining them. |

On 2026-11-10, the observed production configuration had no declared web_search models, and that session lacked BRAVE_API_KEY, EXA_API_KEY and TAVILY_API_KEY. This did not prove the user had no credentials elsewhere. No production/global settings were modified in that investigation.

## References and rollback

See the [official server-side web search documentation](https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool). Read-only inspection of CLI 2.1.322 found `web_search_20250305`, source `web_search_tool`, and refusal wording emitted only for stop_reason=refusal. The binary was unchanged.

Rollback removes only the applicable gateway capability check/tests. Never fabricate results, rewrite genuine refusals, delete original failure evidence or silently alter cost/role boundaries.
