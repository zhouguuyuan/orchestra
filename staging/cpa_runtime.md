# Private CPA runtime and vault

`cpa_runtime.py` prepares an independent encrypted vault, materializes a private runtime, checkpoints rotated credentials and transfers Codex refresh ownership after the old writer stops. It does not start CPA, refresh OAuth itself, publish candidates or install services. Source development is not authorization to import live credentials or perform these operations.

## Lifecycle

| Command | Input and output | Boundary |
| --- | --- | --- |
| `prepare` | Legacy Google `accounts.json` and/or flat Codex OAuth snapshots → new GPG vault with auth and random client/management keys | Refuses an existing vault; no plaintext in the repository or terminal. |
| `materialize` | Vault → private auth/config/client.env/management.key/kv paths and public manifest | No service startup, candidate changes or recursive cleanup. |
| `checkpoint` | Current owned runtime auth/config → re-encrypted vault and optional validated manifest refresh | Never restores old-source tokens or silently accepts unrelated drift. |
| `handover-codex` | Complete auth from a stopped old CPA → full runtime auth and vault `codex_mode=full` | Requires the old port unreachable; no OAuth refresh or service operations. |
| `adopt` | Stopped runtime's new and existing auth → one vault transaction | Excludes concurrent managed serve; never changes access-only mode implicitly. |

Conversion reuses `cpa_auth.py` (`convert_google_accounts`, `codex_access_snapshot`, `AuthBundle`). Binary verification reuses the pinned `DEFAULT_BINARY`/`verify_binary` from [cliproxyapi.py](cliproxyapi.md); real configuration is generated here, not through the mock-only builder. Helpers load by explicit path from this repository, not an installed editable mapping.

GPG operations reuse the explicitly configured `secretctl.py` helper's `run_gpg`, `encrypt_roots` and `atomic_write`. Its ROOT/VAULT/RECIPIENT globals are scoped and restored for each call; the general vault is never a fallback. Missing dependencies fail explicitly.

## Private files and locking

Vault/runtime/auth directories are `0700`; ciphertext, auth JSON, config, client.env, management.key and manifest are atomically replaced as `0600`. Plaintext belongs only in the selected private runtime. Public summaries contain paths/counts/mode, not email, tokens or keys. `config_sha256` covers the full private configuration; `auth_identity_sha256` covers filenames/prefixes, never credential values. Do not publish individual token hashes.

Tokens enter GPG through stdin, never argv/logs/raw exceptions. Failed encryption preserves existing ciphertext. `prepare` refuses an existing vault so stale exports cannot overwrite refreshed tokens; use checkpoint for updates.

Vault `.transaction.lock` covers complete read/validate/encrypt transactions for prepare/materialize/checkpoint/handover; adopt reuses checkpoint, retaining existing accounts' latest runtime refresh values. Runtime `.serve.lock` excludes managed serve from offline adopt. Adopt also reads the generated server port and refuses an active listener or invalid/missing port. It does not guess a port or claim to prevent same-user processes that bypass the wrapper or start after the probe.

Unknown JSON is rejected by default. Owned auth symlinks/nonregular files are rejected. Non-JSON files and official `auth/logs/` entries are ignored, never recursively removed. Managed `checkpoint --adopt-new-codex` admits only fully validated new Codex identities in full mode.

`client.env` derives its variable name from `cpa_ops.CPA_CLIENT_KEY_ENV` on every materialization. Missing/invalid constants cause `materialize_failed`, not fallback to an old key name that would produce CPA HTTP 401.

## GPG threat model

Without an existing encryption secret key or `SECRETCTL_GPG_RECIPIENT`, prepare looks up a dedicated local key and creates one only if absent:

```text
UID: CPA Runtime Vault <cpa-runtime-vault@localhost>
gpg --batch --pinentry-mode loopback --passphrase '' \
    --quick-generate-key "<UID>" rsa2048 encr never
```

No upload or API value is needed. This unattended local key protects a separately copied ciphertext file, **not** the same Unix user, same-user processes, root, memory capture or keyring access.

## Runtime configuration

- Literal `127.0.0.1`, default port `18317`; reject `8000/8080/8317/18010`.
- Private `oauth.auth-dir` and independent `server.kv-store.path`.
- `routing.force-model-prefix: true`; Google auth carries a prefix. Codex snapshots do not invent prefixes or refresh fields.
- `requests.proxy-url: http://127.0.0.1:7890` belongs under `requests`, not top level.
- The local management panel is enabled, authenticated with the existing management key; `allow-remote=false`. Automatic panel updates, plugins, pprof and request/file logs default off. The configured local `/management.html` must return 200 after an authorized managed restart while unauthenticated management API calls remain rejected.
- The downstream runner disables remote model lookup with `--local-model`; this module does not start it.

