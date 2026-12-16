# Native Messages Concurrency and Tool Continuation

The full-pool `/v1/messages` endpoint allows independent requests under the same `metadata.user_id`, session header or history prefix to run in parallel. Clients do not need to generate a new session header to get around mutual exclusion, and do not need to raise their 409 retry count.

## Usage

- Independent tasks: send the full message history as usual; each new request creates its own execution session.
- Tool continuation: send back that reply's assistant content together with the `tool_result` for the original `tool_use.id`. Keep the original model alias and session identity; do not mix tool results from different tasks in one request.
- Streaming calls: once the `tool_use` terminal state arrives you can continue immediately, without waiting for the old HTTP stream to finish cleaning up.

The gateway's routing-sticky identity no longer doubles as the execution mutual-exclusion key. Active executions are managed by an independent key, and a tool result only matches the unique set of pending IDs under the same identity; an unknown, duplicate or ambiguous ID returns `400 invalid_tool_result` and neither starts a new task nor replays an old one. The same actual execution is still protected by a lock, so duplicate in-flight tool continuations cannot write to the same ACP process in parallel. HTTP successors also keep their own tool branches and targets, and are not re-selected back to SeatMux because of concurrency.

This means **no artificial limit on the number of independent executions**; it is not a promise of unlimited physical resources or vendor quota. Existing timeouts, cancellation, account policies, real resource limits and native tool permissions stay in force.

An HTTP disconnect before the response starts cancels and awaits only that execution (`499 client_disconnected`, no automatic redispatch). Only `http.disconnect` signals disconnect. A broken receive wrapper disables monitoring for this request and records diagnostics without cancelling a healthy execution. Expiration removes mappings synchronously; asynchronous cleanup must not remove a replacement session.

## Offline Regression

Use the interpreter with development dependencies installed and run from the repository root:

```bash
python -m pytest -o addopts='' -q tests/test_native_concurrency.py tests/test_native_messages.py tests/test_request_disconnect.py
```

The regression uses synthetic SeatMux processes and does not contact any vendor. It covers three same-identity processes alive at once, out-of-order tool returns, rejection of a wrong identity, JSON/SSE, HTTP successors and immediate continuation from a streaming terminal state. The round's lock is released before the streaming handoff; closing the old stream must not release or delete a next round that has already started.

## Release and Rollback

A source change is not a running upgrade. Follow the [local entry guide](local-entry.md): build and test a new wheel in isolation, upgrade the selected instance’s tool environment and run `orchestra deploy --restart`. Retain the native plugin, accounts, configuration and ledger. Respect active-session checks; even authorized interruptions are instance-scoped and must not replay work. Legacy gateway staging is retired. To roll back, deploy the previous wheel through the same path without overwriting configuration or usage.

`python scripts/verify_btw.py` connects the official CLI to a synthetic loopback backend. It checks that the side question finishes first without disrupting the main process or lock and that the main session is eventually cleared. Handwritten fixtures alone do not establish client compatibility.
