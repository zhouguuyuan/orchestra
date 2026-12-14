"""Tests for Codex opaque prefix derivation, runtime metadata, and candidate wiring.

Uses an in-memory/temp FakeVault only (no real GPG, no live config, no private vault,
no service operations).
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

import pytest

GATEWAY_ROOT = Path(__file__).resolve().parents[1]
if str(GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(GATEWAY_ROOT))


def _load_staging(name: str):
    path = GATEWAY_ROOT / "staging" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"codex_rt_test_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cpa_runtime = _load_staging("cpa_runtime")
cpa_ops = _load_staging("cpa_ops")

_PREFIX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")
_GOOGLE_EMAIL = "google-user@example.invalid"
_CODEX_EMAIL_A = "alice-secret@example.invalid"
_CODEX_EMAIL_B = "bob-secret@example.invalid"
_SECRET_REFRESH = "SYNTH_GOOGLE_REFRESH_TOKEN"
_SECRET_CODEX_A = "SYNTH_CODEX_ACCESS_A"
_SECRET_CODEX_B = "SYNTH_CODEX_ACCESS_B"
_SECRET_CODEX_FULL_ACCESS = "SYNTH_CODEX_FULL_ACCESS"
_SECRET_CODEX_FULL_REFRESH = "SYNTH_CODEX_FULL_REFRESH"
_SECRET_CODEX_ROTATED_ACCESS = "SYNTH_CODEX_ROTATED_ACCESS"
_SECRET_CODEX_ROTATED_REFRESH = "SYNTH_CODEX_ROTATED_REFRESH"


class FakeVault:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.vault_path = self.root / cpa_runtime.VAULT_FILENAME

    def exists(self) -> bool:
        return self.vault_path.is_file()

    def encrypt(self, data: dict) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.vault_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.chmod(self.vault_path, 0o600)

    def decrypt(self) -> dict:
        return json.loads(self.vault_path.read_text(encoding="utf-8"))


def _expected_codex_prefix(filename: str) -> str:
    return "c-" + hashlib.sha256(filename.encode("utf-8")).hexdigest()[:16]


def _write_google_source(path: Path, *, email: str = _GOOGLE_EMAIL) -> None:
    path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "email": email,
                        "refreshToken": f"{_SECRET_REFRESH}|duet|managed-proj",
                        "enabled": True,
                        "allowedModels": [
                            "gemini-3.8-flash-high",
                            "claude-opus-4-6-thinking",
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )


def _setup_mixed_runtime(tmp_path: Path, *, now: float = 1_000_000.0):
    vault = FakeVault(tmp_path / "vault")
    google_source = tmp_path / "google.json"
    _write_google_source(google_source)
    codex_dir = tmp_path / "codex-src"
    codex_dir.mkdir()
    (codex_dir / "a.json").write_text(
        json.dumps(
            {
                "type": "codex",
                "account_id": "acct-alpha",
                "email": _CODEX_EMAIL_A,
                "access_token": _SECRET_CODEX_A,
                "expired": now + 7200,
            }
        ),
        encoding="utf-8",
    )
    (codex_dir / "b.json").write_text(
        json.dumps(
            {
                "type": "codex",
                "account_id": "acct-beta",
                "email": _CODEX_EMAIL_B,
                "access_token": _SECRET_CODEX_B,
                "expired": now + 7200,
            }
        ),
        encoding="utf-8",
    )
    cpa_runtime.prepare(
        vault=vault,
        google_source=google_source,
        codex_source_dir=codex_dir,
        now=now,
    )
    runtime = tmp_path / "runtime"
    manifest_path = tmp_path / "manifest.json"
    binary = tmp_path / "cpa-bin"
    binary.write_bytes(b"fake-cpa-binary")
    binary.chmod(0o700)
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    manifest = cpa_runtime.materialize(
        vault=vault,
        runtime_root=runtime,
        output=manifest_path,
        binary_path=binary,
        binary_verifier=lambda _p: digest,
        now=now + 10,
    )
    return vault, runtime, manifest_path, manifest, binary, digest


def _candidate_yaml(tmp_path: Path, name: str = "providers.candidate.yaml") -> Path:
    env_file = tmp_path / f"{name}.env"
    env_file.write_text("OLD_KEY=fake-codex\nOLD_GOOGLE=fake-google\n", encoding="utf-8")
    path = tmp_path / name
    path.write_text(
        f"""settings:
  env_files:
    - {env_file}
