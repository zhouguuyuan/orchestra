"""Independent external Sub release scope for SeatMux/Gemini 4 Hydrogen; synthetic fixtures/tmp_path only."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
import yaml

from orchestra.external_sub import MODEL, ExternalSub

REPO_ROOT = Path(__file__).resolve().parents[1]
RELEASE_HELPER_PATH = REPO_ROOT / "staging" / "external_sub_release.py"
EXPECTED_RESPONSE = "SEATMUX_EXTERNAL_SUB_OK"


def _load_release_module():
    spec = importlib.util.spec_from_file_location("external_sub_release", RELEASE_HELPER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _base_config() -> dict:
    return {
        "providers": {
            "primary": {
                "type": "openai",
                "base_url": "https://example.invalid/v1",
                "api_key": "synthetic-key",
            }
        },
        "model_aliases": {
            "smart-cc": {
                "protocol": "anthropic",
                "targets": [{"provider": "primary", "model": "synthetic-model"}],
            }
        },
        "settings": {
            "request_timeout": 60,
        },
    }


def _valid_external_sub() -> dict:
    return {
        "executable": "/opt/synthetic/bin/seatmux",
        "home": "/var/lib/synthetic/seatmux",
        "model": MODEL,
        "timeout": 120,
    }


def _synthetic_receipt(**overrides) -> dict:
    receipt = {
        "status": "success",
        "agent": "antigravity",
        "model": MODEL,
        "requested_model": MODEL,
        "served_model": None,
        "native_cli": "agy",
        "channel": "seatmux",
        "account": "synthetic-account-1",
        "native_exit_code": 0,
        "seatmux_exit_code": 0,
        "response": EXPECTED_RESPONSE,
    }
    receipt.update(overrides)
    return receipt


def _write_yaml(path: Path, data: dict) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


@pytest.fixture
def release_mod():
    return _load_release_module()


@pytest.fixture
def scoped_pair(tmp_path: Path):
    live_data = _base_config()
    cand_data = {**_base_config(), "external_sub": _valid_external_sub()}
    live = _write_yaml(tmp_path / "providers.live.yaml", live_data)
    candidate = _write_yaml(tmp_path / "providers.candidate.yaml", cand_data)
    evidence = tmp_path / "external-sub-evidence.json"
    return candidate, live, evidence, "cand-sha-synthetic", "code-sha-synthetic"


def test_check_scope_accepts_only_external_sub_change(release_mod, scoped_pair):
    candidate, live, _, _, _ = scoped_pair
    spec = release_mod.check_scope(candidate, live)
    assert isinstance(spec, ExternalSub)
    assert spec == ExternalSub(
        executable="/opt/synthetic/bin/seatmux",
        home="/var/lib/synthetic/seatmux",
        timeout=120.0,
    )


@pytest.mark.parametrize(
    "section",
    ["providers", "model_aliases", "aliases", "settings"],
)
def test_check_scope_rejects_any_http_config_change(release_mod, tmp_path: Path, section: str):
    live_data = _base_config()
    if section == "aliases":
        live_data["aliases"] = {"smart": "primary"}
    cand_data = {**_base_config(), "external_sub": _valid_external_sub()}
    if section == "providers":
        cand_data["providers"]["primary"]["base_url"] = "https://changed.invalid/v1"
    elif section == "model_aliases":
        cand_data["model_aliases"]["smart-cc"]["targets"][0]["model"] = "changed-model"
    elif section == "aliases":
        cand_data["aliases"] = {"smart": "changed-provider"}
    elif section == "settings":
        cand_data["settings"]["request_timeout"] = 90

    live = _write_yaml(tmp_path / "live.yaml", live_data)
    candidate = _write_yaml(tmp_path / "candidate.yaml", cand_data)
    with pytest.raises(ValueError):
        release_mod.check_scope(candidate, live)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda d: d.pop("external_sub", None),
        lambda d: d["external_sub"].__setitem__("model", "gemini-4-hydrogen-high"),
        lambda d: d["external_sub"].__setitem__("extra_unknown", "nope"),
        lambda d: d["external_sub"].pop("timeout"),
        lambda d: d["external_sub"].__setitem__("executable", "relative/seatmux"),
        lambda d: d["external_sub"].__setitem__("home", "relative/home"),
        lambda d: d["external_sub"].__setitem__("timeout", True),
    ],
)
def test_check_scope_rejects_invalid_external_sub_config(release_mod, tmp_path: Path, mutator):
    live = _write_yaml(tmp_path / "live.yaml", _base_config())
    cand_data = {**_base_config(), "external_sub": _valid_external_sub()}
    mutator(cand_data)
    candidate = _write_yaml(tmp_path / "candidate.yaml", cand_data)
    with pytest.raises(ValueError):
        release_mod.check_scope(candidate, live)


def test_verify_calls_run_external_sub_once_and_writes_proof(
    release_mod, scoped_pair, monkeypatch: pytest.MonkeyPatch
):
    candidate, live, evidence, cand_sha, code_sha = scoped_pair
    calls = []
    synthetic = _synthetic_receipt(served_model=None, response=f" {EXPECTED_RESPONSE}\n")

    def fake_run(spec, prompt, cwd):
        calls.append((spec, prompt, cwd))
        return synthetic, 0, ""

    monkeypatch.setattr(release_mod, "run_external_sub", fake_run)
    result = release_mod.verify(candidate, live, evidence, cand_sha, code_sha)

    assert len(calls) == 1
    assert calls[0][1] == release_mod.PROMPT
    assert result == synthetic

    payload = json.loads(evidence.read_text(encoding="utf-8"))
    assert payload == {
        "scope": "external-sub",
        "candidate_sha256": cand_sha,
        "code_sha256": code_sha,
        "result": synthetic,
    }
    assert payload["result"]["served_model"] is None

    # Produced proof must pass check_evidence.
    release_mod.check_evidence(candidate, live, evidence, cand_sha, code_sha)


@pytest.mark.parametrize(
    ("receipt_overrides", "exit_code"),
    [
        ({"status": "error", "seatmux_exit_code": 1, "error": {"code": "failed"}}, 1),
        ({"status": "error", "native_exit_code": 2}, 0),
        ({"response": "UNEXPECTED_OUTPUT"}, 0),
    ],
)
def test_verify_saves_real_result_and_does_not_retry_on_failure(
    release_mod,
    scoped_pair,
    monkeypatch: pytest.MonkeyPatch,
    receipt_overrides: dict,
    exit_code: int,
):
    candidate, live, evidence, cand_sha, code_sha = scoped_pair
    calls = []
    failing_receipt = _synthetic_receipt(**receipt_overrides)

    def fake_run(spec, prompt, cwd):
        calls.append((spec, prompt, cwd))
        return failing_receipt, exit_code, "synthetic diagnostic"

    monkeypatch.setattr(release_mod, "run_external_sub", fake_run)
    with pytest.raises(ValueError):
        release_mod.verify(candidate, live, evidence, cand_sha, code_sha)

    assert len(calls) == 1
    assert evidence.is_file()
    payload = json.loads(evidence.read_text(encoding="utf-8"))
    assert payload["scope"] == "external-sub"
    assert payload["candidate_sha256"] == cand_sha
    assert payload["code_sha256"] == code_sha
    assert payload["result"] == failing_receipt


def test_check_evidence_rejects_missing_proof(release_mod, scoped_pair):
    candidate, live, evidence, cand_sha, code_sha = scoped_pair
    with pytest.raises(OSError):
        release_mod.check_evidence(candidate, live, evidence, cand_sha, code_sha)


def test_check_evidence_rejects_stale_hashes_and_scope_mismatch(release_mod, scoped_pair):
    candidate, live, evidence, cand_sha, code_sha = scoped_pair
    proof = {
        "scope": "external-sub",
        "candidate_sha256": cand_sha,
        "code_sha256": code_sha,
        "result": _synthetic_receipt(),
    }

    for bad_payload in (
        {**proof, "candidate_sha256": "stale-candidate-sha"},
        {**proof, "code_sha256": "stale-code-sha"},
        {**proof, "scope": "cpa"},
    ):
        evidence.write_text(json.dumps(bad_payload), encoding="utf-8")
        with pytest.raises(ValueError):
            release_mod.check_evidence(candidate, live, evidence, cand_sha, code_sha)


@pytest.mark.parametrize(
    "bad_fields",
    [
        {"status": "error"},
        {"agent": "other-agent"},
        {"model": "gemini-4-hydrogen-high"},
        {"requested_model": "gemini-4-hydrogen-high"},
        {"native_cli": "claude"},
        {"channel": "cpa"},
        {"native_exit_code": 1},
        {"seatmux_exit_code": 1},
        {"native_exit_code": False},
        {"response": "WRONG_MARKER"},
    ],
)
def test_check_evidence_rejects_invalid_or_failed_result(
    release_mod, scoped_pair, bad_fields: dict
):
    candidate, live, evidence, cand_sha, code_sha = scoped_pair
    proof = {
        "scope": "external-sub",
        "candidate_sha256": cand_sha,
        "code_sha256": code_sha,
        "result": _synthetic_receipt(**bad_fields),
    }
    evidence.write_text(json.dumps(proof), encoding="utf-8")
    with pytest.raises(ValueError):
        release_mod.check_evidence(candidate, live, evidence, cand_sha, code_sha)
