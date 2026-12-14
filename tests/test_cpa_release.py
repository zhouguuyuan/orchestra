"""`staging/cpa_release.py` focused tests using local fake files only, without real CPA/accounts/LLMs.

Positive and negative binding coverage:

* SHA bindings between receipt, manifest, evidence and binary/config.
* Evidence candidate/result/required/cases/identity.
* Candidate cliproxy google.accounts and base_url/port.
* Old aggregate receipts, fake PASS, not_run, duplicate cases and FAIL receipts cannot bypass checks.
* Ordinary candidates without cliproxy retain historical behavior.
* stage.sh gates in reduced fixtures without .venv/helpers: ordinary candidates still promote,
  containing `cliproxy:` must fail explicitly without rewriting live.
* Failures expose stable categories, never configuration contents or keys.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from test_staging_promote import stage_code_sha

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "staging"))

import cpa_release as cr  # noqa: E402

GOOGLE = {"g1": "google-1.json", "g2": "google-2.json"}
CODEX = {"c1": "codex-1.json"}
CONFIG_BODY = b"server:\n  management:\n    secret-key: topsecret-value\n"
BINARY_BODY = b"fake-cpa-binary-v1"
PORT = 18317


# --------------------------------------------------------------------------- Fixtures


def sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha_file(path: Path) -> str:
    return sha_bytes(path.read_bytes())


def write_world(
    tmp_path: Path,
    *,
    candidate_google: dict[str, str] = GOOGLE,
    candidate_google_secondary: dict[str, str] | None = None,
    manifest_google: dict[str, str] = GOOGLE,
    manifest_exclusions: dict[str, list[str]] | None = None,
    provider_port: int = PORT,
    with_cliproxy: bool = True,
) -> dict:
    binary = tmp_path / "cpa-binary"
    binary.write_bytes(BINARY_BODY)
    config = tmp_path / "runtime-config.yaml"
    config.write_bytes(CONFIG_BODY)
    config.chmod(0o600)

    if manifest_exclusions is None:
        manifest_exclusions = {prefix: [] for prefix in manifest_google}
    secondary_google = (
        candidate_google if candidate_google_secondary is None
        else candidate_google_secondary
    )

    manifest = {
        "schema_version": 1,
        "binary_path": str(binary),
        "binary_sha256": sha_file(binary),
        "runtime_dir": str(tmp_path),
        "config_path": str(config),
        "config_sha256": sha_file(config),
        "port": PORT,
        "google": {
            "group": "google",
            "accounts": dict(manifest_google),
            "model_exclusions": {
                prefix: list(models) for prefix, models in manifest_exclusions.items()
            },
        },
        "codex": {"accounts": dict(CODEX)},
        "codex_mode": "access_only",
        "auth_identity_sha256": "a" * 64,
        "created_at": "2026-11-07T00:00:00Z",
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    def provider(adapter: str, model: str, cliproxy: dict | None, port: int = provider_port) -> dict:
        spec = {
            "adapter": adapter,
            "billing": "plan",
            "base_url": f"http://127.0.0.1:{port}",
            "api_key_env": "FAKE_CLIPROXY_KEY",
            "models": {model: {}},
        }
        if cliproxy is not None:
            spec["cliproxy"] = cliproxy
        return spec

    providers = {
        "gemini_primary": provider(
            "anthropic", "gemini-x",
            {"group": "google:gemini-x", "accounts": dict(candidate_google)},
        ),
        "gemini_secondary": provider(
            "openai_compatible", "gemini-y",
            {"group": "google:gemini-y", "accounts": dict(secondary_google)},
        ),
        "codex_primary": provider(
            "openai_compatible", "gpt-a", {"group": "codex", "accounts": dict(CODEX)}
        ),
        "codex_secondary": provider(
            "anthropic", "gpt-b", {"group": "codex", "accounts": dict(CODEX)}
        ),
    }
    if not with_cliproxy:
        providers = {
            "plain_a": {
                "adapter": "anthropic",
                "billing": "plan",
                "models": {"claude-x": {}},
            }
        }
    raw = {"providers": providers, "model_aliases": {"smart-cc": ["gemini_primary/gemini-x"]}}
    candidate = tmp_path / "candidate.yaml"
    candidate.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return {
        "candidate": candidate,
        "binary": binary,
        "config": config,
        "manifest": manifest_path,
        "manifest_obj": manifest,
    }


def make_evidence(
    world: dict,
    *,
    drop_required_index: int | None = None,
    case_mutation: tuple[int, dict] | None = None,
    result: str = "PASS",
    duplicate_case: bool = False,
) -> Path:
    candidate = world["candidate"]
    raw = yaml.safe_load(candidate.read_text(encoding="utf-8"))
    required: list[dict] = []
    cases: list[dict] = []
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
    if drop_required_index is not None:
        required.pop(drop_required_index)
    if case_mutation is not None:
        index, patch = case_mutation
        cases[index].update(patch)
    if duplicate_case and cases:
        cases.append(dict(cases[0]))

    manifest_obj = json.loads(world["manifest"].read_text(encoding="utf-8"))
    evidence = {
        "candidate_sha256": sha_file(candidate),
        "required": required,
        "excluded_by_policy": [],
        "cases": cases,
        "result": result,
        "cpa_manifest": {
            "sha256": sha_file(world["manifest"]),
            "binary_sha256": manifest_obj["binary_sha256"],
            "config_sha256": manifest_obj["config_sha256"],
            "port": manifest_obj["port"],
        },
    }
    path = world["candidate"].parent / "evidence.json"
    path.write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    return path


def make_receipt(world: dict, evidence: Path, *, result: str = "PASS", legacy: bool = False) -> Path:
    lines = [
        f"candidate={world['candidate']}",
        f"candidate_sha256={sha_file(world['candidate'])}",
        f"code_sha256={'c' * 64}",
        "at=2026-11-07T00:00:00+00:00",
        "aliases=smart-cc",
        "alias smart-cc=PASS protocol=anthropic provider=gemini_primary reason=",
    ]
    if not legacy:
        lines += [
            "cpa_verify=PASS",
            "cpa_binding=PASS",
            f"cpa_manifest={world['manifest']}",
            f"cpa_manifest_sha256={sha_file(world['manifest'])}",
            f"cpa_evidence={evidence}",
            f"cpa_evidence_sha256={sha_file(evidence)}",
        ]
    lines.append(f"RESULT={result}")
    path = world["candidate"].parent / "receipt.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def sealed(world: dict, **evidence_kwargs) -> tuple[Path, Path]:
    evidence = make_evidence(world, **evidence_kwargs)
    receipt = make_receipt(world, evidence)
    return evidence, receipt


def category(excinfo: pytest.ExceptionInfo) -> str:
    return excinfo.value.category


# --------------------------------------------------------------------------- Positive cases


def test_positive_receipt_binding(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    evidence, receipt = sealed(world)
    cr.check_receipt(world["candidate"], receipt)
    assert cr.main(["check", "--candidate", str(world["candidate"]), "--receipt", str(receipt)]) == 0
    assert cr.needs_cpa(world["candidate"]) is True
    assert cr.main(["needs-cpa", "--candidate", str(world["candidate"])]) == 0


def test_plain_candidate_does_not_require_cpa(tmp_path: Path) -> None:
    world = write_world(tmp_path, with_cliproxy=False)
    assert cr.needs_cpa(world["candidate"]) is False
    assert cr.main(["needs-cpa", "--candidate", str(world["candidate"])]) == 3


# --------------------------------------------------------------------------- File digests


def test_config_changed_turns_red(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    _evidence, receipt = sealed(world)
    world["config"].write_bytes(CONFIG_BODY + b"# rotated\n")
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "config_sha_mismatch"
    assert "topsecret-value" not in str(excinfo.value)


def test_binary_changed_turns_red(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    _evidence, receipt = sealed(world)
    world["binary"].write_bytes(b"replaced-binary")
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "binary_sha_mismatch"


def test_manifest_changed_turns_red(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    _evidence, receipt = sealed(world)
    obj = json.loads(world["manifest"].read_text(encoding="utf-8"))
    obj["created_at"] = "2026-11-08T00:00:00Z"
    world["manifest"].write_text(json.dumps(obj), encoding="utf-8")
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "receipt_sha_mismatch"


def test_evidence_changed_turns_red(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    evidence, receipt = sealed(world)
    obj = json.loads(evidence.read_text(encoding="utf-8"))
    obj["cases"][0]["visible_text"] = "tampered"
    evidence.write_text(json.dumps(obj), encoding="utf-8")
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "receipt_sha_mismatch"


def test_evidence_candidate_mismatch(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    evidence, _receipt = sealed(world)
    obj = json.loads(evidence.read_text(encoding="utf-8"))
    obj["candidate_sha256"] = "0" * 64
    evidence.write_text(json.dumps(obj), encoding="utf-8")
    receipt = make_receipt(world, evidence)  # re-seal evidence sha, keep old candidate sha
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "evidence_candidate_mismatch"


def test_candidate_changed_after_receipt(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    _evidence, receipt = sealed(world)
    world["candidate"].write_text(
        world["candidate"].read_text(encoding="utf-8") + "# changed\n", encoding="utf-8"
    )
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "receipt_candidate_mismatch"


# --------------------------------------------------------------------------- Case criteria


def test_required_missing_turns_red(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    evidence, receipt = sealed(world, drop_required_index=0)
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "evidence_required_missing"


def test_required_case_fail_turns_red(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    _evidence, receipt = sealed(world, case_mutation=(0, {"status": "fail", "ok": False, "error": "http_500"}))
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "evidence_required_not_pass"


def test_required_case_not_run_turns_red(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    _evidence, receipt = sealed(world, case_mutation=(1, {"status": "not_run", "ok": False}))
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "evidence_not_run"


def test_wrong_observed_model_turns_red(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    _evidence, receipt = sealed(world, case_mutation=(0, {"observed_model": "other-model"}))
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "evidence_identity_mismatch"


def test_wrong_observed_provider_turns_red(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    _evidence, receipt = sealed(world, case_mutation=(0, {"observed_provider": "other-provider"}))
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "evidence_identity_mismatch"


def test_duplicate_case_turns_red(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    _evidence, receipt = sealed(world, duplicate_case=True)
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "evidence_invalid"


def test_evidence_result_fail_turns_red(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    _evidence, receipt = sealed(world, result="FAIL")
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "evidence_result_not_pass"


def test_degraded_upstream_quota_evidence_is_accepted(tmp_path: Path) -> None:
    """Required legs exhausted upstream are degraded: binding is allowed, but failure readings must remain."""
    world = write_world(tmp_path)
    _evidence, receipt = sealed(
        world,
        result="PASS_WITH_DEGRADED",
        case_mutation=(0, {
            "status": "degraded",
            "ok": False,
            "observed_provider": None,
            "observed_model": None,
            "error": "http_503",
        }),
    )
    cr.check_receipt(world["candidate"], receipt)


def test_degraded_case_with_non_quota_error_still_turns_red(tmp_path: Path) -> None:
    """Degraded is not a blanket exemption: errors outside 429/502/503 must fail the gate."""
    world = write_world(tmp_path)
    _evidence, receipt = sealed(
        world,
        result="PASS_WITH_DEGRADED",
        case_mutation=(0, {
            "status": "degraded",
            "ok": False,
            "observed_provider": None,
            "observed_model": None,
            "error": "invalid_json",
        }),
    )
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "evidence_required_not_pass"


# --------------------------------------------------------------------------- cliproxy bindings


def test_wrong_provider_port_turns_red(tmp_path: Path) -> None:
    world = write_world(tmp_path, provider_port=PORT + 1)
    _evidence, receipt = sealed(world)
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "cliproxy_base_url_mismatch"


def test_google_accounts_mismatch_turns_red(tmp_path: Path) -> None:
    world = write_world(tmp_path, candidate_google={"g9": "google-9.json"})
    _evidence, receipt = sealed(world)
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "cliproxy_accounts_mismatch"


def test_model_exclusions_recomputed_per_leg_is_accepted(tmp_path: Path) -> None:
    """g1 excludes gemini-x, so that leg binds only g2; another leg may still bind g1 and g2."""
    world = write_world(
        tmp_path,
        manifest_exclusions={"g1": ["gemini-x"], "g2": []},
        candidate_google={"g2": "google-2.json"},
        candidate_google_secondary=dict(GOOGLE),
    )
    evidence, receipt = sealed(world)
    cr.check_receipt(world["candidate"], receipt)
    assert cr.main([
        "check", "--candidate", str(world["candidate"]),
        "--manifest", str(world["manifest"]), "--evidence", str(evidence),
    ]) == 0


def test_leg_with_model_excluded_account_turns_red(tmp_path: Path) -> None:
    """Reject an account excluding the leg model, even when its prefix appears in accounts."""
    world = write_world(
        tmp_path,
        manifest_exclusions={"g1": ["gemini-x"], "g2": []},
        candidate_google=dict(GOOGLE),
        candidate_google_secondary={"g2": "google-2.json"},
    )
    _evidence, receipt = sealed(world)
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "cliproxy_accounts_mismatch"
    assert "exclusion" in str(excinfo.value)
    assert "topsecret-value" not in str(excinfo.value)


def test_disabled_prefix_in_leg_mapping_turns_red(tmp_path: Path) -> None:
    """Disabled accounts are absent from manifest.accounts; a candidate containing their prefix is inconsistent."""
    world = write_world(
        tmp_path,
        manifest_exclusions={"g1": [], "g2": []},
        candidate_google={
            "g1": "google-1.json",
            "g2": "google-2.json",
            "g-disabled": "google-disabled.json",
        },
        candidate_google_secondary=dict(GOOGLE),
    )
    _evidence, receipt = sealed(world)
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "cliproxy_accounts_mismatch"
    assert "disabled" in str(excinfo.value)


def test_leg_with_no_eligible_account_turns_red(tmp_path: Path) -> None:
    """A nonempty mapping cannot pass when no manifest account provides the model."""
    world = write_world(
        tmp_path,
        manifest_exclusions={"g1": ["gemini-x"], "g2": ["gemini-x"]},
        candidate_google={"g1": "google-1.json"},
        candidate_google_secondary=dict(GOOGLE),
    )
    _evidence, receipt = sealed(world)
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "cliproxy_accounts_mismatch"
    assert "No manifest account" in str(excinfo.value)


def test_manifest_without_model_exclusions_turns_red(tmp_path: Path) -> None:
    """Reject missing explicit manifest exclusions; absence never means no exclusions."""
    world = write_world(tmp_path)
    obj = json.loads(world["manifest"].read_text(encoding="utf-8"))
    del obj["google"]["model_exclusions"]
    world["manifest"].write_text(json.dumps(obj, indent=2), encoding="utf-8")
    evidence = make_evidence(world)
    receipt = make_receipt(world, evidence)

    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "manifest_field_invalid"


# --------------------------------------------------------------------------- Receipt shape


def test_legacy_aggregate_receipt_rejected(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    evidence = make_evidence(world)
    receipt = make_receipt(world, evidence, legacy=True)
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "receipt_legacy"


def test_fail_receipt_cannot_bypass(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    evidence = make_evidence(world)
    receipt = make_receipt(world, evidence, result="FAIL")
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "receipt_result_not_pass"


def test_ambiguous_receipt_rejected(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    evidence = make_evidence(world)
    receipt = make_receipt(world, evidence)
    receipt.write_text(
        receipt.read_text(encoding="utf-8").replace(
            "RESULT=PASS", f"cpa_evidence={evidence}\nRESULT=PASS"
        ),
        encoding="utf-8",
    )
    with pytest.raises(cr.BindingError) as excinfo:
        cr.check_receipt(world["candidate"], receipt)
    assert category(excinfo) == "receipt_ambiguous"


def test_cli_usage_error(tmp_path: Path) -> None:
    world = write_world(tmp_path)
    assert cr.main(["check", "--candidate", str(world["candidate"])]) == 2


# --------------------------------------------------------------------------- stage.sh gate: reduced fixtures


STAGE_SH = ROOT / "docs" / "archive" / "legacy-stage.sh.txt"

PLAIN_CANDIDATE = """\
providers:
  plain_a:
    adapter: anthropic
    billing: plan
    models:
      claude-x: {}
