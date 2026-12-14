# CPA candidate and managed startup

`cpa_ops.py` consumes a [private runtime manifest](cpa_runtime.md) to update an explicitly selected candidate with compare-and-swap, or to supervise a CPA process. It reuses existing routing, OAuth and configuration validation. It does not install services or authorize live changes.

The legacy `stage.sh` publisher and old `gw.sh` orchestration are [retired](README.md). Historical port/unit names below explain retained CPA contracts; current gateway publication follows [the selected standalone instance](../docs/local-entry.md).

## Manifest contract

Materialize produces public binary/config paths and SHAs, runtime path, port, Codex mode, auth identity SHA, creation time and `google.{group,accounts,model_exclusions}`. Google accounts contain enabled prefixes only; exclusion keys match them exactly and hold explicit model lists. The runtime helper is the sole eligibility producer. Candidate processing never reads the vault/auth files or prints private configuration, client.env or management.key.

`access_only` retains read-only Codex snapshots. `full` becomes available only after [handover-codex](cpa_runtime.md#full-refresh-handover) transfers sole refresh ownership from a stopped old writer. Both modes are accepted by serve; the wrapper does not implement OAuth refresh.

## Candidate update

From the repository root, with an authorized candidate and its current expected SHA:

```bash
SHA=$(sha256sum /path/to/candidate.yaml | cut -d' ' -f1)
python staging/cpa_ops.py candidate \
  --manifest /private/public-manifest.json \
  --candidate /path/to/candidate.yaml --expected-sha "$SHA"
```

The existing `orchestra.model_management.candidate_lock` covers read → CAS → edit → independent `GatewayConfig.load` subprocess validation → atomic replacement. Missing explicit candidate or mismatched SHA means no write.

Only the four migration providers change:

- `cliproxy_codex` / `cliproxy_codex_anthropic`: manifest loopback base URL, the client-key variable defined by `CPA_CLIENT_KEY_ENV`, management.key auth file and existing `/v0/management/auth-files` usage path.
- `antigravity_gemini` / `antigravity_opus`: the same endpoint/key alignment; `usage.format=cpa_antigravity`, `/v8/management/credentials`, private management auth file and `live_readout=true`. Preserve `window_map`; remove old `webui-password`/`auth_env` settings so credentials cannot cross control planes.
- Google mappings contain only enabled accounts not excluding that leg's single model. Each leg gets local `group: google:<model>` so legitimate account-set differences satisfy same-group consistency. Empty eligibility fails without a candidate write; never substitute all accounts.

Other providers, models, aliases, tiers and windows retain their identities. Append runtime client.env to existing `settings.env_files` without dropping entries. Output is only the new SHA and change count, not configuration/credentials.

Missing exclusions, mismatched keys or non-list model values fail closed. Exclusions remain in the manifest, not the candidate's two-key `cliproxy` schema. Repair account authorization, then checkpoint/materialize → candidate → verification. The release consumer [recomputes eligibility independently](cpa_release.md#account-qualifications).

## Managed serve

Only after explicit operational authorization:

```bash
python staging/cpa_ops.py serve \
  --manifest /private/public-manifest.json \
  --vault-root /private/vault --runtime-root /private/runtime
```

Serve holds runtime `.serve.lock`. If auth remains from an earlier run, checkpoint it **before** materialization; recovery failure must leave current refresh values untouched and must not call materialize. Fresh runtimes materialize directly. Validate the launcher's fixed port `18317`, access-only/full mode, matching runtime path and actual binary/config SHAs.

An empty Google mapping is legal for Codex-only serve only when exclusions are also empty. Publishing Gemini candidate legs still requires eligible accounts; empty Google serve state is not evidence that those legs work.

The child receives a minimal environment: private HOME/XDG/TMPDIR, no implicit PGSTORE/GITSTORE/OBJECTSTORE/MANAGEMENT_PASSWORD inputs. CPA stdout/stderr go to DEVNULL rather than potentially leaking upstream tokens into the journal.

Every 60 seconds and on controlled exit, checkpoint to private `<runtime-root>/checkpoint.json`, **never** to the public manifest path. Supply `--manifest` and `--adopt-new-codex`; admit only complete, unique new Codex identities in full mode, atomically persisting existing accounts' latest refresh too. Unknown JSON, symlinks, duplicates and incomplete auth fail. First-start bcrypt, legitimate stale-SHA alignment and summarized new identities may refresh only validated manifest fields; binary/paths/port/Google eligibility/mode remain fixed. Recheck the actual config SHA afterward. Any checkpoint failure stops CPA and exits nonzero.

Normal official Codex login uses its existing entrypoint, without manual vault edits or downtime adoption. Persistence takes up to one checkpoint interval or controlled exit. Power loss before checkpoint can lose a new tmpfs login. Offline recovery or Google eligibility changes use [adopt](cpa_runtime.md#new-logins-and-offline-adoption) after stopping serve.

## Process cleanup and exit meaning

Stop only the wrapper's own process group with TERM; wait for the **whole group**, not just its leader. Use KILL only after timeout and confirm bounded completion, up to two seconds afterward. A leader exiting while descendants remain triggers cleanup and makes the run fail even if its own exit code was zero. Never kill unrelated listeners or recursively delete unknown runtime state.

Unknown/incomplete cleanup returns non-automatically-retryable `2`, skips the final checkpoint and does not claim a successful stop. Confirm owned writers are gone before another launch. Confirmed cleanup with anomalous descendants returns `1` while preserving the leader's real exit code. Poll/checkpoint failures and controlled stops share one finally path, without repeated termination rounds. SIGINT/SIGTERM handlers are restored on all exits, including setup/poll/termination failures, without swallowing the original error.

| Outcome | Recovery |
| --- | --- |
| Wrapper `2`: deterministic validation error, unknown auth/drift, or uncertain cleanup | Resolve the safe diagnostic and inspect owned writers before explicitly resetting a managed unit. Do not delete legitimate new accounts to bypass it. |
| Wrapper `1`: helper timeout/start failure, helper `75` (vault/GPG/I/O temporarily unavailable), helper signal interruption, nonzero CPA exit | Existing `Restart=on-failure` may apply. A child exit `2` is not misclassified as wrapper validation failure. |
| Start-rate limit | Repair disk/permissions/GPG/resources before reset/start; never hide failures with endless restart. |

Focused offline checks:

```bash
python -m pytest -o addopts= -q tests/test_cpa_ops_handlers.py
python -m pytest -o addopts= -q tests/test_cpa_ops_process_cleanup.py
```

Handler tests use substitute runtime/helpers/children and check real handler restoration in a separate pytest process, without signals or CPA. Cleanup tests use isolated synthetic Python leaders/descendants, including TERM-resistant descendants; Linux tests reclaim only their own adopted children and restore settings. Neither proves real OAuth/systemd acceptance or covers descendants creating another session. Process groups are not an OS sandbox.

## Optional user-unit template

[systemd/cpa-v8.service](systemd/cpa-v8.service) is a template, not an installed service. It uses `MemoryMax=512M`, `TasksMax=64`, `NoNewPrivileges=yes`, `PrivateTmp=yes`, `Restart=on-failure`, five-second restart delay, SIGTERM and 120-second stop timeout. It permits at most five starts per 300 seconds. Port comes from the manifest; no keys/tokens belong in the unit.

Adapt its repository paths and private vault/manifest inputs before any explicitly approved installation. Do not copy the historical installation paths from older guides. Runtime uses `%t/cpa-v8`; residual state checkpoints before materialization, while a fresh tmpfs runtime restores from the encrypted vault. The repository does not install/enable it as a source-development side effect.

For an already authorized installed unit, use `systemctl --user status cpa-v8.service` and `journalctl --user -u cpa-v8.service -n 200 --no-pager` for safe wrapper diagnostics. Stop/restart/reset or uninstall are separate operational actions; retain private vault/current refresh state. Reverting automatic adoption makes new JSON fail again; reverting manifest refresh alone restores first-start failure, so rollback code/template coherently instead of weakening validation. Template edits take effect only through the established installation/daemon-reload process.

Historical old-gateway code selected CPA units by `cliproxy`, used aggregate probes and redirected Google login away from retired Node services. Those records are not current instance discovery or authority to restart old services. Complete refresh handover first; never run two refresh writers concurrently or revive the retired publisher to complete a current source release.
