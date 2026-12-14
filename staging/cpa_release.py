#!/usr/bin/env python3
"""CPA release binding criteria: make `stage.sh verify` and `stage.sh promote` consume the same evidence.

This module answers one question: does this `cpa_verify.py run` JSON evidence still bind
the current candidate configuration, CPA binary/configuration and manifest, with every required case actually
PASS? It never starts services, connects to CPA/accounts, reads `settings.env_files`, outputs configuration
contents or keys, or duplicates `cpa_verify.py` the protocol parser in that module.

Criteria inputs, all produced by local owners:

* verify receipt(`staging/results/verify-*.txt`) containing
  `cpa_manifest` / `cpa_manifest_sha256` / `cpa_evidence` / `cpa_evidence_sha256`;
* `cpa_verify.py run --cpa-manifest` -generated JSON evidence (`result` / `required` /
  `cases` / `cpa_manifest`);
* Public runtime manifest (`binary_path`、`binary_sha256`、`config_path`、
  `config_sha256`、`port`、`google.accounts`、`auth_identity_sha256`、`created_at`);
* The current candidate YAML `provider.cliproxy` section.

Errors contain only stable machine categories and next actions, never file contents. CLI exits: 0 = passed,
1 = binding/read failure, 2 = usage error; `needs-cpa` uses 0 = CPA evidence required,
3 = ordinary candidate without cliproxy.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from orchestra.quota.ledger import read_disabled_providers

try:
    from staging import cpa_ops as _cpa_ops
except ImportError:  # pragma: no cover - direct staging/ import fallback
    import cpa_ops as _cpa_ops  # type: ignore[no-redef]

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
#: Production gateway, Antigravity and legacy CPA ports are forbidden in manifests.
FORBIDDEN_PORTS = frozenset({8000, 8080, 8317})

#: Default next actions expose categories/actions only, never file contents.
_NEXT = {
    "candidate_missing": "Confirm that --candidate exists and retry.",
    "candidate_unreadable": "Check candidate read permissions and retry.",
    "candidate_invalid": "Correct the candidate YAML providers/cliproxy shape and rerun verify.",
    "manifest_missing": "Rerun verify --cpa-manifest with the absolute public manifest path produced by runtime checkpoint.",
    "manifest_unreadable": "Check manifest read permissions and rerun verify --cpa-manifest.",
    "manifest_invalid": "Manifest must be a JSON mapping; rerun runtime checkpoint.",
    "manifest_field_missing": "Manifest requires binary_path/binary_sha256/config_path/config_sha256/port; rerun runtime checkpoint.",
    "manifest_field_invalid": "Manifest field types/formats are invalid; rerun runtime checkpoint.",
    "manifest_port_invalid": "manifest.port must be an ordinary port from 1 to 65535.",
    "manifest_port_forbidden": "manifest.port points to a production/legacy entrypoint; use an isolated runtime port and rerun checkpoint.",
    "manifest_google_missing": "Candidate contains google cliproxy but manifest lacks google.accounts; rerun checkpoint.",
    "manifest_codex_missing": "Candidate contains codex cliproxy but manifest lacks codex.accounts; rerun checkpoint.",
    "binary_missing": "manifest.binary_path does not exist; materialize the runtime before rerunning verify.",
    "binary_unreadable": "Check CPA binary read permissions and retry.",
    "binary_sha_mismatch": "CPA binary was replaced; rerun runtime checkpoint and verify.",
    "config_missing": "manifest.config_path does not exist; materialize the runtime before rerunning verify.",
    "config_unreadable": "Check runtime configuration read permissions and retry.",
    "config_sha_mismatch": "Runtime configuration was rewritten/replaced at startup; checkpoint its new hash before rerunning verify.",
    "evidence_missing": "Run verify --cpa-manifest first to produce JSON evidence.",
    "evidence_unreadable": "Check evidence read permissions and rerun verify.",
    "evidence_invalid": "Evidence must be a valid JSON mapping without duplicate cases; rerun cpa_verify run.",
    "evidence_sha_mismatch": "Evidence file SHA differs from the receipt; rerun verify.",
    "evidence_result_not_pass": "cpa_verify returned FAIL; repair the failing leg and rerun verify.",
    "evidence_candidate_mismatch": "Evidence belongs to an old candidate; rerun verify --cpa-manifest for the current candidate.",
    "evidence_manifest_missing": "Evidence is not bound to the manifest; rerun verify --cpa-manifest.",
    "evidence_manifest_mismatch": "Evidence manifest/binary/config/port bindings differ from current values; rerun verify.",
    "evidence_required_missing": "Evidence required cases omit current candidate plan legs; rerun the full cpa_verify run.",
    "evidence_required_not_pass": "A required case did not PASS or has an identity mismatch; repair and rerun verify.",
    "evidence_not_run": "A required case is not_run due to deadline/nonexecution; rerun verify.",
    "evidence_identity_mismatch": "Observed provider/model differs from the target; repair routing and rerun verify.",
    "receipt_missing": "Run verify --cpa-manifest first.",
    "receipt_unreadable": "Check receipt read permissions.",
    "receipt_invalid": "Receipt format is corrupt; rerun verify.",
    "receipt_result_not_pass": "Latest verify did not PASS; repair and rerun verify.",
    "receipt_legacy": "Latest verify is an old aggregate receipt unsuitable for CPA migration; rerun verify --cpa-manifest.",
    "receipt_path_not_absolute": "Receipt must record absolute manifest/evidence paths; rerun verify.",
    "receipt_sha_mismatch": "Receipt manifest/evidence SHA differs from the files; rerun verify.",
    "receipt_candidate_mismatch": "Receipt belongs to an old candidate; rerun verify for the current candidate.",
    "receipt_ambiguous": "Receipt contains duplicate binding fields; rerun verify to produce a clean receipt.",
    "cliproxy_base_url_mismatch": "cliproxy provider base_url must use the manifest loopback port; correct the candidate and rerun verify.",
    "cliproxy_accounts_mismatch": "Candidate google cliproxy.accounts must equal enabled manifest accounts not excluding the leg model; correct and rerun verify.",
    "usage": "Use --help to provide --candidate and --receipt or --manifest/--evidence.",
}


class BindingError(Exception):
    """Binding criteria failed; expose only a stable category and next action."""

    def __init__(self, category: str, next_step: str | None = None) -> None:
        self.category = category
        self.next_step = next_step or _NEXT.get(category, "Rerun verify --cpa-manifest.")
        super().__init__(category)

    def __str__(self) -> str:  # noqa: D105 - Fixed format; never include file contents.
        return f"category={self.category} next={self.next_step}"


class UsageError(BindingError):
    def __init__(self, detail: str = "") -> None:
        super().__init__("usage", _NEXT["usage"] + (f" {detail}" if detail else ""))


# --------------------------------------------------------------------------- Reading


def _sha256_file(path: Path, *, missing: str, unreadable: str) -> str:
    if not path.is_file():
        raise BindingError(missing)
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        raise BindingError(unreadable) from None
    return digest.hexdigest()


def _load_candidate(path: str | Path) -> tuple[bytes, dict[str, Any]]:
    candidate = Path(path).expanduser()
    if not candidate.is_file():
        raise BindingError("candidate_missing")
    try:
        raw_bytes = candidate.read_bytes()
    except OSError:
        raise BindingError("candidate_unreadable") from None
    try:
        raw = yaml.safe_load(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError):
        raise BindingError("candidate_invalid") from None
    if not isinstance(raw, dict):
        raise BindingError("candidate_invalid")
    providers = raw.get("providers")
    if not isinstance(providers, dict) or not providers:
        raise BindingError("candidate_invalid")
    return raw_bytes, raw


def _load_json_mapping(path: Path, *, missing: str, unreadable: str, invalid: str) -> tuple[bytes, dict[str, Any]]:
    if not path.is_file():
        raise BindingError(missing)
    try:
        data = path.read_bytes()
    except OSError:
        raise BindingError(unreadable) from None
    try:
        raw = json.loads(data)
    except (TypeError, ValueError):
        raise BindingError(invalid) from None
    if not isinstance(raw, dict):
        raise BindingError(invalid)
    return data, raw


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in value)


# --------------------------------------------------------------------------- manifest


def _nested(manifest: dict[str, Any], container: str, name: str) -> Any:
    nested = manifest.get(container)
    if isinstance(nested, dict):
        for key in (name, name.split("_", 1)[1] if "_" in name else name):
            if key in nested:
                return nested[key]
    return None


def _manifest_field(manifest: dict[str, Any], name: str) -> Any:
    if name in manifest:
        return manifest[name]
    container = "binary" if name.startswith("binary") else "config"
    return _nested(manifest, container, name)


def _coerce_port(value: Any) -> int | None:
    """Allow JSON numbers or decimal strings for manifest/evidence ports."""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _manifest_port(manifest: dict[str, Any]) -> int:
    port = _coerce_port(manifest.get("port"))
    if port is None:
        raise BindingError("manifest_field_invalid")
    if not 1 <= port <= 65535:
        raise BindingError("manifest_port_invalid")
    if port in FORBIDDEN_PORTS:
        raise BindingError("manifest_port_forbidden")
    return port


def _manifest_path(manifest: dict[str, Any], field: str, manifest_dir: Path) -> Path:
    value = _manifest_field(manifest, field)
    if not isinstance(value, str) or not value.strip():
        raise BindingError("manifest_field_missing")
    path = Path(value).expanduser()
    if not path.is_absolute():
        runtime_dir = manifest.get("runtime_dir")
        base = Path(runtime_dir).expanduser() if isinstance(runtime_dir, str) and runtime_dir else manifest_dir
        path = base / path
    return path


def _manifest_google_eligibility(
    manifest: dict[str, Any],
) -> tuple[dict[str, str], dict[str, list[str]]] | None:
    """Return (enabled accounts, model_exclusions), or None when the manifest has no google section.

    ``model_exclusions`` Must explicitly exist with the same keys as enabled accounts; missing or malformed values
    always yield ``manifest_field_invalid``; omission never means no exclusions.
    """
    google = manifest.get("google")
    if isinstance(google, dict):
        accounts = google.get("accounts")
        exclusions = google.get("model_exclusions")
    else:
        accounts = manifest.get("google.accounts")
        exclusions = manifest.get("google.model_exclusions")
    if accounts is None and exclusions is None:
        return None
    if not isinstance(accounts, dict) or not accounts:
        raise BindingError("manifest_field_invalid")
    for key, value in accounts.items():
        if not isinstance(key, str) or not key or not isinstance(value, str) or not value:
            raise BindingError("manifest_field_invalid")
    if not isinstance(exclusions, dict) or set(exclusions) != set(accounts):
        raise BindingError("manifest_field_invalid")
    clean: dict[str, list[str]] = {}
    for prefix, models in exclusions.items():
        if not isinstance(models, list) or any(
            not isinstance(model, str) or not model for model in models
        ):
            raise BindingError("manifest_field_invalid")
        clean[prefix] = list(models)
    return dict(accounts), clean


def _is_google_group(group: str) -> bool:
    """Google leg group:``google`` or a model-specific ``google:<model>``.

    Groups are gateway-local affinity/quota namespaces, never sent upstream. Model-specific groups
    allow different account sets across legs while preserving the schema requirement for identical mappings within one group.
    """
    return group.split(":", 1)[0].strip().lower() == "google"


def _is_codex_group(group: str) -> bool:
    return group.strip() == _cpa_ops.CODEX_GROUP


def _manifest_codex_accounts(
    manifest: dict[str, Any], *, allow_empty: bool = False
) -> dict[str, str] | None:
    if "codex" not in manifest:
        return None
    try:
        codex = _cpa_ops._manifest_codex(manifest, allow_empty=allow_empty)
    except _cpa_ops.OpsError:
        raise BindingError("manifest_field_invalid") from None
    return dict(codex["accounts"]) if codex is not None else None


def _single_google_model(spec: dict[str, Any], pid: str) -> str:
    """A Google leg must declare exactly one model to deterministically recompute its bound accounts."""
    models = spec.get("models")
    if not isinstance(models, dict) or len(models) != 1:
        raise BindingError(
            "candidate_invalid",
            _NEXT["candidate_invalid"] + f" provider={pid} Google leg must declare exactly one model",
        )
    model = next(iter(models))
    if not isinstance(model, str) or not model:
        raise BindingError("candidate_invalid")
    return model


# --------------------------------------------------------------------------- Candidate


def _cliproxy_providers(raw: dict[str, Any]) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """Return (provider_id, provider_spec, cliproxy_spec); missing/None cliproxy does not count."""

    out: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    providers = raw.get("providers")
    if not isinstance(providers, dict):
        raise BindingError("candidate_invalid")
    for pid, spec in providers.items():
        if not isinstance(pid, str) or not isinstance(spec, dict):
            raise BindingError("candidate_invalid")
        cliproxy = spec.get("cliproxy")
        if cliproxy is None:
            continue
        if not isinstance(cliproxy, dict):
            raise BindingError("candidate_invalid")
        out.append((pid, spec, cliproxy))
    return out


def needs_cpa(candidate: str | Path) -> bool:
    """Check whether any candidate provider declares `cliproxy` consistent with config.py allowing the entire section to be absent."""

    _raw_bytes, raw = _load_candidate(candidate)
    return bool(_cliproxy_providers(raw))


def _expected_required(
    raw: dict[str, Any], disabled: frozenset[str] = frozenset(),
) -> set[tuple[str, str, bool]]:
    """Required matrix: enabled production plan legs multiplied by (non-streaming, SSE)."""

    expected: set[tuple[str, str, bool]] = set()
    for pid, spec in raw["providers"].items():
        if pid in disabled:
            continue
        billing = spec.get("billing", "plan")
        if not isinstance(billing, str):
            raise BindingError("candidate_invalid")
        if billing.strip().lower() != "plan":
            continue
        models = spec.get("models")
        if not isinstance(models, dict) or not models:
            raise BindingError("candidate_invalid")
        for model in models:
            if not isinstance(model, str) or not model:
                raise BindingError("candidate_invalid")
            expected.add((pid, model, False))
            expected.add((pid, model, True))
    return expected


def _check_cliproxy_binding(raw: dict[str, Any], manifest: dict[str, Any], port: int,
                           binding_scope: str = "all") -> None:
    providers = _cliproxy_providers(raw)
    if binding_scope == "codex":
        providers = [row for row in providers if _is_codex_group(str(row[2].get("group", "")))]
        if not providers:
            raise BindingError("candidate_invalid", "Codex dependency scope must not be empty")
    elif binding_scope != "all":
        raise BindingError("candidate_invalid", "Unknown CPA binding scope")
    if not providers:
        return
    # Consume only required qualifications; full-channel scope still validates Google completely and cannot treat empty qualifications as healthy.
    google = (_manifest_google_eligibility(manifest)
              if any(_is_google_group(str(row[2].get("group", ""))) for row in providers) else None)
    codex = _manifest_codex_accounts(manifest, allow_empty=True)
    for pid, spec, cliproxy in providers:
        base_url = spec.get("base_url")
        if not isinstance(base_url, str) or not base_url.strip():
            raise BindingError("cliproxy_base_url_mismatch", _NEXT["cliproxy_base_url_mismatch"] + f" provider={pid}")
        parts = urlsplit(base_url.strip())
        if parts.scheme.lower() != "http" or parts.username or parts.password:
            raise BindingError("cliproxy_base_url_mismatch", _NEXT["cliproxy_base_url_mismatch"] + f" provider={pid}")
        host = (parts.hostname or "").lower()
        try:
            actual_port = parts.port
        except ValueError:
            actual_port = None
        if host not in LOOPBACK_HOSTS or actual_port != port:
            raise BindingError("cliproxy_base_url_mismatch", _NEXT["cliproxy_base_url_mismatch"] + f" provider={pid}")

        group = cliproxy.get("group")
        if not isinstance(group, str) or not group.strip():
            raise BindingError("candidate_invalid")
        if _is_google_group(group):
            accounts = cliproxy.get("accounts")
            if not isinstance(accounts, dict) or not accounts:
                raise BindingError("candidate_invalid")
            if google is None:
                raise BindingError("manifest_google_missing")
            manifest_accounts, exclusions = google
            model = _single_google_model(spec, pid)
            expected = {
                prefix: filename
                for prefix, filename in manifest_accounts.items()
                if model not in exclusions[prefix]
            }
            if not expected:
                raise BindingError(
                    "cliproxy_accounts_mismatch",
                    _NEXT["cliproxy_accounts_mismatch"]
                    + f" provider={pid} No manifest account provides {model};"
                    "authorize or change accounts first, then rerun materialize/candidate/verify",
                )
            for prefix, filename in accounts.items():
                if not isinstance(prefix, str) or not prefix \
                        or not isinstance(filename, str) or not filename:
                    raise BindingError("candidate_invalid")
                if prefix not in manifest_accounts:
                    # Disabled accounts are absent from manifest.accounts; their presence here is inconsistent.
                    raise BindingError(
                        "cliproxy_accounts_mismatch",
                        _NEXT["cliproxy_accounts_mismatch"]
                        + f" provider={pid} contains prefix outside manifest enabled accounts: {prefix}"
                        "(disabled accounts are forbidden)",
                    )
                if manifest_accounts[prefix] != filename:
                    raise BindingError(
                        "cliproxy_accounts_mismatch",
                        _NEXT["cliproxy_accounts_mismatch"]
                        + f" provider={pid} prefix={prefix} references an auth file inconsistent with the manifest",
                    )
                if model in exclusions[prefix]:
                    raise BindingError(
                        "cliproxy_accounts_mismatch",
                        _NEXT["cliproxy_accounts_mismatch"]
                        + f" provider={pid} assigns prefix {prefix} an exclusion for {model} account",
                    )
            if dict(accounts) != expected:
                raise BindingError("cliproxy_accounts_mismatch", _NEXT["cliproxy_accounts_mismatch"] + f" provider={pid}")
        elif _is_codex_group(group):
            try:
                checked_codex = _cpa_ops._manifest_codex({"codex": cliproxy}, allow_empty=False)
            except _cpa_ops.OpsError:
                raise BindingError("candidate_invalid") from None
            assert checked_codex is not None
            accounts = dict(checked_codex["accounts"])
            if codex is None:
                raise BindingError("manifest_codex_missing")
            if not codex:
                raise BindingError("manifest_field_invalid")
            for prefix, filename in accounts.items():
                if prefix not in codex:
                    raise BindingError(
                        "cliproxy_accounts_mismatch",
                        f"Candidate codex provider={pid} contains prefix outside manifest enabled accounts: {prefix}; correct and rerun verify.",
                    )
                if codex[prefix] != filename:
                    raise BindingError(
                        "cliproxy_accounts_mismatch",
                        f"Candidate codex provider={pid} prefix={prefix} references an auth file inconsistent with the manifest; correct and rerun verify.",
                    )
            # Removal scope consumes only candidate-referenced accounts; unknown/mismatched entries are still rejected above.
            # Ordinary full-channel release requires complete equality and must not automatically adopt new accounts.
            if binding_scope == "all" and accounts != codex:
                raise BindingError(
                    "cliproxy_accounts_mismatch",
                    f"Candidate codex provider={pid} cliproxy.accounts must exactly equal manifest.codex.accounts; correct and rerun verify.",
                )


# --------------------------------------------------------------------------- Evidence


# Same criteria as cpa_verify: upstream quota/capacity exhaustion is degraded and does not block promotion.
# Other required failures must still fail the gate.
PASS_RESULTS = frozenset({"PASS", "PASS_WITH_DEGRADED"})
DEGRADABLE_ERRORS = frozenset({"http_429", "http_502", "http_503"})


def _check_evidence_cases(
    raw: dict[str, Any],
    evidence: dict[str, Any],
    disabled: frozenset[str] = frozenset(),
) -> None:
    required = evidence.get("required")
    cases = evidence.get("cases")
    if not isinstance(required, list) or not required:
        raise BindingError("evidence_invalid")
    if not isinstance(cases, list):
        raise BindingError("evidence_invalid")

    required_keys: set[tuple[str, str, bool]] = set()
    for item in required:
        if not isinstance(item, dict):
            raise BindingError("evidence_invalid")
        pid, model, stream = item.get("provider"), item.get("model"), item.get("stream")
        if not isinstance(pid, str) or not isinstance(model, str) or not isinstance(stream, bool):
            raise BindingError("evidence_invalid")
        key = (pid, model, stream)
        if key in required_keys:
            raise BindingError("evidence_invalid")
        required_keys.add(key)

    case_map: dict[tuple[str, str, bool], dict[str, Any]] = {}
    for item in cases:
        if not isinstance(item, dict):
            raise BindingError("evidence_invalid")
        pid, model, stream = item.get("provider"), item.get("model"), item.get("stream")
        if not isinstance(pid, str) or not isinstance(model, str) or not isinstance(stream, bool):
            raise BindingError("evidence_invalid")
        key = (pid, model, stream)
        if key in case_map:
            raise BindingError("evidence_invalid")
        case_map[key] = item

    expected = _expected_required(raw, disabled)
    for key in _expected_required(raw) - expected:
        case = case_map.get(key)
        if (case is None or case.get("status") != "excluded_by_policy"
                or case.get("error") != "provider_disabled" or case.get("ok") is not False):
            raise BindingError("evidence_required_not_pass", "Disabled channels require explicit exclusion records; rerun verify.")
    if expected != required_keys:
        missing = sorted(expected - required_keys)
        if missing:
            detail = f" provider={missing[0][0]} model={missing[0][1]} stream={missing[0][2]}"
            raise BindingError("evidence_required_missing", _NEXT["evidence_required_missing"] + detail)
        raise BindingError("evidence_required_missing", _NEXT["evidence_required_missing"] + " required contains a leg outside the candidate")

    for pid, model, stream in sorted(required_keys):
        case = case_map.get((pid, model, stream))
        if case is None:
            raise BindingError("evidence_required_missing", _NEXT["evidence_required_missing"] + f" provider={pid} model={model}")
        status = case.get("status")
        if status == "not_run":
            raise BindingError("evidence_not_run", _NEXT["evidence_not_run"] + f" provider={pid} model={model}")
        if status == "degraded":
            # Failure readings must remain present and describe only upstream quota/capacity errors; identity fields do not apply.
            if case.get("ok") is True or case.get("error") not in DEGRADABLE_ERRORS:
                raise BindingError(
                    "evidence_required_not_pass",
                    _NEXT["evidence_required_not_pass"] + f" provider={pid} model={model}",
                )
            continue
        if status != "pass" or case.get("ok") is not True:
            raise BindingError("evidence_required_not_pass", _NEXT["evidence_required_not_pass"] + f" provider={pid} model={model}")
        if case.get("observed_provider") != pid or case.get("observed_model") != model:
            raise BindingError("evidence_identity_mismatch", _NEXT["evidence_identity_mismatch"] + f" provider={pid} model={model}")


def _check_evidence_manifest(
    evidence: dict[str, Any],
    manifest: dict[str, Any],
    manifest_sha: str,
    port: int,
) -> None:
    bound = evidence.get("cpa_manifest")
    if not isinstance(bound, dict):
        raise BindingError("evidence_manifest_missing")
    if str(bound.get("sha256", "")).lower() != manifest_sha.lower():
        raise BindingError("evidence_manifest_mismatch")
    for field, value in (
        ("binary_sha256", _manifest_field(manifest, "binary_sha256")),
        ("config_sha256", _manifest_field(manifest, "config_sha256")),
    ):
        if field in bound and str(bound[field]).lower() != str(value).lower():
            raise BindingError("evidence_manifest_mismatch")
    if "port" in bound and _coerce_port(bound["port"]) != port:
        raise BindingError("evidence_manifest_mismatch")


# --------------------------------------------------------------------------- Main criteria


def check_binding(
    candidate: str | Path, manifest_path: str | Path, evidence_path: str | Path,
    *, control_ledger: str | Path | None = None, binding_scope: str = "all",
) -> None:
    """Validate all evidence/candidate/manifest/binary/config bindings; raise on any failure."""

    raw_bytes, raw = _load_candidate(candidate)
    candidate_sha = hashlib.sha256(raw_bytes).hexdigest()

    manifest_file = Path(manifest_path).expanduser()
    _manifest_bytes, manifest = _load_json_mapping(
        manifest_file,
        missing="manifest_missing",
        unreadable="manifest_unreadable",
        invalid="manifest_invalid",
    )
    manifest_sha = _sha256_file(manifest_file, missing="manifest_missing", unreadable="manifest_unreadable")
    port = _manifest_port(manifest)

    binary_sha = _manifest_field(manifest, "binary_sha256")
    config_sha = _manifest_field(manifest, "config_sha256")
    if not _is_sha256(binary_sha) or not _is_sha256(config_sha):
        raise BindingError("manifest_field_invalid")
    binary_path = _manifest_path(manifest, "binary_path", manifest_file.parent)
    config_path = _manifest_path(manifest, "config_path", manifest_file.parent)
    if _sha256_file(binary_path, missing="binary_missing", unreadable="binary_unreadable") != binary_sha.lower():
        raise BindingError("binary_sha_mismatch")
    if _sha256_file(config_path, missing="config_missing", unreadable="config_unreadable") != config_sha.lower():
        raise BindingError("config_sha_mismatch")

    evidence_file = Path(evidence_path).expanduser()
    _evidence_bytes, evidence = _load_json_mapping(
        evidence_file,
        missing="evidence_missing",
        unreadable="evidence_unreadable",
        invalid="evidence_invalid",
    )
    if str(evidence.get("candidate_sha256", "")).lower() != candidate_sha.lower():
        raise BindingError("evidence_candidate_mismatch")
    if evidence.get("result") not in PASS_RESULTS:
        raise BindingError("evidence_result_not_pass")
    _check_evidence_manifest(evidence, manifest, manifest_sha, port)
    try:
        disabled = read_disabled_providers(control_ledger)
    except ValueError as exc:
        raise BindingError("controls_unavailable", str(exc)) from exc
    _check_evidence_cases(raw, evidence, disabled)
    if binding_scope == "codex":
        required_codex = {pid for pid, _spec, binding in _cliproxy_providers(raw)
                          if _is_codex_group(str(binding.get("group", ""))) and pid not in disabled}
        if any(case.get("provider") in required_codex and case.get("status") != "pass"
               for case in evidence.get("cases", [])):
            raise BindingError("evidence_result_not_pass", "Required Codex non-streaming/SSE cases must actually pass")
    _check_cliproxy_binding(raw, manifest, port, binding_scope)


def _parse_receipt(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise BindingError("receipt_missing")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise BindingError("receipt_unreadable") from None
    lines = text.rstrip("\n").splitlines()
    if not lines:
        raise BindingError("receipt_invalid")
    if lines[-1] != "RESULT=PASS":
        if lines[-1].startswith("RESULT="):
            raise BindingError("receipt_result_not_pass")
        raise BindingError("receipt_invalid")

    fields: dict[str, str] = {}
    binding_keys = {"cpa_manifest", "cpa_manifest_sha256", "cpa_evidence", "cpa_evidence_sha256",
                    "binding_scope", "scope"}
    for line in lines[:-1]:
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if key in binding_keys and key in fields:
            raise BindingError("receipt_ambiguous")
        fields.setdefault(key, value)
    return fields


def check_receipt(
    candidate: str | Path, receipt_path: str | Path,
    *, control_ledger: str | Path | None = None, binding_scope: str = "all",
) -> None:
    """Validate the verify receipt and its referenced manifest/evidence."""

    raw_bytes, _raw = _load_candidate(candidate)
    candidate_sha = hashlib.sha256(raw_bytes).hexdigest()
    fields = _parse_receipt(Path(receipt_path).expanduser())
    if (fields.get("binding_scope", "all") != binding_scope
            or (binding_scope == "codex" and fields.get("scope") not in {"workbuddy-removal", "native-messages"})):
        raise BindingError("receipt_invalid", "Dependency-scope evidence cannot stand in for full-channel or other scopes")

    if not fields.get("cpa_manifest") or not fields.get("cpa_evidence"):
        raise BindingError("receipt_legacy")
    if fields.get("candidate_sha256", "").lower() != candidate_sha.lower():
        raise BindingError("receipt_candidate_mismatch")

    manifest = Path(fields["cpa_manifest"]).expanduser()
    evidence = Path(fields["cpa_evidence"]).expanduser()
    if not manifest.is_absolute() or not evidence.is_absolute():
        raise BindingError("receipt_path_not_absolute")

    manifest_sha = _sha256_file(manifest, missing="manifest_missing", unreadable="manifest_unreadable")
    evidence_sha = _sha256_file(evidence, missing="evidence_missing", unreadable="evidence_unreadable")
    if not _is_sha256(fields.get("cpa_manifest_sha256", "")) or manifest_sha != fields["cpa_manifest_sha256"].lower():
        raise BindingError("receipt_sha_mismatch", "Receipt manifest SHA differs from the current file; rerun verify.")
    if not _is_sha256(fields.get("cpa_evidence_sha256", "")) or evidence_sha != fields["cpa_evidence_sha256"].lower():
        raise BindingError("receipt_sha_mismatch", "Receipt evidence SHA differs from the current file; rerun verify.")

    check_binding(candidate, manifest, evidence, control_ledger=control_ledger, binding_scope=binding_scope)


# --------------------------------------------------------------------------- CLI


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cpa_release.py",
        description="CPA release binding criteria; read local manifests/receipts/evidence only",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    need = sub.add_parser("needs-cpa", help="Check whether the candidate contains cliproxy: 0 = required, 3 = not required")
    need.add_argument("--candidate", required=True)

    check = sub.add_parser("check", help="Validate receipt or manifest/evidence bindings")
    check.add_argument("--candidate", required=True)
    check.add_argument("--receipt", default=None, help="verify receipt consumed by the gate")
    check.add_argument("--manifest", default=None, help="Public manifest consumed inline by verify")
    check.add_argument("--evidence", default=None, help="JSON evidence from cpa_verify run")
    check.add_argument("--control-ledger", default=None, help="Recheck production native disabled controls read-only during promotion")
    check.add_argument("--binding-scope", choices=["all", "codex"], default="all",
                       help="Default: all channels; codex is restricted to the verified WorkBuddy removal release scope")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # Normalize argparse usage errors to exit code 2.
        return 2 if exc.code not in (0, None) else 0

    try:
        if args.command == "needs-cpa":
            required = needs_cpa(args.candidate)
            print(f"cpa_required={'yes' if required else 'no'}")
            return 0 if required else 3
        if args.receipt:
            if args.manifest or args.evidence:
                raise UsageError("--receipt cannot be combined with --manifest/--evidence")
            check_receipt(args.candidate, args.receipt, control_ledger=args.control_ledger,
                          binding_scope=args.binding_scope)
        else:
            if not args.manifest or not args.evidence:
                raise UsageError("Provide --receipt or both --manifest and --evidence")
            check_binding(args.candidate, args.manifest, args.evidence, control_ledger=args.control_ledger,
                          binding_scope=args.binding_scope)
        print(json.dumps({"result": "PASS"}, ensure_ascii=False))
        return 0
    except UsageError as exc:
        print(f"cpa_release: {exc}", file=sys.stderr)
        return 2
    except BindingError as exc:
        print(f"cpa_release: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
