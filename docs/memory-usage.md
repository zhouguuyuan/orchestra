# Gateway memory usage

Native SSE passthrough now merges usage incrementally with the existing frame splitter instead of retaining, copying and scanning the first 8 MiB of each response for settlement. Clients still receive original bytes. Usage arriving after 8 MiB can settle correctly; absent readings remain unknown.

Successful nonstreaming HTTP 200 classification no longer decodes the whole response merely to inspect its first 500 characters. Non-200 classification retains its existing path. Legacy custom adapters overriding `usage_from_stream()` keep bounded 8 MiB compatibility capture by default; implementing `stream_usage_collector()` selects incremental accounting. The default collector reuses `merge_stream_usage()` and vendor counter rules.

These changes neither fully explain the historical production process’s approximately 2 GiB swap usage nor alter running processes. Lower memory after a restart does not establish absence of continued growth.

## Reproduce without external networking

From the repository root, measure CPU, available memory, swap, load and disk first. Run one benchmark/test batch at a time, starting at concurrency one before considering additional load.

```bash
work=$(mktemp -d "$PWD/tmp/gateway-memory.XXXXXX")
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python scripts/bench_stream_memory.py \
  --work-dir "$work" --mib 12 --concurrency 1
```

`work` must be an existing caller-owned directory. The script creates/cleans only its own temporary configuration and ledger there. It reads no production keys, accesses no network and touches no production ledger. The upstream generates chunks and the downstream consumes them without retaining complete responses.

For comparison, `--engine-source /absolute/path/engine.before.py` executes a saved Python snapshot. Use only your own trusted source, never an untrusted download.

JSON output contains forwarded bytes, per-request usage, closed connections, active/reserved state and:

| Field | Interpretation |
| --- | --- |
| `before_kib`, `after_gc_kib`, `sampled_peak_kib` | Available Linux RSS/PSS/Swap/HWM in KiB. Sampling may miss brief peaks; HWM is the process-lifetime high-water mark. |
| `python_traced_peak_bytes` | Traced Python allocations during the run, not total process/native allocation |
| `tracemalloc_overhead_bytes` | Tracker storage overhead, reported separately |
| `duration_s` | Time including tracing and local memory sampling, not production throughput |

Readings alone do not pass acceptance. Verify successful requests, correct usage, all connections closed, `active_calls=0`, `open_reservations=0`, and comparable peak/postcompletion memory at equal workloads. Quota failures and killed runs are not successful measurements.

## Historical comparison: 2026-11-25

Local Python 3.14.4/httpx 0.28.1, in-memory upstream, one approximately 12 MiB response with usage only at the end:

| Metric | Before | After |
| --- | ---: | ---: |
| Received bytes | 12,579,169 | 12,579,169 |
| Peak traced Python allocation | 24.49 MiB | 0.17 MiB |
| Input/output usage | Final usage missed, recorded as 0/0 | 7/11 |
| Active calls/open reservations | 0/0 | 0/0 |
| All upstreams closed | Yes | Yes |

At six concurrent approximately 12 MiB responses, traced peak dropped from **66.45 MiB to 0.30 MiB**, and process RSS HWM from **103.57 MiB to 41.59 MiB**. All six streams matched byte counts and usage 7/11, closed connections and left zero active calls/reservations. A single approximately 32 MiB response after the change traced **0.18 MiB**, without linear growth with complete response length.

Original local JSON/logs were stored at `tmp/gateway-memory-mf9024m_/`; they are historical development evidence, not bundled/current measurements. Import baselines, allocators and measurement overhead differ across processes. The comparison demonstrates reduced temporary allocation for that workload, not an equal production-swap reduction. Historical 0/0 readings were not measured zero consumption; persistent audit retains unknown semantics for missing usage.

## Historical regression evidence

Eight related modules passed in three batches of at most three. After adding unterminated-final-frame and custom whole-stream compatibility cases, streaming, translation and authentication fallback were rechecked; the final batch reported 57 passed.

A trusted snapshot reverting only that engine change served as a negative control. The late-usage and full-text-decoding regressions failed as expected with `0 != 101` and access to `Response.text`, rather than import/environment failures. Both expected failures were retained.

That round ran no whole-repository suite, paid live verification or production publication; none is included in its acceptance claim.

## Release and rollback

Source changes do not restart production. The original implementation used historical `staging/stage.sh` accept/verify/promote gates with matching code/candidates and required CPA evidence. Those paths document the old deployment, not authorization to revive retired services or bypass the current release process. Live model verification can incur costs; production switching requires applicable authorization.

Use the existing intended target’s current release/rollback process. Never overwrite production YAML directly or substitute swapoff, scheduled forced GC, allocator trimming or hard memory caps for a root-cause repair.
