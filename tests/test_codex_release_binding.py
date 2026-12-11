"""Focused tests for Codex `cliproxy` release binding in `staging/cpa_release.py`.

Uses local temporary files only (no real CPA/accounts/LLM, no test execution here).
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "staging") not in sys.path:
    sys.path.insert(0, str(ROOT / "staging"))

import cpa_release as cr  # noqa: E402

GOOGLE = {"g-alpha": "g-alpha.json"}
CODEX = {"c-alpha": "c-alpha.json", "c-beta": "c-beta.json"}
CONFIG_BODY = b"server:\n  management:\n    secret-key: topsecret-value\n"
BINARY_BODY = b"fake-cpa-binary-v1"
PORT = 18317


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha_file(path: Path) -> str:
    return _sha_bytes(path.read_bytes())


def _write_codex_world(
    tmp_path: Path,
    *,
    manifest_codex: dict | None = None,
    include_manifest_codex: bool = True,
    candidate_codex_primary: dict[str, str] | None = None,
    candidate_codex_secondary: dict[str, str] | None = None,
    include_codex_cliproxy: bool = True,
) -> dict:
    binary = tmp_path / "cpa-binary"
    binary.write_bytes(BINARY_BODY)
    config = tmp_path / "runtime-config.yaml"
    config.write_bytes(CONFIG_BODY)
    config.chmod(0o600)

    manifest: dict = {
        "schema_version": 1,
        "binary_path": str(binary),
        "binary_sha256": _sha_file(binary),
        "runtime_dir": str(tmp_path),
        "config_path": str(config),
        "config_sha256": _sha_file(config),
        "port": PORT,
        "google": {
            "group": "google",
            "accounts": dict(GOOGLE),
            "model_exclusions": {prefix: [] for prefix in GOOGLE},
        },
        "codex_mode": "access_only",
        "auth_identity_sha256": "a" * 64,
        "created_at": "2026-11-11T00:00:00Z",
    }
    if include_manifest_codex:
        manifest["codex"] = (
            manifest_codex
            if manifest_codex is not None
            else {"accounts": dict(CODEX)}
        )

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    primary_accounts = dict(CODEX) if candidate_codex_primary is None else dict(candidate_codex_primary)
    secondary_accounts = (
        dict(CODEX) if candidate_codex_secondary is None else dict(candidate_codex_secondary)
    )

    def _provider(adapter: str, model: str, cliproxy: dict | None) -> dict:
        spec = {
            "adapter": adapter,
            "billing": "plan",
            "base_url": f"http://127.0.0.1:{PORT}",
            "api_key_env": "FAKE_CLIPROXY_KEY",
            "models": {model: {}},
        }
        if cliproxy is not None:
            spec["cliproxy"] = cliproxy
        return spec

    providers = {
        "gemini_primary": _provider(
            "anthropic",
            "gemini-x",
            {"group": "google:gemini-x", "accounts": dict(GOOGLE)},
        ),
        "codex_primary": _provider(
            "openai_compatible",
            "gpt-a",
            {"group": "codex", "accounts": primary_accounts} if include_codex_cliproxy else None,
        ),
        "codex_secondary": _provider(
            "anthropic",
            "gpt-b",
            {"group": "codex", "accounts": secondary_accounts} if include_codex_cliproxy else None,
        ),
    }
    candidate = tmp_path / "candidate.yaml"
    candidate.write_text(
        yaml.safe_dump({"providers": providers, "model_aliases": {}}, sort_keys=False),
        encoding="utf-8",
    )
    return {
        "candidate": candidate,
        "manifest": manifest_path,
        "manifest_obj": manifest,
    }


def _write_evidence(world: dict) -> Path:
    raw = yaml.safe_load(world["candidate"].read_text(encoding="utf-8"))
    required = []
    cases = []
    for pid, spec in raw["providers"].items():
        protocol = "anthropic" if spec["adapter"] == "anthropic" else "openai"
        for model in spec["models"]:
            for stream in (False, True):
                desc = {"provider": pid, "model": model, "protocol": protocol, "stream": stream}
                required.append(dict(desc))
                cases.append(
                    {
                        **desc,
                        "status": "pass",
                        "observed_provider": pid,
                        "observed_model": model,
                        "visible_text": "OK",
                        "terminated": True,
                        "ok": True,
                        "error": "",
                    }
                )
    manifest_obj = world["manifest_obj"]
    evidence = {
        "candidate_sha256": _sha_file(world["candidate"]),
        "result": "PASS",
        "cpa_manifest": {
            "sha256": _sha_file(world["manifest"]),
            "binary_sha256": manifest_obj["binary_sha256"],
            "config_sha256": manifest_obj["config_sha256"],
            "port": PORT,
        },
        "required": required,
        "cases": cases,
    }
    path = world["candidate"].parent / "evidence.json"
    path.write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    return path


def test_codex_cliproxy_binding_passes_when_accounts_align_exactly(tmp_path: Path) -> None:
    world = _write_codex_world(tmp_path)
    evidence = _write_evidence(world)
    cr.check_binding(world["candidate"], world["manifest"], evidence)


def test_codex_cliproxy_blocks_when_manifest_codex_missing(tmp_path: Path) -> None:
    world = _write_codex_world(tmp_path, include_manifest_codex=False)
    evidence = _write_evidence(world)
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_binding(world["candidate"], world["manifest"], evidence)
    assert excinfo.value.category == "manifest_codex_missing"


def test_legacy_candidate_without_codex_group_remains_compatible_without_manifest_codex(
    tmp_path: Path,
) -> None:
    world = _write_codex_world(
        tmp_path,
        include_manifest_codex=False,
        include_codex_cliproxy=False,
    )
    evidence = _write_evidence(world)
    cr.check_binding(world["candidate"], world["manifest"], evidence)


@pytest.mark.parametrize(
    "mutated_accounts",
    [
        {"c-alpha": "c-alpha.json"},
        {"c-alpha": "c-alpha.json", "c-beta": "c-beta.json", "c-disabled": "c-disabled.json"},
        {"c-alpha": "c-beta.json", "c-beta": "c-alpha.json"},
    ],
)
def test_codex_cliproxy_blocks_account_mismatch_on_either_leg(
    tmp_path: Path, mutated_accounts: dict[str, str]
) -> None:
    world = _write_codex_world(tmp_path, candidate_codex_secondary=mutated_accounts)
    evidence = _write_evidence(world)
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_binding(world["candidate"], world["manifest"], evidence)
    assert excinfo.value.category == "cliproxy_accounts_mismatch"


@pytest.mark.parametrize(
    "bad_candidate_accounts",
    [
        {},
        {"bad@prefix": "c-alpha.json"},
        {"c-alpha": "../escape.json"},
        {"c-alpha": "c-same.json", "c-beta": "c-same.json"},
    ],
)
def test_codex_cliproxy_rejects_invalid_candidate_account_structure(
    tmp_path: Path, bad_candidate_accounts: dict[str, str]
) -> None:
    world = _write_codex_world(
        tmp_path,
        candidate_codex_primary=bad_candidate_accounts,
        candidate_codex_secondary=bad_candidate_accounts,
    )
    evidence = _write_evidence(world)
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_binding(world["candidate"], world["manifest"], evidence)
    assert excinfo.value.category == "candidate_invalid"


@pytest.mark.parametrize(
    "bad_manifest_codex",
    [
        {"accounts": {}},
        {"accounts": {"bad@prefix": "c-alpha.json"}},
        {"accounts": {"c-alpha": "sub/c-alpha.json"}},
        {"accounts": {"c-alpha": "same.json", "c-beta": "same.json"}},
        {"group": "not-codex", "accounts": dict(CODEX)},
        "not-a-mapping",
    ],
)
def test_codex_cliproxy_rejects_invalid_manifest_codex(
    tmp_path: Path, bad_manifest_codex
) -> None:
    world = _write_codex_world(tmp_path, manifest_codex=bad_manifest_codex)
    evidence = _write_evidence(world)
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_binding(world["candidate"], world["manifest"], evidence)
    assert excinfo.value.category == "manifest_field_invalid"
