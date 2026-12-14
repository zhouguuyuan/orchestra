# Native Messages Concurrency and Tool Continuation

The full-pool `/v1/messages` endpoint allows independent requests under the same `metadata.user_id`, session header or history prefix to run in parallel. Clients do not need to generate a new session header to get around mutual exclusion, and do not need to raise their 409 retry count.

## Usage

- Independent tasks: send the full message history as usual; each new request creates its own execution session.
- Tool continuation: send back that reply's assistant content together with the `tool_result` for the original `tool_use.id`. Keep the original model alias and session identity; do not mix tool results from different tasks in one request.
- Streaming calls: once the `tool_use` terminal state arrives you can continue immediately, without waiting for the old HTTP stream to finish cleaning up.

The gateway's routing-sticky identity no longer doubles as the execution mutual-exclusion key. Active executions are managed by an independent key, and a tool result only matches the unique set of pending IDs under the same identity; an unknown, duplicate or ambiguous ID returns `400 invalid_tool_result` and neither starts a new task nor replays an old one. The same actual execution is still protected by a lock, so duplicate in-flight tool continuations cannot write to the same ACP process in parallel. HTTP successors also keep their own tool branches and targets, and are not re-selected back to SeatMux because of concurrency.

This means **no artificial limit on the number of independent executions**; it is not a promise of unlimited physical resources or vendor quota. Existing timeouts, cancellation, account policies, real resource limits and native tool permissions stay in force.

An HTTP disconnect before the response starts also cancels and waits for this execution to be reclaimed, without affecting other requests; internally it is recorded as `499 client_disconnected` and is not automatically redispatched. When an idle session expires, its mapping is removed synchronously, so a continuation cannot be accepted after asynchronous cleanup has already been queued; a session that is being continued is not terminated by an old timer. Close operations share the same cleanup task, keep the cancellation signal and wait for the process and reader tasks to finish.

## Offline Regression

Use the interpreter with development dependencies installed and run from the repository root:

```bash
python -m pytest -o addopts='' -q tests/test_native_concurrency.py tests/test_native_messages.py tests/test_request_disconnect.py
```

The regression uses synthetic SeatMux processes and does not contact any vendor. It covers three same-identity processes alive at once, out-of-order tool returns, rejection of a wrong identity, JSON/SSE, HTTP successors and immediate continuation from a streaming terminal state. The round's lock is released before the streaming handoff; closing the old stream must not release or delete a next round that has already started.

## Release and Rollback

A source fix is not the same as the old installation being live. The old `llm_gateway` installation selectively consumes the `native_messages.py` diff; it does not automatically upgrade the whole Orchestra package, the model pools or the permission configuration. It must complete that installation's existing staging acceptance, isolated real-world testing and promotion. If the old installation is also missing existing fixes for served_model passthrough, task-timeout process-group reclamation or retired-environment-path compatibility, first add those exact diffs and pass the gates again; do not rewrite an existing failure as a pass. Rollback only restores the corresponding files backed up before this release and makes them take effect through the original release process; if later changes exist, integrate them first and do not overwrite other people's work.
