# Archived release protocol

**The legacy staging release entry point is retired.** Current standalone Orchestra uses its selected instance's configuration/ledger and established `orchestra publish` flow. [Current staging notice](../../staging/README.md) explains the boundary. Nothing here authorizes restoring the old service, modifying old production configuration or replaying historical verification tasks.

The [unaltered retirement snapshot](https://github.com/zhouguuyuan/orchestra/blob/bc39fa89d8212a39b7c2ebef4808ee53771df73a/docs/archive/legacy-staging.md) preserves the original dated protocol. The nonexecuted [script snapshot](legacy-stage.sh.txt) remains for temporary-fixture regressions, not deployment.

## Why isolation existed

The historical gateway was an active Agent upstream. Invalid routes could break a whole session; restart windows, loopback proxying and thinking-only fallback responses also caused failures. The old design tested isolated configuration before explicit promotion rather than editing live state during validation.

| Property | Historical production | Historical staging |
| --- | --- | --- |
| Configuration | `config/providers.live.yaml` | `staging/providers.candidate.yaml` |
| Listener | `127.0.0.1:8000`, systemd socket | `127.0.0.1:8010`, temporary process |
| Ledger | `.orchestra/ledger.db` | `staging/ledger.db` |
| Lifetime | Resident | Only during verification |
| Config writer | Historical promote command only | Explicit candidate editing |

These are historical paths/ports, **not current instance defaults**. Real verification used the same upstream accounts: isolation did not isolate subscription spend. Plan probes used one minimal call per alias; paid fallback needed explicit selection and actual spending authorization.

## Historical normal sequence

The original sequence was status → backed-up candidate reset → check → deterministic accept → isolated real verify → promote. Today the active `stage.sh` refuses this sequence; use no archived command against a live installation.

- `check` loaded candidates without network/keys.
- `accept` ran bounded offline batches, each at most three files, through actual source consumers. Any nonzero batch meant FAIL.
- `verify` required HTTP 200 **and visible text**, not thinking-only output, retaining selected provider/reason and bounded owned-process cleanup.
- `promote` required current candidate/code-bound accept/verify evidence. Missing/mismatched evidence or non-PASS results rejected before production writes.
- Same-configuration code releases were legal with fresh matching evidence: no config diff alone was **not** a rejection criterion. They restarted without a new config backup, and possessed no automatic old-code rollback snapshot.

Explicit historical `--approved-degraded` required actual user approval, matching candidate/code, passing accept and an existing verify failure. It retained failure evidence and recorded authorization/evidence/deployment/rollback status rather than rewriting FAIL to PASS. Missing verify, mismatched binding or failed accept still rejected. It was not reusable authority for future releases.

## Dependency-scoped historical modes

These modes reused the original writer/backup/gateway-only restart/health logic, not separate publishers or account rotators. Their evidence was not interchangeable with default verification or other scopes.

### External Sub

`external-sub` allowed changes only to `external_sub` with deep equality elsewhere. It reused full current accept, ran contracts and actual SeatMux → agy → Hydrogen task evidence, and consumed no CPA requests. Failure remained in raw JSON/current logs without replay. Passing external scope proved no CPA health. HTTP/providers/aliases/settings changes still required normal verification. The finite branch was to merge/remove when replaced by general dependency-scoped releases or removal of that channel.

### Native Messages, unchanged configuration

The 2026-12-04 approval required byte-identical candidate/production and unchanged full Hydrogen→CPA pool, accounts and Super routing. Verification still produced all CPA leg readings. Required Codex nonstream/SSE, binary/config/manifest and every referenced account had to bind; unreferenced manifest accounts were not automatically adopted.

Unchanged Google eligibility recorded `NOT_CONSUMED_UNCHANGED_CONFIGURATION`, retaining failures/degraded state rather than claiming health. Normal all-channel gates still checked Google and complete Codex equality. This scope also required default-full-pool file tasks and official child-Agent SeatMux Read→Write→Read byte equality. It could not combine other scopes, degraded approval or paid switches. Configuration changes returned to normal release. Failure did not authorize automatic task replay or imply code rollback.

### WorkBuddy removal

This one-time mode allowed only removal of two WorkBuddy providers, related target/alias/environment references and that channel's Super fallback, leaving every other field unchanged. Required Codex/Sol/Luna nonstream/SSE, binary/config/account bindings, CPA file tasks and default-full-pool Gemini file consumption remained. Unchanged Google empty/degraded evidence was not PASS; candidate account mappings bound nonempty matching manifest accounts without modifying credentials/discovery.

Evidence used `scope=workbuddy-removal`, `binding_scope=codex`, never default/other-scope/degraded promotion. After removal it refused repeat use; future unified dependency-scoped handling should replace it rather than add controllers.

Historical 2026-12-03 records state removal of WorkBuddy's independent port-8788 service/active installation/state and changed Sub order to `hydrogen4 → cpa-luna`. Scope excluded CPA, SeatMux and retained models. Private backups used 0700 directories/0600 archives; original local backup/uninstall paths remained private. See [retired WorkBuddy history](../../staging/WORKBUDDY.md), not a current activation guide.

## Native evidence boundaries

### Client lifecycle

Verifiers owned newly created CLI sessions and bounded TERM→KILL group cleanup on normal/timeout/error. Existing gateways/other tasks were never owned. Descendants after normal CLI exit caused failure even after cleanup, despite zero exit or correct files. Both file/search receipts required explicit `descendants_at_exit=false`; missing meant unknown. Never hand-fill old receipts to reuse them.

Retain actual exits after timeouts/cleanup errors, not fabricated zero. Preserve host `CLAUDECODE`, native permissions and model binding; nested protection cannot be removed to pass. Group ownership excludes descendants that deliberately establish new sessions and is neither OS sandboxing nor whole-gateway acceptance.

### Owned gateway resources

Without an explicit external URL, one ownership scope closed the new listener/logs/proxy/thread/gateway group, including setup failures. Explicit external gateways were never taken over/stopped. Cleanup failure persisted `status=error`/`cleanup_error`, nonzero failure and actual exit. Both receipt consumers rejected cleanup errors; valid files could not cancel them. Early cleanup did not guarantee a JSON receipt for every early exception.

### Streaming observation

Both file and WebSearch paths observed forwarded SSE. Named error events, `type:error`, non-null error fields, malformed JSON or missing complete `message_stop` rejected acceptance even with valid files, visible sources or CLI exit zero. `stream_errors` retained stable categories, not upstream error bodies.

Observation capped at 2 MiB per response; overflow retained `sse_observation_limit`, not partial-prefix acceptance. Observation failure neither changed/truncated forwarded bytes nor replayed requests. Actual CLI exit, file checks and source consumption remained separate facts.

## Source binding

Historical `code_sha256` covered gateway Python/HTML, top-level staging Python/Shell and `gw.sh`, using relative paths/actual contents, fixed sorting and NUL separators, including symlink-target contents. It excluded recursive results/runtime/downloads/auth/ledger data.

Relevant add/delete/edit invalidated old accept/verify. Hash-command failure rejected even if output resembled a digest. Never manually replace old receipt digests. This binds stable source contents only, not concurrent-write isolation, filesystem safety or loaded runtime version.

## Provider controls

With CPA manifests, historical verify read production ledger controls read-only and synchronized/rechecked them in isolation. Enabled Plan legs needed passing evidence. Disabled legs retained `excluded_by_policy / provider_disabled / ok=false`, not PASS. Promotion reread controls; reenabling invalidated exclusion-based acceptance. Unreadable ledgers/unconsumed controls blocked release. Rolling back that integration restored all-Plan requirements without deleting failures or automatically enabling channels.

Gateway-only restarts intentionally avoided restarting CPA. An operator's separate whole-chain restart retained its own explicit authority; code publication did not inherit it.

## Artifacts and failure recovery

Historical results were `staging/results/{accept,verify}-<ts>.txt`, with candidate/code bindings and final PASS/FAIL. Configuration writes first backed up to `config/providers.live.yaml.bak-<ts>`; same-config releases created no redundant config backup.

- Backup failure refused overwrite.
- Write failure attempted compensation from **this attempt's** backup, exited nonzero and requested no restart.
- Restore failure retained backups/actual remnants and explicitly unknown state.
- Manual/automatic rollback required successful copy before restart; failed restart could not be canceled by a still-running old process's HTTP 200.
- Degraded records distinguished `BACKUP_FAILED`, `CONFIG_RESTORED_NO_RESTART` and `ROLLBACK_FAILED`. Only successful rollback restart plus health could record `ROLLED_BACK`; original publication still failed without automatic retry.

Compensation was not a filesystem transaction, power-loss recovery, concurrent-writer isolation or lossless switch. Restart success/health 200 proved neither code version nor task acceptance. Historical socket observations of 400/400 successful requests and exact NO_PROXY behavior belonged to their measured setup, not a current zero-downtime guarantee.

## Offline regression entry points

Use existing development dependencies; tests below use temporary script/config copies, synthetic processes, MockTransport and fake services, not production operations or real models:

```bash
python -m pytest -q tests/test_staging_code_binding.py tests/test_staging_promote.py tests/test_staging_cleanup.py
python -m pytest -q tests/test_native_client_process_cleanup.py tests/test_native_gateway_cleanup.py tests/test_native_messages_sse_evidence.py
```

Other historical accept batches covered routing/quota/config/translation, recovery/dwell/pools, provider controls/CPA release, per-task tool permissions and native-channel sessions. Reuse valid targeted evidence; reading the archive or passing synthetic regressions is not permission or runtime acceptance for retired deployments.