### Validated configuration drift

Official first startup creates `auth/logs/` and may replace `management.secret-key` with bcrypt. Checkpoint rebuilds expected configuration from vault values and accepts a valid `$2a$/$2b$/$2y$` secret hash only after comparing all other fields. It can also accept actual boolean changes to **only** `observability.logs.debug` and `logging-to-file`, supporting official panel switches. Request-body logging, bind address, port, proxy, remote management, auth/kv paths and API keys remain immutable.

Legitimate bcrypt/logging/format changes update the actual config SHA; logging-only changes set `config_secret_rotated=false`. A stale manifest SHA can align to an already-valid config without claiming rotation. Repeated unchanged checkpoints do not repeatedly refresh it. Explicit `--manifest` must bind the same runtime/config/port. Invalid drift leaves vault and manifest unchanged.

Managed checkpoints supply the manifest. The wrapper allows only helper-validated config SHA/rotation/time updates and explicitly summarized new Codex identity changes. Binary, paths, port, Google qualifications and mode remain fixed. Materialize regenerates default logging settings; there is no new preference store or logging API. Use the official panel for supported switches, not manual manifest/hash edits. For rollback, disable the two switches through that panel before reverting helper changes; preserve auth/vault and never restore stale tokens.

Focused regression:

```bash
python -m pytest -o addopts= -q tests/test_cpa_runtime.py \
  -k 'official_log_switches or config_change_outside_secret_key'
```

Historical 2026-11-10 launcher logs recorded 131 passing cases; that is dated evidence, not a claim about a current installation.

### Historical model-identity compatibility

A controlled 2026-11-10 comparison found a full native request returning 429 for `gemini-3.8-flash-high` only when the system text falsely described it as a Claude agent. Removing that sentence or using an accurate AI-agent description returned 200; independently changing tools, output budget, cache or thinking did not resolve it.

The generator therefore uses CPA's official `requests.payload.override`, scoped to that exact model, `protocol: antigravity`, `from-protocol: claude`, and the exact `systemInstruction.parts.#(text=="...")#.text` path. It replaces only the false identity sentence; tools, permissions, SDK identity and other channels remain unchanged. This is a dated compatibility rule, not a general quota diagnosis.

Historical post-restart measurements were SSE 200/5.45s with text and non-streaming 200/10.04s. The separate isolated rule-verification attempt had no valid baseline: fake auth yielded `unknown provider` before the override could be observed. That isolated evidence remains invalid; it must not be promoted to a passing test. Regression covers `non_claude_model_identity` and `pre_upgrade_runtime` in `test_cpa_runtime.py`. Reverting the rule requires the established authorized stop/change/start flow, retaining private config backups and current tokens.

## Codex access-only and full modes

Prepare accepts flat `type=codex` snapshots, retaining the newest valid snapshot per identity with at least a 300-second validity window. Only allowlisted access-only fields survive; never copy refresh tokens. Invalid/expired candidates are skipped without modifying sources or refreshing. No valid accounts means prepare fails.

Expiry accepts finite numeric epoch or parseable ISO values. NaN, infinity, overflowing integers and overflowing `now`/minimum-window conversions fail without exposing input values. Exact minimum-window equality is valid; returned access tokens remain sensitive.

```bash
python -m pytest -o addopts= -q tests/test_cpa_auth_numeric.py tests/test_cpa_auth.py
```

These use synthetic dictionaries/files, not GPG, OAuth or live services, and do not accept the full lifecycle.

In `access_only`, materialize rejects refresh fields and checkpoint strips to the snapshot allowlist. After explicit handover, `full` preserves official runtime access/refresh rotation. Missing access/refresh or unparseable expiry fails the whole checkpoint without overwriting the vault.

## Full refresh handover

The order is mandatory: **stop the old CPA → confirm its port unreachable → handover-codex → start the new CPA**. A successful TCP connection to `--source-port` (default `8317`) rejects before any write, including chmod. Refusal/timeout means unreachable, not proof that no other writer exists; there is no process scan.

Every source `type=codex` document must have nonempty access/refresh, valid unexpired expiry and account_id/email. Case-insensitive identity prefers account_id over email and must match exactly one runtime Codex file. Duplicate source/runtime identities or any invalid Codex document reject the entire handover; non-JSON/unrecognized-type inputs follow prepare's skip rules.

