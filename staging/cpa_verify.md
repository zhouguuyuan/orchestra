# Isolated CPA transport verification

`cpa_verify.py` checks every candidate provider/model through an isolated Gateway's public HTTP API. Each target gets a deterministic single-leg alias, so another provider cannot turn a failed leg into a passing aggregate response.

This is a staging transport tool. It does not start services, load real keys, read `settings.env_files` or publish a candidate. The former `stage.sh` release entrypoint is [retired](README.md); references to its receipts describe historical contracts, not current deployment instructions. Use the selected instance's [current publication flow](../docs/local-entry.md) for authorized releases.

## Prepare and run

From the repository root, create a probe configuration:

```bash
python staging/cpa_verify.py config \
  --candidate /path/to/candidate.yaml \
  --output /tmp/cpa-probe.yaml
```

The tool semantically clones all providers/models, aliases and settings. It appends `cpa-probe-<sha256(provider/model)>` aliases, each targeting exactly one `provider/model`. Candidate bytes remain unchanged; output is atomic and mode `0600`. Candidate sources, `providers.live.yaml` and production paths cannot be overwritten. Environment variable names remain references, not resolved key values.

An authorized owner must separately start an isolated Gateway using this exact probe configuration and an independent temporary ledger. The verifier accepts literal loopback HTTP origins only, including `127.0.0.1` and `[::1]`, and rejects historical production ports `8000`, `8080` and `8317`. A health check is not transport acceptance.

Then run:

```bash
python staging/cpa_verify.py run \
  --candidate /path/to/candidate.yaml \
  --base-url http://127.0.0.1:8010 \
  --output /tmp/cpa-verification.json
```

`8010` is an isolated example, not a discovered production address. Use the port actually assigned to the isolated instance. Optional arguments:

- `--cpa-manifest PATH`: bind the public manifest file SHA and its declared identity fields.
- `--control-ledger PATH`: read native production channel controls, synchronize the isolated instance through its management API and verify consumption before requests. An unreadable explicit ledger or failed synchronization is fatal. Disabled cases remain `excluded_by_policy`, `error=provider_disabled`, `ok=false`, without inference or fake PASS. Without this option, all plan legs remain required.
- `--with-paid`: explicitly include non-plan legs. By default they are `excluded_by_policy`, are not required and receive **no requests**. This flag requires the relevant spending authorization; aggregate fallback cannot supply it.

## Required matrix and criteria

Enumerate every provider/model in candidate order, without a first-N limit. Each model gets non-streaming and SSE cases and a fresh `x-session-id`.

| Adapter | Request |
| --- | --- |
| `anthropic` | `POST /v1/messages` |
| `openai`, `openai_compatible` | `POST /v1/chat/completions` |

A passing case requires HTTP 200, exact `x-gateway-provider` and `x-gateway-model` identities, and visible text. Thinking/reasoning alone is insufficient. Anthropic SSE requires `message_stop`; OpenAI SSE requires `data: [DONE]`. Invalid JSON, wrong identity, truncation and missing termination fail.

An SSE `event: error`, `type: error` or non-null `error` field produces `upstream_sse_error`, even when text and a termination frame are present. Never persist its raw body or treat it as an HTTP degradation exemption. SSE frames require their blank-line delimiter; EOF cannot complete a partial event.

Response bytes are bounded at 2 MiB, SSE lines at 256 KiB, and all cases share a default 240-second deadline. Preserve unrun cases as `not_run` failures. `GET /v1/models`, health checks and fallback do not count as passing cases.

Upstream HTTP `429`, `502` and `503` are recorded as degraded quota/capacity failures, preserving actual error readings; the result may be `PASS_WITH_DEGRADED`. This is not a general exemption: HTTP 400/500, identity failures, SSE errors and timeouts remain failures. See [release evidence consumption](cpa_release.md).

## Output and recovery

JSON contains only allowlisted candidate identity, `required`, `excluded_by_policy`, case readings, overall result and optional public manifest identity. A case records target/observed provider and model, protocol, stream flag, status, visible text, termination, `ok` and a stable error code. No raw headers, error bodies or secrets are included. Manifest identity accepts top-level or one nested `binary`/`config`/`runtime` level; it never imports runtime modules.

Exit codes: `0` for an accepted required matrix, `1` for required failures, `2` for usage/candidate-shape errors. Degraded readings remain explicitly degraded, not successful requests.

On failure, confirm that the isolated instance uses the generated probe configuration and correct port. Identity mismatches indicate routing/alias errors; `sse_not_terminated` indicates truncation; `no_visible_text` indicates empty or thinking-only output. Repair the candidate/upstream, regenerate the probe configuration and rerun against the restarted **isolated** instance. Old aggregate receipts cannot replace fresh evidence. Transport success alone does not establish quota, billing, policy or deployment acceptance.

## Offline regression

```bash
python -m pytest -o addopts= -q \
  tests/test_cpa_verify_sse_error.py \
  tests/test_cpa_verify.py \
  tests/test_cpa_release.py
```

These tests use synthetic local files and in-process HTTP/MockTransport substitutes. They check unchanged candidate bytes, response/client closure and redacted failures without real accounts or inference. They do not establish live-channel or business-task acceptance.
