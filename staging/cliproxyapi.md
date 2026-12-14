# Isolated official CPA smoke test

`cliproxyapi.py` runs one SHA-pinned official CPA binary against the existing local mock upstream and checks real chat/messages round trips. No real credentials or external upstreams participate. This bounded smoke test does not establish complete Google/Codex protocol coverage or migration acceptance.

## Fixed inputs

- CLIProxyAPI `v8.0.57`, commit `c2f402b45643f0740d70b9010fd7d8d0aab7ef65`.
- Expected staged binary: `staging/cliproxyapi-official-v8.0.57-XQuw0c4S/binary/cli-proxy-api`.
- SHA256: `047e384525c93abe1c98cdf3769ed5b720f621030f9777254c2985c11904c985`.
- Existing `orchestra.mock_upstream`, supporting OpenAI chat and Anthropic messages with SSE. CPA connects **directly** to its actual loopback port.

Before execution, stream the binary hash in 1 MiB chunks and reject mismatches without exec. Do not substitute arbitrary binaries, configuration or real credentials. The reviewed staging binary is not downloaded or compiled by the smoke command.

## Run

From the repository root, with the reviewed input present:

```bash
python -B staging/cliproxyapi.py smoke --output /tmp/cliproxyapi-smoke.json
python -B -m pytest -o addopts= -q tests/test_cliproxyapi_stage.py
```

Startup/probe/cleanup failures exit nonzero and still persist JSON containing binary verification, ports, Landlock ABI, per-request results and bounded failure log tails. Missing prerequisites remain failures, never silent skips or reduced isolation.

## Isolation boundaries

1. **Private state:** mode-0700 temporary directories for home, XDG, auth, logs, tmp and work; config mode 0600.
2. **Synthetic configuration:** literal loopback endpoints, independent ports excluding `8000/8080/8317`, empty management secret, disabled panel/updates, generated `sk-mock-*` client key and `acct-a` / `sk-fake-mock-upstream` upstream identity. Private auth/kv, forced model prefixes, zero retries, and disabled request/file logs, debug, usage, pprof and plugins.
3. **Allowlisted environment:** preserve only PATH/LANG/LC_*/TZ, rebuild private HOME/XDG/TMPDIR, and do not inherit PGSTORE/GITSTORE/OBJECTSTORE, proxies, CPA plugins or PYTHONPATH. Private cwd avoids automatic repository `.env` loading.
4. **Landlock TCP connect:** query ABI, then use an independent single-threaded Python child to set NO_NEW_PRIVS, create a ruleset allowing only the configured mock TCP port, restrict itself and exec the pinned binary. ABI below 4, syscalls or rule-installation errors fail closed. No root, netns or global firewall changes. This constrains TCP connect, not UDP/DNS or filesystem access. Literal loopback and `--local-model` also disable ordinary external model lookup.
5. **Owned process groups:** mock and CPA use independent sessions. Reclaim whole groups on normal/error exits even after leaders exit; TERM waits five seconds, then KILL if needed and confirm for two seconds. Attempt other owned processes/log readers even if one cleanup fails. Preserve runtime state while writers may remain. Any cleanup failure sets overall `ok=false` and nonzero exit while preserving completed results. Never kill by unrelated port/name; descendants creating another session are outside the guarantee. This is not an OS sandbox.
6. **Bounded I/O:** retain at most 512 KiB per child log while continuing to drain; HTTP bodies ≤2 MiB, SSE lines ≤256 KiB.

## Four required requests

Model: `acct-a/mock-model`, with the correct prefix.

| Request | Required result |
| --- | --- |
| `POST /v1/chat/completions`, non-streaming | HTTP 200, mock text, `finish_reason=stop` |
| `POST /v1/messages`, non-streaming | HTTP 200, mock text, `stop_reason=end_turn` |
| `POST /v1/chat/completions`, SSE | Complete mock text and `data: [DONE]` |
| `POST /v1/messages`, SSE | Complete mock text and `message_stop` |

`GET /v1/models=200` alone is insufficient. Missing termination or a truncated event must fail; neither clients nor relays may manufacture a success ending.

## Historical relay removal

A former SSE compatibility relay inserted a `finish_reason: stop` chunk before `[DONE]`. It was removed on 2026-11-06 because adding a success frame could conceal premature upstream termination. The existing mock now emits its own legitimate finish chunk on its success path; CPA consumes it directly. No second mock service, relay or frame-completion process remains.

Checkable conditions: configured base URL equals the actual existing mock port; only CPA/mock listeners exist; truncated streams without `[DONE]`/`message_stop` fail. A finish_reason chunk alone does not satisfy termination criteria.

## Scope

No production/candidate YAML writes, gateway-script changes, live service operations, account/ledger access or key imports. No external network, downloads or compilation. For a different native protocol slice, see [the synthetic Google matrix](cpa_native_matrix.md); neither test replaces separately approved live-account verification.
