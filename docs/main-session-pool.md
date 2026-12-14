# Native Model Pool for the Current Main Session

## Entry and Enabling

The current CC continues as the frontend responsible for message display, permissions, business tools and session history; Orchestra acts as its existing Messages endpoint and selects the Super pool. It does not start another main session that the user must operate, and does not copy subtask results into the frontend.

First install the [CliWeave](https://github.com/zhouguuyuan/cliweave) native plugin (Python 3.11+; you can install its wheel or Orchestra's `native` extra). Connection, authentication, process cleanup and the model bridge have a single implementation in CliWeave; Orchestra keeps the pool policy, cost gate and server-side tool adaptation. Without the plugin the ordinary HTTP gateway still runs, and explicitly enabling the native bridge returns an actionable install error.

Enable it explicitly in the instance candidate configuration's `settings` and release it with `orchestra publish`:

```yaml
settings:
  native_claude_bridge: true
```

The pool order still has only one source of truth: `model_pools.agentos-superior`. The `claude-official` target stays `provider: null`; it connects to the official service through the unmodified local Claude Code and does not become an HTTP provider holding subscription tokens. Turning the switch off and publishing rolls back to the original native CLI/API separation. When not enabled, old configuration behavior is unchanged.

Once enabled, `orchestra super` lets the interactive CC connect to the full `agentos-superior` gateway entry, rather than the first entry of the exec pool. A CC that is already connected to the same instance and requests this pool does not need to reopen its terminal; after a service upgrade, later requests consume the new path. It cannot change sessions that connect to another endpoint or pin another model entry, nor migrate hidden state in the middle of a model inference that is already generating.

## Reply and Tool Path

1. The current CC's Messages request enters the gateway.
2. After the official target is selected, the gateway starts the official CLI in a private temporary directory. Authentication, refresh and model requests stay in the CLI; native credentials are neither read nor copied, and HOME, login, managed policies and nesting protection are not changed.
3. The CLI's partial `stream-json` text events are converted into SSE on the same HTTP connection, so the frontend displays them incrementally instead of waiting for completion and pasting `result`.
4. The CLI owns only the explicitly declared MCP relay tools and has no built-in business tools. Each call is returned to the gateway through a private Unix socket and then to the current CC under the original name and a new `tool_use_id`. Tool input is validated against the caller's JSON Schema.
5. The current CC runs its own permission flow and tools, and sends the `tool_result` back. The gateway uniquely matches it by session and the full set of pending IDs and wakes the original MCP call. The continuation identity prefers an explicit session header or `metadata.user_id`, and falls back to the first user message when absent. An HTTP successor may update the tool catalog. When Claude's active `ToolSearch` returns `tool_reference`, the gateway allows adding the client tools those references point to, and lets the same Claude target continue reasoning from the completed calls and results. Existing tool definitions stay consistent, and an unrelated change returns `tool_catalog_changed`. Tool execution is still approved by the frontend.
6. Completion is decided jointly by the native CLI's valid success terminal state and its exit code; HTTP 200, a started process or the text itself does not count as success. Cancellation, disconnect, timeout and service shutdown reclaim this run's own process group, pending calls and temporary directory.

Allowing only relay tools does not mean business tools are approved: the internal MCP callback performs no file, shell or network business operation; real authorization remains in the current CC. A native denial cannot be bypassed by switching targets.

## Quota Failover and No Replay

When the official CLI explicitly returns a rate limit or quota denial and the current model turn has not yet produced text or tools, the gateway cools down that target and continues through the canonical pool. Tools the caller has already run and their results are handed to the successor as history. When an existing CC connects through an HTTP backend, fully paired external tool history can also be imported. When no reset time is given, the cooldown is 60 seconds. Consecutive HTTP successors keep using the ordered routing, usage and pay-as-you-go gates.

Ordinary tool results keep returning to the active process by session and full ID set. After a native process expires or exits because of a gateway restart, if the last batch of Claude tool calls in the history is completely paired with returned results and no active process holds those calls, the gateway can start a text reply from this history. When Claude is explicitly rate-limited, a configured Plan HTTP target that passes admission checks can complete the reply. The recovery turn disables tools, and the next user message restores normal tool selection. Images in old tool results are replaced by text placeholders, and the original images are kept in the frontend history.

Authentication failures, permission denials, timeouts, protocol corruption, unknown start states, and errors after text or tools have been handed out are not replayed across targets. Errors are kept as HTTP errors or SSE error, and no success terminal state is added.

## Current Boundaries

- What is imported the first time is a JSON representation of the caller's complete ordered history, and the text system prompt is passed as the CLI system instruction; this is not a byte-for-byte passthrough of native Messages, and it does not migrate hidden model state or internal caches.
- Native tools are mapped by MCP name, and tool calls and results return to the original frontend. Caller-extended result blocks (such as `tool_reference`) are handed in full to the internal CLI as JSON text, without pretending they are a CLI-native extension protocol.
- The first version explicitly reports `unsupported_native_content` for direct image, document and audio/video history, and does not treat base64 as text and then claim visual success. The system instruction must be text.
- While a native tool round is paused, the gateway cannot be restarted to keep that child process alive; upgrades should happen after the current request ends. A switch not proven by a server-side terminal state stays unverified.
- The client displays the model under the original pool alias, which cannot be taken as served-model proof. The response's `x-gateway-provider`, `x-gateway-model` and the service log's `native_bridge_selected` are used to check the actual path; the actual model comes only from native events and is unknown if not returned.

## `/btw` and Read-Only Side Questions

A side question can copy the main session's history but cannot consume the main session's pending calls. When the client has no tool access (an empty tool catalog or `tool_choice: none`), the last group of tool calls and results in the history is completely paired, and an independent user question has been added at the end, the gateway runs it as a new read-only inference rather than as a tool continuation of the main task. Whether the main session is reasoning or waiting for a tool does not affect this isolation; a side question succeeding, being cancelled or failing also cannot clear the main session's pending state, wake the original MCP call or release the main session's lock.

A request with only a `tool_result` and no new question must still match the original active session; a lost native call cannot be restarted through the read-only mode. The side-question history and the main task both keep their original order, with no executed tool deleted and no business tool replayed.

## Fault Location and Upgrades

- A catalog addition referenced by ToolSearch continues from the completed result on the same target; an I/O, content-format or timeout exception while rebuilding the CLI returns `502 native_continuation_failed`, cleans up the old and new sessions, and neither replays tools nor switches targets. Cancellation keeps cancellation semantics.
- Code is released with a new package version; do not overwrite a wheel of the same version and judge the update successful merely because the installer says "already installed". First verify the release wheel in an isolated environment, then upgrade the existing tool environment; `orchestra deploy --restart` must still pass the active-session check. On failure, the original package is kept for code rollback, and accounts, configuration and ledger are not overwritten.
- The official CLI's structured errors keep their category: quota/rate limit is `429 rate_limit`, authentication is `401 authentication_failed`, permission is `403 permission_denied`, billing is `402 billing_error`, overload is `529 overloaded`; only unknown protocol or internal errors are treated as `502`. The log `native_bridge_failed` carries the request ID, target and code, and does not record account content or credentials. The classification does not widen the failover conditions, and nothing is automatically replayed after content or tools were output.
- If an HTTP successor fails after it has started streaming output, the upstream SSE `error` is kept; when the upstream gave no error frame, an explicit failure frame is added. It is not thrown as an unexplained ASGI stream cut, no success terminal state is added, and the request is not submitted again.
- An invalid or non-finite native usage reading is treated as unknown; it is not turned into a measured zero, and a count-conversion exception must not interrupt a valid reply.
- `invalid_tool_result` can still mean an incomplete result set, a foreign ID, an expired session or a native process lost to an upgrade. These cases are not "recovered" by restarting the original task. Before upgrading, confirm there is no native child process waiting for a frontend result; code rollback uses the retained previous installation package, restarts only this instance, and changes no accounts, permissions or model pools.

## Targeted Verification

```bash
python -m pytest -o addopts= -q tests/test_claude_bridge.py tests/test_claude_tool_relay.py tests/test_native_messages.py
python -m pytest -o addopts= -q tests/test_claude_tool_search_continuation.py tests/test_claude_tool_recovery.py
python -m pytest -o addopts= -q tests/test_native_continuation_recovery.py tests/test_native_concurrency.py tests/test_request_disconnect.py
python -m pytest -o addopts= -q tests/test_native_usage_validation.py tests/test_stream_response_close.py tests/test_invalid_native_usage.py
python -m pytest -o addopts= -q tests/test_config_safety_boundaries.py tests/test_transient_payg_safety.py tests/test_payg_limits.py
```

The synthetic tests cover streamed text, the same frontend tool round trip, passing the full history to an HTTP successor, an explicit rate limit on the first target, cooldown, no replay on permission/authentication/mid-stream failure, and cleanup after disconnect. A synthetic CLI does not prove a real subscription or all frontend features; real acceptance must also use a logged-in native CLI, complete a tool round trip through the actual HTTP/SSE entry, and label real-model evidence and controlled fault-injection evidence separately.

## References and Choices

The existing `NativeMessages` tool continuation, session mutual exclusion and HTTP routing are reused, and the unmodified official CLI is kept. The official [programmatic CLI stream](https://code.claude.com/docs/en/headless) and the stdio/Unix-socket relay of [MCP](https://modelcontextprotocol.io/specification/2025-06-18/basic) are adopted, without introducing another OAuth or a full Agent SDK dependency.

[Claude Code model configuration](https://code.claude.com/docs/en/model-config) states that `fallbackModel` does not handle billing/rate-limit, so it cannot replace this pool. The research also located [MendCode's event adaptation](https://github.com/MendCode/MendCode/blob/19f33d8c4f7569b423076b2133c10318e9664a60/packages/engine-claude/src/protocol.ts); it is only a link for event shapes and its source was not copied. Third-party wrappers that skip permissions were not adopted.
