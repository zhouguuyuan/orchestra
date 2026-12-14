# Native Google protocol matrix

This zero-credential matrix checks protocol shape and failure semantics through the pinned official CPA binary: Anthropic `/v1/messages` becomes CloudCode `/v1internal:generateContent` or `/v1internal:streamGenerateContent?alt=sse`, then returns as Anthropic output. It uses a literal-loopback fake upstream under Landlock. Passing establishes neither real Google signatures nor live account availability.

## Pinned inputs and execution

| Input | Value |
| --- | --- |
| CLIProxyAPI | `v8.0.57`, tag commit `c2f402b45643f0740d70b9010fd7d8d0aab7ef65` |
| Binary | `staging/cliproxyapi-official-v8.0.57-XQuw0c4S/binary/cli-proxy-api` |
| SHA256 | `047e384525c93abe1c98cdf3769ed5b720f621030f9777254c2985c11904c985` |
| Isolation | Runtime directories `0700`, configuration `0600`, literal `127.0.0.1`, Landlock TCP connect restricted to the mock port |
| Credentials | Synthetic `fake-` values only; no real tokens, projects or accounts |

The binary is an explicitly supplied, independently reviewed staging input, not bundled account state. Missing inputs or failed prerequisites are errors, not permission to download alternatives or weaken isolation.

From the repository root, with that input present:

```bash
python -B -m pytest -o addopts= -q tests/test_cpa_native_matrix.py

# Direct execution also writes evidence on failure and exits nonzero.
python -B staging/cpa_native_matrix.py \
  --timeout 5 --output /tmp/cpa-native-matrix.json
```

The actual matrix executes the pinned binary, without skipping or mocking it. Pytest evidence goes into `tmp_path`; pure negative controls call existing public functions only. See [the isolated CPA runner](cliproxyapi.md) for shared binary verification, environment and cleanup boundaries.

To check only SSE consumption without CPA, CLI, Landlock or network:

```bash
python -B -m pytest -o addopts= -q tests/test_cpa_native_matrix_sse.py
```

This offline test feeds synthetic streams through real `post_messages`/`case_text_sse`, with substitute stack and other cases to check aggregation, exit codes and JSON persistence. It is not acceptance of the ten-case real-binary matrix.

## Ten required cases

1. `native_google_to_anthropic_nonstream`: visible text, `stop_reason`, upstream `project`, `requestType=agent`, `userAgent=antigravity`.
2. `native_google_to_anthropic_sse`: text, `end_turn`, `message_stop`, `alt=sse`, positive complete usage, no explicit error or truncation. `event: error`, `type: error` and non-null `error` cannot be canceled by text/termination.
3. `two_tool_use_and_tool_result_roundtrip`: two tools retain matching IDs, names, arguments and results, with two upstream `functionCall` and `functionResponse` records.
4. `thinking_signature_history_replay`: historical thinking reaches upstream as `thought=true` with the same **synthetic** `thoughtSignature`.
5. `two_isolated_prefixes`: separate project/token identities never cross prefixes.
6. `wrong_prefix_rejected_without_upstream`: local HTTP 400 without additional upstream `generateContent` calls.
7. `upstream_401_not_success`: preserve upstream authentication failure.
8. `upstream_429_not_success`: preserve upstream quota failure.
9. `upstream_500_not_success`: preserve upstream server failure.
10. `truncated_sse_not_success`: explicit error and no `message_stop`; premature EOF is not clean success.

Pure-function controls reject missing/empty/failed required cases even if extra cases pass. SSE parsing preserves `saw_message_stop=False` when absent, does not turn thinking into visible text, and reports explicit errors as `saw_error=True`.

## Usage and signature contracts

Historical first-run non-streaming evidence had `usage=null`. Source inspection located a missing `response.usageMetadata` in the **fake upstream**, not a CPA failure to return usage. The executor unwraps `response`; `internal/translator/gemini/claude/gemini_claude_response.go` reads flat `usageMetadata` and removes usage when both token counts are zero and metadata is absent.

The fake upstream now supplies explicit synthetic metadata. Both transport modes require positive input/output counts. SSE merges cumulative fields: an output-only final update preserves initial input tokens; repeated cumulative values replace rather than add. Missing values are not fabricated. These are translation/accounting checks, not Google billing or quota measurements.

The synthetic signature is a protobuf field-2 → field-1 envelope accepted by the source shape validator. Its payload is neither Google-issued nor cryptographically verified. Evidence must never describe this as real Google signature validation.

## Failures and cleanup

Read `error`, failed-case `detail` and `cpa_log_tail`. A nonzero exit remains failure, even when earlier cases passed. A cleanup exception sets overall `ok=false` and preserves per-case results; do not automatically replay the matrix.

Stop on SHA mismatch. Do not replace/downgrade the binary or bypass `verify_binary`. Landlock/loopback failures must not be repaired by permitting arbitrary networks or real upstreams. Only the pinned binary and local fake upstream participate; this matrix never connects to Google/OAuth.

`native_stack` reclaims its owned CPA process group and still attempts mock/log-reader cleanup if one callback fails. Retain private runtime state whenever cleanup is uncertain; delete it by default only after every callback completes. Descendants that create another session are outside the process-group guarantee. With `--keep-runtime`, confirm no remaining writers before deleting diagnostic state; never leave synthetic auth/kv/catalog under the repository or normal HOME.

Thinking-only output, absent termination, or zero/null usage remain failures to investigate, not reasons to change criteria or invent readings. Live credentials, quota, signatures, settlement and deployment require separately authorized per-leg acceptance.
