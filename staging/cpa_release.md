# CPA release evidence bindings

`cpa_release.py` validates that per-leg transport evidence still belongs to the current candidate, manifest and CPA binary/configuration. It reads local owner-produced artifacts; it does not start CPA, connect to accounts, load `settings.env_files`, print configuration contents or implement a second transport parser.

The former `stage.sh verify/promote` integration is [retired](README.md). Its implementation remains an [archived regression fixture](../docs/archive/legacy-stage.sh.txt), not a deployment entrypoint. Current instance publication follows [local-entry.md](../docs/local-entry.md). The helper's checks remain independently testable.

## Check local artifacts

From the repository root:

```bash
# Validate a receipt and its referenced artifacts.
python staging/cpa_release.py check \
  --candidate /path/to/candidate.yaml \
  --receipt /path/to/verify-receipt.txt

# Validate evidence directly before a receipt exists.
python staging/cpa_release.py check \
  --candidate /path/to/candidate.yaml \
  --manifest /path/to/public-manifest.json \
  --evidence /path/to/cpa-verification.json

# Determine whether any provider declares a cliproxy section.
python staging/cpa_release.py needs-cpa --candidate /path/to/candidate.yaml
```

`check` exits `0` on valid bindings, `1` on binding/read failures and `2` on usage errors. `needs-cpa` returns `0` when required, `3` for an ordinary candidate without cliproxy and `2` for usage/read errors. `--receipt` cannot be mixed with `--manifest/--evidence`.

## Binding contract

The consumer checks all of the following:

1. Receipt `RESULT=PASS` and candidate SHA match the current candidate. An old aggregate receipt without CPA evidence is insufficient.
2. Receipt manifest/evidence paths are absolute, their file SHAs match and binding fields are not duplicated.
3. Evidence belongs to the current candidate and binds the current manifest, binary, configuration and port. Duplicate cases, missing required legs and `not_run` cannot pass.
4. Every enabled plan provider/model has non-streaming and SSE evidence with matching observed identity, passing status and `ok=true`. Quota/capacity failures may remain explicitly degraded only for upstream `429/502/503`; arbitrary errors cannot use this exemption.
5. When `--control-ledger` is supplied, reread native channel controls rather than trusting self-reported exclusions. Both cases for a disabled plan leg must still exist as `excluded_by_policy / provider_disabled / ok=false`. Re-enabling invalidates stale exclusion evidence; an unreadable ledger fails closed. Without the option, every plan leg is required.
6. Current binary/config files match manifest `binary_sha256` and `config_sha256`; the port is valid and not a production/legacy entrypoint.
7. Each cliproxy `base_url` uses literal loopback and the manifest port.
8. Account mappings match their declared dependency scope. Full-channel evidence cannot be replaced by Codex-only evidence or another scope. Codex-only scope is restricted to the historical, explicitly verified WorkBuddy-removal contract; it does not relax unrelated Google requirements.

A degraded aggregate receipt does not waive required CPA binding failures. An ordinary candidate without cliproxy keeps the historical ordinary gate behavior. Reduced archived-script fixtures detect provider-level `cliproxy:` in candidate text, ignoring comments. If CPA checks are required but Python/helper is missing, fail explicitly with a recovery action, not an unreadable exit 127 or silent skip.

## Account qualifications

[Runtime materialization](cpa_runtime.md) is the single producer of Google eligibility:

- `manifest.google.accounts` contains enabled `prefix → filename` entries only.
- `manifest.google.model_exclusions` has exactly those keys and explicit model-name lists, including empty lists when nothing is excluded.

For each `google` or `google:<model>` group, the consumer deterministically recomputes accounts enabled for that leg's **single** model. Reject disabled/unknown prefixes, mismatched filenames, excluded models, missing exclusion mappings and malformed values. Groups are local affinity/quota namespaces, never upstream request parameters. A model-specific group allows legitimate account-set differences without violating same-group schema consistency.

Codex mappings are checked against manifest filenames and exclusions as appropriate to the actual scope. Ordinary releases require full equality and cannot silently adopt newly discovered accounts; removal scope consumes only candidate-referenced accounts while still rejecting unknown/mismatched entries.

The helper never reads the vault/auth files to invent eligibility. On `cliproxy_accounts_mismatch`, repair authorization or choose an eligible account, then rerun materialize → candidate → verification. Do not edit mappings merely to obtain a pass.

## Historical receipt producer

The archived integration cloned a mode-0600 single-leg probe configuration, started an owned isolated Gateway with an independent ledger, ran alias and [per-leg verification](cpa_verify.md), then applied this same binding check. It appended these fields before the final `RESULT` line:

```text
cpa_verify=PASS|FAIL
cpa_binding=PASS|FAIL category=<stable-category>
cpa_manifest=<absolute-path>
cpa_manifest_sha256=<sha256>
cpa_evidence=<absolute-path>
cpa_evidence_sha256=<sha256>
```

It cleaned only its probe files and owned child processes, including failure paths, never unrelated listeners. Without the optional manifest argument, historical ordinary receipt behavior was unchanged. These details explain retained fixtures; they do not authorize invoking the retired publisher.

## Actionable failures

Errors expose a stable category and next action, never configuration contents or keys.

| Category | Recovery |
| --- | --- |
| `receipt_legacy` | Regenerate per-leg evidence and its receipt. |
| `receipt_sha_mismatch`, `receipt_candidate_mismatch` | Reverify current artifacts/candidate. |
| `evidence_result_not_pass`, `evidence_required_not_pass` | Repair failing legs and reverify. |
| `evidence_required_missing`, `evidence_not_run` | Run the complete required matrix. |
| `evidence_identity_mismatch` | Repair target routing, then reverify. |
| `evidence_manifest_mismatch` | Rebind current runtime artifacts. |
| `binary_sha_mismatch`, `config_sha_mismatch` | Check replacement/drift; checkpoint legitimate runtime changes before verification. |
| `manifest_google_missing`, `manifest_field_invalid`, `cliproxy_accounts_mismatch` | Repair explicit qualifications through their producer. |
| `cliproxy_base_url_mismatch` | Correct the candidate's isolated loopback endpoint. |

Historical rollback reverted the optional receipt producer/consumer changes together, without credential/data migration. It did not require changing ordinary candidates. Do not restore the retired release entrypoint as a rollback strategy for the current standalone instance.

## Offline regression

```bash
python -m pytest -o addopts= -q tests/test_cpa_release.py
```

Tests use temporary synthetic binary/configuration/manifest/evidence files and an isolated copy of the archived shell fixture. They do not start real CPA, access accounts, send LLM requests or publish the installed instance.