control:
  drain_headroom: 0.0
  recover_headroom: 0.01
providers:
  cliproxy_codex:
    adapter: openai_compatible
    base_url: http://127.0.0.1:8317
    api_key_env: OLD_KEY
    proxy: none
    cache_domain: cliproxy_codex
    quota_key: cliproxy_codex_oauth
    billing: plan
    tier: 1
    priority: 4000
    timeout_s: 600
    windows:
      - {{name: 5h, seconds: 18000, limit: 100, mode: rolling}}
      - {{name: 7d, seconds: 604800, limit: 100, mode: rolling}}
    usage:
      format: cpa_management
      path: /v0/management/auth-files
      auth_file: /old/management.key
      window_map: {{primary: 5h, secondary: 7d}}
    models:
      gpt-6.1-sol: {{capabilities: [tool_calling], context: 272000}}
  cliproxy_codex_anthropic:
    adapter: anthropic
    base_url: http://127.0.0.1:8317
    api_key_env: OLD_KEY
    proxy: none
    cache_domain: cliproxy_codex_anthropic
    quota_key: cliproxy_codex_oauth
    billing: plan
    tier: 1
    priority: 4000
    timeout_s: 600
    windows:
      - {{name: 5h, seconds: 18000, limit: 100, mode: rolling}}
      - {{name: 7d, seconds: 604800, limit: 100, mode: rolling}}
    usage:
      format: cpa_management
      path: /v0/management/auth-files
      auth_file: /old/management.key
      window_map: {{primary: 5h, secondary: 7d}}
    models:
      gpt-6.1-sol: {{capabilities: [tool_calling], context: 272000}}
  antigravity_gemini:
    adapter: anthropic
    base_url: http://127.0.0.1:8080
    api_key_env: OLD_GOOGLE
    proxy: none
    cache_domain: ag_gem
    billing: plan
    tier: 2
    priority: 0
    timeout_s: 600
    windows:
      - {{name: quota, seconds: 1800, limit: 100.0, mode: rolling}}
    usage:
      format: antigravity_limits
      path: /account-limits
      auth: webui-password
      auth_env: WEBUI_PW
      window_map: {{quota: quota}}
    models:
      gemini-3.8-flash-high: {{capabilities: [tool_calling], context: 200000}}
  antigravity_opus:
    adapter: anthropic
    base_url: http://127.0.0.1:8080
    api_key_env: OLD_GOOGLE
    proxy: none
    cache_domain: ag_opus
    billing: plan
    tier: 3
    priority: 0
    timeout_s: 600
    windows:
      - {{name: quota, seconds: 1800, limit: 100.0, mode: rolling}}
    usage:
      format: antigravity_limits
      path: /account-limits
      auth: webui-password
      auth_env: WEBUI_PW
      window_map: {{quota: quota}}
    models:
      claude-opus-4-6-thinking: {{capabilities: [tool_calling], context: 200000}}
model_aliases:
  smart-cc:
    - cliproxy_codex_anthropic/gpt-6.1-sol
    - antigravity_gemini/gemini-3.8-flash-high
    - antigravity_opus/claude-opus-4-6-thinking
  smart:
    - cliproxy_codex/gpt-6.1-sol