Success atomically replaces same-name runtime snapshots with full mode-0600 auth and re-encrypts the vault with `codex_mode=full`. Google accounts, client/management keys, config and kv remain untouched. Regenerate the public manifest afterward; its mode must reflect full ownership.

On runtime write or encryption failure, attempt restoration of every attempted file to its original bytes and keep the original failure. An incomplete restoration explicitly requires **remaining stopped** while comparing old source, vault and runtime and repairing disk/permissions. There is no cross-file/vault atomic transaction or guarantee against process kill/power loss; do not auto-replay handover.

```bash
python -m pytest -o addopts= -q tests/test_cpa_runtime.py -k handover
```

Synthetic vault/GPG cases cover multi-file success, second-write failure, encryption failure and failed compensation, not real refresh ownership or service operations.

## New logins and offline adoption

Managed `serve` checkpoints with `--adopt-new-codex`. In full mode, new complete ordinary Codex JSON identities and existing accounts' latest refresh values persist in one transaction within the normal 60-second checkpoint interval or controlled exit. Startup checkpoints residual runtime **before** materialization. Sudden power loss before a new login's checkpoint can lose that tmpfs login; immediate durability is not claimed.

Require complete type/access/refresh/parseable-expiry/account identity fields and no duplicate identities among existing/new accounts. Do not require new-account expiry to be future: official CPA may need to refresh an expired credential. Reject unknown types, incomplete documents, directories and symlinks. A new login cannot silently change access-only ownership.

Offline recovery and new Google identities still require stopping managed serve first:

```bash
python -B staging/cpa_runtime.py adopt \
  --vault-root /private/vault --runtime-root /private/runtime \
  --manifest /private/public-manifest.json
```

Custom ports require the bound manifest; default-port compatibility permits omission. Paths and port must match without relaxing drift checks. If running, let normal Codex checkpoint complete or stop CPA for genuinely offline work. Resolve duplicate/foreign JSON by verifying provenance, not deleting legitimate accounts to bypass checks. Access-only mode requires handover first. After offline adoption, serve rematerializes the manifest; Google changes also require candidate/release verification. Reverting automatic adoption restores strict new-file rejection but must retain already-adopted vault accounts.

## Google qualifications and public manifest

Materialize alone derives eligibility from vault auth. Disabled Google accounts remain in vault/runtime for token checkpointing but are absent from `manifest.google.accounts`. Explicit `excluded_models` become `google.model_exclusions` with exactly enabled-account keys and explicit lists, including empty lists. Identity hashing covers enabled Google filenames and all Codex filenames, not disabled Google credentials.

[cpa_ops candidate](cpa_ops.md) filters each single-model leg to enabled accounts not excluding that model; an empty set fails rather than falling back to all accounts. [cpa_release](cpa_release.md) independently recomputes the same mapping. Missing/malformed exclusions fail closed. Repair authorization/account choice through the producer; never invent eligibility in the gateway.

Public fields: `schema_version`, `binary_path`, `binary_sha256`, `runtime_dir`, `config_path`, `config_sha256`, `port`, `google.{group,accounts,model_exclusions}`, `codex_mode`, `auth_identity_sha256`, `created_at`, and validated checkpoint refresh metadata.

The summary's `google_accounts` counts enabled manifest accounts; `codex_accounts` reads all runtime auth documents whose own type is Codex. Subtracting Google counts from total JSON files would misclassify retained disabled Google files.

## CLI reference

Run only on explicitly authorized private inputs:

```bash
python -B staging/cpa_runtime.py prepare \
  --vault-root /private/vault --google-source /private/legacy-accounts.json \
  --codex-source-dir /private/flat-oauth

python -B staging/cpa_runtime.py materialize \
  --vault-root /private/vault --runtime-root /private/runtime \
  --output /private/public-manifest.json --port 18317

python -B staging/cpa_runtime.py checkpoint \
  --vault-root /private/vault --runtime-root /private/runtime \
  --output /private/checkpoint-summary.json \
  --manifest /private/public-manifest.json --adopt-new-codex

# Only after the old writer is stopped.
python -B staging/cpa_runtime.py handover-codex \
  --vault-root /private/vault --runtime-root /private/runtime \
  --source-auth-dir /private/stopped-old-auth --source-port 8317 \
  --output /private/handover-summary.json
```

`materialize --output` is a manifest path, never private `config.yaml`. Failures return nonzero with safe categories/actions. [cpa_ops](cpa_ops.md) owns managed startup; current publication uses the [standalone instance flow](../docs/local-entry.md), not the retired staging publisher.
