# Request-attempt records

`GET /admin/requests` reads persisted `request_attempts`, one row per upstream attempt. Failover attempts share a gateway-generated `request_id` while retaining each actual provider, model and status. The endpoint uses the existing admin surface without changing authentication, routing or quota settlement.

## Optional correlation headers

Ordinary requests remain independent when these headers are absent; no platform installation is required.

| Header | Meaning |
| --- | --- |
| `x-agentos-project-id` | Registered project identity |
| `x-agentos-mission-id` | Mission identity |
| `x-agentos-task-id` | Task identity |
| `x-agentos-run-id` | Fresh execution identity |
| `x-agentos-role` | Caller-declared execution role |

These values correlate records; they grant no permission, establish no served model and do not select routes. They are not forwarded upstream. Actual provider/model come from the selected target. The gateway owns `x-gateway-request-id`, ignoring client overrides. `x-session-id` still controls affinity and is not a Run identity.

## Query

| Parameter | Required | Meaning |
| --- | --- | --- |
| `project_id` | No | Exact legacy project ID |
| `run_id` | No | Exact Run ID |
| `task_id` | No | Exact Task ID |
| `limit` | No | Default `100`, range `1..1000` |

Filters accept `[A-Za-z0-9_.:-]`, length `1..128`, through parameterized SQL. Limit must be a decimal integer. Invalid input returns HTTP 400; unmatched valid filters return an empty array. Results sort by descending `ts`, then descending row `id`.

Illustrative schema, not an actual request receipt:

```json
{
  "requests": [{
    "id": "attempt-id",
    "request_id": "gateway-generated-uuid4-hex",
    "project_id": "example-project",
    "mission_id": null,
    "task_id": null,
    "run_id": "example-run",
    "role": "worker",
    "ts": 1793625239.067765,
    "payload": {
      "request_id": "gateway-generated-uuid4-hex",
      "provider": "example-plan",
      "model": "example-model",
      "status": 200,
      "error_class": "ok",
      "usage": {"input_tokens": 3, "output_tokens": 2, "cache_read_tokens": 0, "cache_write_tokens": 0},
      "usage_known": true,
      "amount": 5.0,
      "session_id": "example-session",
      "alias": "example-alias",
      "reason": "plan",
      "project_id": "example-project",
      "run_id": "example-run",
      "role": "worker",
      "ts": 1793625239.067765
    }
  }]
}
```

`payload.usage=null` and `usage_known=false` mean no complete upstream usage, not zero consumption. Existing settlement remains authoritative. `amount` is the configured quota meter, not a cash bill or proof of actual cost. Missing attribution stays null. Failed persistence logs a warning with request ID rather than fabricating records or interrupting valid model responses.

## Use the selected instance

```bash
BASE=$(orchestra url)
curl --noproxy '*' -sS --get "$BASE/admin/requests" \
  --data-urlencode project_id=example-project \
  --data-urlencode run_id=actual-run-id \
  --data-urlencode limit=100
```

The running process must load a version implementing this endpoint. Source updates, isolated tests and production activation are separate states. Do not restart an existing service merely to read records, or substitute old health entries for missing attempt records.

From the source root, using an environment with existing development dependencies:

```bash
python -m pytest -q tests/test_agentos_correlation.py tests/test_request_records.py
```

The historical platform-host integration lived in a separate platform tree and is not a current repository test command. Keep local test batches to at most three files and respect current resource limits.