""",
        encoding="utf-8",
    )
    return path


def test_codex_materialize_derives_stable_unique_opaque_prefixes_and_retains_zero_retries(
    tmp_path: Path,
) -> None:
    vault, runtime, manifest_path, manifest, binary, digest = _setup_mixed_runtime(tmp_path)
    payload = vault.decrypt()

    codex_files = sorted(
        name for name, item in payload["auth_files"].items() if item["type"] == "codex"
    )
    assert len(codex_files) == 2

    expected_accounts = {
        _expected_codex_prefix(name): name for name in codex_files
    }
    assert len(expected_accounts) == 2
    assert manifest["codex"] == {"accounts": expected_accounts}

    # Prefixes are opaque, valid gateway prefixes, and never leak email or account_id.
    manifest_text = manifest_path.read_text(encoding="utf-8")
    for email in (_CODEX_EMAIL_A, _CODEX_EMAIL_B, _GOOGLE_EMAIL, "acct-alpha", "acct-beta"):
        assert email not in manifest_text

    for prefix, filename in expected_accounts.items():
        assert _PREFIX_RE.fullmatch(prefix)
        assert "prefix" not in payload["auth_files"][filename]
        runtime_doc = json.loads((runtime / "auth" / filename).read_text(encoding="utf-8"))
        assert runtime_doc["prefix"] == prefix
        assert runtime_doc["access_token"] == payload["auth_files"][filename]["access_token"]

    # Runtime retry=0 & force-model-prefix=true invariants stay intact.
    config_text = (runtime / "config.yaml").read_text(encoding="utf-8")
    assert "force-model-prefix: true" in config_text
    assert "request-retry: 0" in config_text
    assert "max-retry-credentials: 0" in config_text
    assert "max-retry-interval: 0" in config_text

    # Re-materialize is deterministic for prefix map and auth_identity_sha256.
    again = cpa_runtime.materialize(
        vault=vault,
        runtime_root=tmp_path / "runtime-again",
        output=tmp_path / "manifest-again.json",
        binary_path=binary,
        binary_verifier=lambda _p: digest,
        now=1_000_999.0,
    )
    assert again["codex"] == manifest["codex"]
    assert again["auth_identity_sha256"] == manifest["auth_identity_sha256"]


def test_codex_disabled_account_excluded_from_manifest_and_identity_hash_but_kept_in_runtime(
    tmp_path: Path,
) -> None:
    vault, runtime, _manifest_path, _manifest, binary, digest = _setup_mixed_runtime(tmp_path)
    payload = vault.decrypt()
    codex_names = sorted(
        name for name, item in payload["auth_files"].items() if item["type"] == "codex"
    )
    enabled_name, disabled_name = codex_names
    payload["auth_files"][disabled_name]["disabled"] = True
    vault.encrypt(payload)

    manifest = cpa_runtime.materialize(
        vault=vault,
        runtime_root=runtime,
        output=tmp_path / "manifest-disabled.json",
        binary_path=binary,
        binary_verifier=lambda _p: digest,
        now=1_000_100.0,
    )

    enabled_prefix = _expected_codex_prefix(enabled_name)
    disabled_prefix = _expected_codex_prefix(disabled_name)
    assert manifest["codex"] == {"accounts": {enabled_prefix: enabled_name}}
    assert disabled_prefix not in manifest["codex"]["accounts"]

    # Disabled auth stays on disk with disabled=True and derived prefix for checkpoint.
    disabled_runtime = json.loads(
        (runtime / "auth" / disabled_name).read_text(encoding="utf-8")
    )
    assert disabled_runtime["disabled"] is True
    assert disabled_runtime["prefix"] == disabled_prefix

    expected_identity = hashlib.sha256(
        "\n".join(sorted([*manifest["google"]["accounts"].values(), enabled_name])).encode("utf-8")
    ).hexdigest()
    assert manifest["auth_identity_sha256"] == expected_identity


def test_materialize_rejects_codex_prefix_collision_and_bad_disabled_flag(tmp_path: Path) -> None:
    vault, runtime, _manifest_path, _manifest, binary, digest = _setup_mixed_runtime(tmp_path)
    payload = vault.decrypt()
    codex_name = next(
        name for name, item in payload["auth_files"].items() if item["type"] == "codex"
    )
    payload["auth_files"][codex_name]["disabled"] = "yes"
    vault.encrypt(payload)
    with pytest.raises(cpa_runtime.MaterializeError, match="disabled"):
        cpa_runtime.materialize(
            vault=vault,
            runtime_root=runtime,
            output=tmp_path / "m-bad.json",
            binary_path=binary,
            binary_verifier=lambda _p: digest,
        )

    # Prefix collision with Google prefix must fail closed.
    payload["auth_files"][codex_name]["disabled"] = False
    colliding = _expected_codex_prefix(codex_name)
    google_name = next(iter(payload["google_accounts"].values()))
    payload["google_accounts"] = {colliding: google_name}
    payload["auth_files"][google_name]["prefix"] = colliding
    vault.encrypt(payload)
    with pytest.raises(cpa_runtime.MaterializeError, match="collision"):
        cpa_runtime.materialize(
            vault=vault,
            runtime_root=runtime,
            output=tmp_path / "m-col.json",
            binary_path=binary,
            binary_verifier=lambda _p: digest,
        )


def test_cpa_ops_candidate_wires_both_codex_legs_with_shared_group_and_preserves_legacy_compat(
    tmp_path: Path,
) -> None:
    vault, _runtime, manifest_path, manifest, _binary, _digest = _setup_mixed_runtime(tmp_path)
    # Disable one Codex account and re-materialize to verify only enabled enters candidate.
    payload = vault.decrypt()
    codex_names = sorted(
        name for name, item in payload["auth_files"].items() if item["type"] == "codex"
    )
    payload["auth_files"][codex_names[1]]["disabled"] = True
    vault.encrypt(payload)
    manifest = cpa_runtime.materialize(
        vault=vault,
        runtime_root=Path(manifest["runtime_dir"]),
        output=manifest_path,
        binary_path=Path(manifest["binary_path"]),
        binary_verifier=lambda _p: manifest["binary_sha256"],
    )

    cand_path = _candidate_yaml(tmp_path)
    before_sha = hashlib.sha256(cand_path.read_bytes()).hexdigest()
    result = cpa_ops.candidate(manifest_path, cand_path, before_sha)
    assert result["providers"] == 4

    after = cpa_ops.yaml.safe_load(cand_path.read_text(encoding="utf-8"))
    expected_cliproxy = {
        "group": "codex",
        "accounts": manifest["codex"]["accounts"],
    }
    assert after["providers"]["cliproxy_codex"]["cliproxy"] == expected_cliproxy
    assert after["providers"]["cliproxy_codex_anthropic"]["cliproxy"] == expected_cliproxy

    # Legacy manifest without "codex" leaves Codex cliproxy untouched (no fabricated prefix).
    legacy_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    del legacy_manifest["codex"]
    legacy_manifest_path = tmp_path / "legacy-manifest.json"
    legacy_manifest_path.write_text(json.dumps(legacy_manifest), encoding="utf-8")
    legacy_cand = _candidate_yaml(tmp_path, "legacy.candidate.yaml")
    cpa_ops.candidate(
        legacy_manifest_path,
        legacy_cand,
        hashlib.sha256(legacy_cand.read_bytes()).hexdigest(),
    )
    legacy_after = cpa_ops.yaml.safe_load(legacy_cand.read_text(encoding="utf-8"))
    for pid in cpa_ops.CODEX_PROVIDERS:
        assert "cliproxy" not in legacy_after["providers"][pid]


def test_cpa_ops_candidate_rejects_empty_or_invalid_codex_manifest(tmp_path: Path) -> None:
    _vault, _runtime, manifest_path, manifest, _binary, _digest = _setup_mixed_runtime(tmp_path)
    cand = _candidate_yaml(tmp_path)
    before = cand.read_bytes()
    sha = hashlib.sha256(before).hexdigest()

    for bad_codex in (
        {"accounts": {}},
        {"accounts": {"bad@prefix": "c-1.json"}},
        {"accounts": {"c-1": "../escape.json"}},
        {"accounts": {"c-1": "same.json", "c-2": "same.json"}},
        {"group": "not-codex", "accounts": {"c-1": "c-1.json"}},
        None,
    ):
        mutated = dict(manifest)
        mutated["codex"] = bad_codex
        bad_manifest = tmp_path / "bad-manifest.json"
        bad_manifest.write_text(json.dumps(mutated), encoding="utf-8")
        with pytest.raises(cpa_ops.OpsError):
            cpa_ops.candidate(bad_manifest, cand, sha)
        assert cand.read_bytes() == before

    # _verify_manifest (used by serve) accepts empty codex.accounts (e.g. all disabled).
    empty_manifest = dict(manifest)
    empty_manifest["codex"] = {"accounts": {}}
    cpa_ops._verify_manifest(empty_manifest, Path(manifest["runtime_dir"]).resolve())


def test_checkpoint_access_only_and_full_strip_and_validate_derived_prefix(
    tmp_path: Path,
) -> None:
    now = 1_000_000.0
    vault, runtime, manifest_path, _manifest, binary, digest = _setup_mixed_runtime(
        tmp_path, now=now
    )
    payload = vault.decrypt()
    codex_names = sorted(
        name for name, item in payload["auth_files"].items() if item["type"] == "codex"
    )
    first, second = codex_names
    payload["auth_files"][second]["disabled"] = True
    vault.encrypt(payload)
    cpa_runtime.materialize(
        vault=vault,
        runtime_root=runtime,
        output=manifest_path,
        binary_path=binary,
        binary_verifier=lambda _p: digest,
        now=now + 5,
    )

    # 1. access_only: derived prefix on disk is stripped from vault; legacy writer without
    # prefix is also accepted; disabled flag survives checkpoint.
    first_path = runtime / "auth" / first
    first_doc = json.loads(first_path.read_text(encoding="utf-8"))
    assert first_doc["prefix"] == _expected_codex_prefix(first)
    first_doc["access_token"] = _SECRET_CODEX_ROTATED_ACCESS
    first_doc["expired"] = now + 9000
    first_path.write_text(json.dumps(first_doc), encoding="utf-8")

    second_path = runtime / "auth" / second
    second_doc = json.loads(second_path.read_text(encoding="utf-8"))
    del second_doc["prefix"]  # simulate external refresh-writer dropping derived metadata
    second_path.write_text(json.dumps(second_doc), encoding="utf-8")

    cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, now=now + 20)
    after_access = vault.decrypt()["auth_files"]
    assert "prefix" not in after_access[first]
    assert after_access[first]["access_token"] == _SECRET_CODEX_ROTATED_ACCESS
    assert "prefix" not in after_access[second]
    assert after_access[second]["disabled"] is True

    # Tampered prefix must fail closed without touching vault.
    vault_before = vault.vault_path.read_bytes()
    first_doc["prefix"] = "c-tampered"
    first_path.write_text(json.dumps(first_doc), encoding="utf-8")
    with pytest.raises(cpa_runtime.CheckpointError, match="prefix"):
        cpa_runtime.checkpoint(vault=vault, runtime_root=runtime, now=now + 30)
    assert vault.vault_path.read_bytes() == vault_before

    # Restore valid materialized runtime and handover to full mode.
    cpa_runtime.materialize(
        vault=vault,
        runtime_root=runtime,
        output=manifest_path,
        binary_path=binary,
        binary_verifier=lambda _p: digest,
        now=now + 40,
    )
    source_full = tmp_path / "codex-full"
    source_full.mkdir()
    (source_full / "alpha.json").write_text(
        json.dumps(
            {
                "type": "codex",
                "account_id": "acct-alpha",
                "email": _CODEX_EMAIL_A,
                "prefix": "foreign-old-prefix",
                "access_token": _SECRET_CODEX_FULL_ACCESS,
                "refresh_token": _SECRET_CODEX_FULL_REFRESH,
                "expired": now + 12000,
            }
        ),
        encoding="utf-8",
    )
    (source_full / "beta.json").write_text(
        json.dumps(
            {
                "type": "codex",
                "account_id": "acct-beta",
                "email": _CODEX_EMAIL_B,
                "disabled": True,
                "access_token": _SECRET_CODEX_FULL_ACCESS,
                "refresh_token": _SECRET_CODEX_FULL_REFRESH,
                "expired": now + 12000,
            }
        ),
        encoding="utf-8",
    )
    cpa_runtime.handover_codex(
        vault=vault,
        runtime_root=runtime,
        source_auth_dir=source_full,
        source_port=65534,
        now=now + 50,
    )
    assert "prefix" not in vault.decrypt()["auth_files"][first]
    cpa_runtime.materialize(
        vault=vault,
        runtime_root=runtime,
        output=manifest_path,
        binary_path=binary,
        binary_verifier=lambda _p: digest,
        now=now + 60,
    )

    # 2. full mode: existing refresh-writer rotates tokens while keeping derived prefix.
    full_doc = json.loads(first_path.read_text(encoding="utf-8"))
    assert full_doc["prefix"] == _expected_codex_prefix(first)
    full_doc["access_token"] = _SECRET_CODEX_ROTATED_ACCESS
    full_doc["refresh_token"] = _SECRET_CODEX_ROTATED_REFRESH
    full_doc["expired"] = now + 20000
    first_path.write_text(json.dumps(full_doc), encoding="utf-8")

    # 3. adopt-new in full mode: new official login filename containing email gets opaque
    # derived prefix in manifest["codex"]["accounts"] without exposing email in prefix.
    adopted_name = f"codex-{_CODEX_EMAIL_A}-plus.json"
    (runtime / "auth" / adopted_name).write_text(
        json.dumps(
            {
                "type": "codex",
                "account_id": "acct-gamma",
                "email": "gamma-secret@example.invalid",
                "access_token": _SECRET_CODEX_FULL_ACCESS,
                "refresh_token": _SECRET_CODEX_FULL_REFRESH,
                "expired": now + 20000,
            }
        ),
        encoding="utf-8",
    )

    summary = cpa_runtime.checkpoint(
        vault=vault,
        runtime_root=runtime,
        manifest=manifest_path,
        adopt_new=True,
        now=now + 70,
    )
    assert summary["adopted_codex"] == 1
    full_vault = vault.decrypt()["auth_files"]
    assert full_vault[first]["refresh_token"] == _SECRET_CODEX_ROTATED_REFRESH
    assert "prefix" not in full_vault[first]
    assert "prefix" not in full_vault[adopted_name]

    refreshed_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    adopted_prefix = _expected_codex_prefix(adopted_name)
    assert refreshed_manifest["codex"]["accounts"] == {
        _expected_codex_prefix(first): first,
    }
    assert summary["pending_codex_prefixes"] == 1
    assert "prefix" not in json.loads((runtime / "auth" / adopted_name).read_text())
    # New accounts become precisely routable only after materialization creates their runtime prefix.
    cpa_runtime.materialize(
        vault=vault, runtime_root=runtime, output=manifest_path,
        binary_path=binary, binary_verifier=lambda _p: digest, now=now + 80,
    )
    assert json.loads(manifest_path.read_text())["codex"]["accounts"][adopted_prefix] == adopted_name
    assert "gamma-secret" not in adopted_prefix
    assert _CODEX_EMAIL_A not in adopted_prefix


def test_legacy_routing_rollback_preserves_credentials(tmp_path, monkeypatch):
    vault, runtime, manifest_path, before, binary, digest = _setup_mixed_runtime(tmp_path)
    original = vault.decrypt()
    monkeypatch.setenv("CPA_CODEX_ACCOUNT_ROUTING", "0")
    legacy = cpa_runtime.materialize(
        vault=vault, runtime_root=runtime, output=manifest_path,
        binary_path=binary, binary_verifier=lambda _p: digest,
    )
    assert "codex" not in legacy
    for filename in before["codex"]["accounts"].values():
        assert json.loads((runtime / "auth" / filename).read_text()) == original["auth_files"][filename]
    assert vault.decrypt() == original
    monkeypatch.setenv("CPA_CODEX_ACCOUNT_ROUTING", "1")
    restored = cpa_runtime.materialize(
        vault=vault, runtime_root=runtime, output=manifest_path,
        binary_path=binary, binary_verifier=lambda _p: digest,
    )
    assert restored["codex"] == before["codex"]
