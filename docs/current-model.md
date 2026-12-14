# Current Model Display: Interface and Acceptance Conventions

This feature reuses `GET /admin/health` and the dashboard's existing polling. It adds no dependencies, write endpoints or authentication system.

## Data Semantics

- `stats.active`: request attempts still executing in this process. Each row contains `request_id`, `session`, `alias`, `provider`, `model`, `started_at`, `elapsed_s`, `stream`, `phase` and `reason`. `phase` is `requesting` or `streaming`. The provider/model is the call target the gateway actually selected; it is not independent proof of the identity the upstream reports for itself.
- The request phase covers connecting and waiting for the upstream response. A streaming request must stay listed until consumption finishes, fails or is cancelled. A failover leg must not leave the old target behind; concurrent requests are shown separately.
- `stats.recent` stays compatible and is used only for the clearly labelled "recent successful calls". A configured preference, a sticky binding or a completed request must not pose as a running request.
- An empty `active` means no call is currently running. Missing fields, a read failure or an old-version endpoint mean the state is unknown and must not be treated as idle.
- Only routing and lifecycle metadata are shown here. Prompts, message content, credentials and full request bodies are never shown.

## Frontend Behavior

The `/dashboard` page shows the call alias, the actual channel and the model as concise text rows, reusing the existing poll of about 5 seconds. The API additionally provides the request phase and elapsed time for troubleshooting; no charts or rendering framework are built for this display. Idle, read-failure and initial-loading states each have a text status. Recent successful calls must be labelled separately from running calls. Dynamic values are written through DOM `innerText` and never interpreted as HTML.

The page also checks the age of the health snapshot every second. If it has not refreshed successfully for more than 15 seconds, the current call changes to "Running status expired" and shows the time of the last successful read; it no longer calls the old call running. A failed health read shows a failure rather than idle, and a new snapshot replaces it after recovery. Here "Gateway online" only means the most recent health read succeeded; it does not guarantee that every upstream is healthy.

The health endpoint's HTTP status is checked; receiving any JSON no longer counts as "100% healthy". The current model, the most recent successful model and the online status must not depend on the quota endpoint succeeding. A read failure immediately clears the old activity text, and new activity or idle is shown after recovery; a quota failure does not erase these health results. The success or failure of an older health request must never overwrite newer results in these three areas. Dynamic strings must be escaped, and on small screens the table may scroll internally instead of overflowing the whole page.

Focused frontend regression: `node --test tests/test_dashboard_activity.mjs`. It runs the real page script rather than a substitute renderer and covers active/recent, unknown/idle, dynamic-string safety, health HTTP failure and recovery, and quota-error isolation.

## Acceptance and Failure Handling

The focused tests use a temporary config, a temporary ledger and a fake upstream, and consume no production model quota. They must cover concurrency, failover, visibility while a stream is being consumed, cleanup after completion, error, cancellation and explicit close, and on the frontend active/idle/unknown/failure recovery/out-of-order polling/HTML escaping.

An empty SSE response must be recorded as 502 `server_error`, release the freeze and follow the existing retry chain; it must not be recorded as a 200 success. Once a stream has produced output to the client, the answer must not be stitched together by switching channels.

Source changes do not automatically reach a running service. Accept them on an isolated instance first. Production release and restart follow the existing staging process and approval boundaries; do not quietly switch routing or restart production during feature development.

Rollback only reverts this feature's activity records, display and matching tests. It does not restore the false success for empty SSE and does not change the existing model pools, keys or cost boundaries.

## References and Choices

- LiteLLM logging docs: <https://docs.litellm.ai/docs/proxy/logging>
- LiteLLM request-count lifecycle implementation: <https://github.com/BerriAI/litellm/blob/main/litellm/proxy/hooks/parallel_request_limiter.py>

On 2026-11-10 the public material above was read through the local proxy and a GitHub repository search was run. The design borrows the idea of counting at lifecycle start and end; LiteLLM itself is not introduced, because this repository already has routing, a request ledger, a health endpoint and frontend polling. The WebSearch tool returned an API error in that round, and GitHub anonymous code search requires authentication; neither failure was interpreted as "no usable solution exists".