model_aliases:
  smart-cc:
    - plain_a/claude-x
"""

CLIPROXY_CANDIDATE = """\
providers:
  gemini_primary:
    adapter: anthropic
    billing: plan
    base_url: http://127.0.0.1:18317
    models:
      gemini-x: {}
    cliproxy:
      group: google
      accounts:
        g1: google-1.json
model_aliases:
  smart-cc:
    - gemini_primary/gemini-x
"""

COMMENTED_CANDIDATE = PLAIN_CANDIDATE + "# cliproxy: comment only; must not trigger the CPA gate\n"


@pytest.fixture
def trimmed_stage(tmp_path: Path) -> dict:
    """Minimal isolated fixture: copy only stage.sh, without .venv / cpa_release.py / cpa_verify.py.

    Reproduce `tests/test_staging_promote.py` the reduced fixture without changing that file.
    """

    stage_dir = tmp_path / "staging"
    results = stage_dir / "results"
    results.mkdir(parents=True)
    script = stage_dir / "stage.sh"
    script.write_bytes(STAGE_SH.read_bytes())

    candidate = stage_dir / "providers.candidate.yaml"
    live = tmp_path / "config" / "providers.live.yaml"
    live.parent.mkdir()
    live.write_text("original\n", encoding="utf-8")

    code = tmp_path / "orchestra" / "stub.py"
    code.parent.mkdir()
    code.write_text("# stub\n", encoding="utf-8")

    gw = tmp_path / "gw.sh"
    gw.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    gw.chmod(0o700)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    curl.chmod(0o700)

    return {
        "root": tmp_path,
        "script": script,
        "candidate": candidate,
        "results": results,
        "live": live,
        "code": code,
        "bin": bin_dir,
    }


def arm_gate(staging: dict, body: str) -> None:
    """Write a candidate and synthetic accept/verify PASS receipts bound to current candidate/code hashes."""

    candidate = staging["candidate"]
    candidate.write_text(body, encoding="utf-8")
    code_sha = stage_code_sha(staging["script"])
    candidate_sha = sha_file(candidate)
    for kind in ("accept", "verify"):
        (staging["results"] / f"{kind}-20261107-000000.txt").write_text(
            f"candidate_sha256={candidate_sha}\ncode_sha256={code_sha}\nRESULT=PASS\n",
            encoding="utf-8",
        )


def run_promote(staging: dict, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PATH": f"{staging['bin']}:{os.environ['PATH']}"}
    return subprocess.run(
        ["bash", str(staging["script"]), "promote", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_trimmed_fixture_plain_candidate_keeps_old_gate_path(trimmed_stage: dict) -> None:
    """A helper-free fixture still promotes ordinary candidates through the old path: regression control for exit 127."""

    arm_gate(trimmed_stage, PLAIN_CANDIDATE)
    result = run_promote(trimmed_stage)
    assert result.returncode == 0, result.stdout + result.stderr
    assert trimmed_stage["live"].read_text(encoding="utf-8") == PLAIN_CANDIDATE
    assert "127" not in result.stderr


def test_trimmed_fixture_cliproxy_comment_does_not_trigger_cpa_gate(trimmed_stage: dict) -> None:
    """Appearing only in comments, `cliproxy:` is not a provider key; historical gate behavior remains unchanged."""

    arm_gate(trimmed_stage, COMMENTED_CANDIDATE)
    result = run_promote(trimmed_stage)
    assert result.returncode == 0, result.stdout + result.stderr
    assert trimmed_stage["live"].read_text(encoding="utf-8") == COMMENTED_CANDIDATE


def test_trimmed_fixture_cliproxy_candidate_hard_fails_without_python(trimmed_stage: dict) -> None:
    """A cliproxy candidate without .venv must fail explicitly, not with 127, and never write live."""

    arm_gate(trimmed_stage, CLIPROXY_CANDIDATE)
    result = run_promote(trimmed_stage)
    assert result.returncode == 3
    assert trimmed_stage["live"].read_text(encoding="utf-8") == "original\n"
    assert not list(trimmed_stage["results"].glob("promotion-*.txt"))
    assert "127" not in result.stderr
    assert "cliproxy" in result.stderr
    assert "Next step" in result.stderr


def test_trimmed_fixture_cliproxy_candidate_hard_fails_without_helper(trimmed_stage: dict) -> None:
    """A missing helper with executable Python must also fail hard and identify its recovery location."""

    python = trimmed_stage["root"] / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python.chmod(0o700)

    arm_gate(trimmed_stage, CLIPROXY_CANDIDATE)
    result = run_promote(trimmed_stage)
    assert result.returncode == 3
    assert trimmed_stage["live"].read_text(encoding="utf-8") == "original\n"
    assert not list(trimmed_stage["results"].glob("promotion-*.txt"))
    assert "cpa_release.py" in result.stderr
    assert "Next step" in result.stderr
