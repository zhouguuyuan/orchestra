"""WorkBuddy removal changes only approved entries; dependency bindings cannot impersonate full-channel release evidence."""
from copy import deepcopy
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "staging"))
import unified_sub_release as release
import cpa_release as cr
from test_execution_targets import _write
from test_cpa_release import write_world, make_evidence, make_receipt


def removed(raw):
    out = deepcopy(raw)
    del out["execution_targets"]["wk-hy4"]
    out["model_pools"][release.POOL].remove("wk-hy4")
    for name in ("workbuddy_hy4", "workbuddy_ds_sg"):
        del out["providers"][name]
    for name in ("workbuddy-hy4", "workbuddy-ds"):
        del out["model_aliases"][name]
    out["model_aliases"]["agentos-superior"].remove("workbuddy_ds_sg/deepseek-v4.1-flash-sg")
    out["settings"]["env_files"].remove("/home/test-user/.local/state/workbuddy2api-hub/gateway.env")
    return out


@pytest.fixture
def world(tmp_path):
    before = yaml.safe_load(_write(tmp_path).read_text())
    before["providers"]["workbuddy_hy4"]["base_url"] = "http://127.0.0.1:8788"
    before["providers"]["workbuddy_ds_sg"] = {
        **deepcopy(before["providers"]["workbuddy_hy4"]),
        "models": {"deepseek-v4.1-flash-sg": {}},
    }
    before["settings"]["env_files"] = [str(tmp_path / "missing.env"),
                                         "/home/test-user/.local/state/workbuddy2api-hub/gateway.env"]
    before["model_aliases"].update({
        "workbuddy-hy4": ["workbuddy_hy4/hy4-preview-f"],
        "workbuddy-ds": ["workbuddy_ds_sg/deepseek-v4.1-flash-sg"],
    })
    before["model_aliases"]["agentos-superior"].append("workbuddy_ds_sg/deepseek-v4.1-flash-sg")
    live, candidate = tmp_path / "live.yaml", tmp_path / "candidate.yaml"
    live.write_text(yaml.safe_dump(before))
    candidate.write_text(yaml.safe_dump(removed(before)))
    return before, candidate, live


def test_exact_removal_keeps_gemini_then_luna(world):
    _, candidate, live = world
    release.assert_workbuddy_removal(candidate, live)
    after = yaml.safe_load(candidate.read_text())
    assert after["model_pools"][release.POOL] == ["hydrogen4", "cpa-luna"]
    assert not any("workbuddy" in key for key in after["providers"])
    with pytest.raises(ValueError):
        release.assert_workbuddy_removal(candidate, candidate)


@pytest.mark.parametrize("mutation", ["provider", "super", "control", "external", "pool", "alias", "env"])
def test_removal_rejects_any_unrelated_change(world, mutation):
    _, candidate, live = world
    after = yaml.safe_load(candidate.read_text())
    if mutation == "provider": after["providers"]["cliproxy_codex_luna"]["api_key_env"] = "DIFFERENT"
    elif mutation == "super": after["model_aliases"]["agentos-superior"] = ["hydrogen4/invalid"]
    elif mutation == "control": after["control"] = {"recovery_min_dwell_s": 0}
    elif mutation == "external": after["external_sub"]["home"] = "/tmp/other"
    elif mutation == "pool": after["model_pools"][release.POOL].reverse()
    elif mutation == "alias": after["model_aliases"]["hidden-consumer"] = ["cliproxy_codex_luna/gpt-5.6-luna"]
    elif mutation == "env": after["settings"]["env_files"].append("/tmp/other.env")
    candidate.write_text(yaml.safe_dump(after))
    with pytest.raises(ValueError): release.assert_workbuddy_removal(candidate, live)


def test_codex_scope_does_not_validate_empty_unrelated_google_or_weaken_default(tmp_path):
    world = write_world(tmp_path, manifest_google={})
    evidence = make_evidence(world)
    with pytest.raises(cr.BindingError, match="manifest_field_invalid"):
        cr.check_binding(world["candidate"], world["manifest"], evidence)
    cr.check_binding(world["candidate"], world["manifest"], evidence, binding_scope="codex")
    receipt = make_receipt(world, evidence)
    receipt.write_text(receipt.read_text().replace("RESULT=PASS", "scope=workbuddy-removal\nbinding_scope=codex\nRESULT=PASS"))
    cr.check_receipt(world["candidate"], receipt, binding_scope="codex")
    with pytest.raises(cr.BindingError, match="receipt_invalid"):
        cr.check_receipt(world["candidate"], receipt)
    world["config"].write_bytes(b"changed-runtime")
    with pytest.raises(cr.BindingError, match="config_sha_mismatch"):
        cr.check_receipt(world["candidate"], receipt, binding_scope="codex")


@pytest.mark.parametrize("defect", [None, "unknown_prefix", "changed_file", "empty"])
def test_codex_scope_binds_only_referenced_accounts_without_weakening_default(tmp_path, defect):
    import json
    world = write_world(tmp_path)
    manifest = json.loads(world["manifest"].read_text())
    manifest["codex"]["accounts"]["unused"] = "unused-codex.json"
    world["manifest"].write_text(json.dumps(manifest))
    raw = yaml.safe_load(world["candidate"].read_text())
    accounts = raw["providers"]["codex_primary"]["cliproxy"]["accounts"]
    if defect == "unknown_prefix":
        accounts["unknown"] = "unknown-codex.json"
    elif defect == "changed_file":
        accounts["c1"] = "wrong-codex.json"
    elif defect == "empty":
        accounts.clear()
    world["candidate"].write_text(yaml.safe_dump(raw))
    evidence = make_evidence(world)
    if defect is None:
        cr.check_binding(world["candidate"], world["manifest"], evidence, binding_scope="codex")
    else:
        with pytest.raises(cr.BindingError):
            cr.check_binding(world["candidate"], world["manifest"], evidence, binding_scope="codex")
    with pytest.raises(cr.BindingError):
        cr.check_binding(world["candidate"], world["manifest"], evidence)


def test_codex_dependency_cannot_be_degraded(tmp_path):
    world = write_world(tmp_path, manifest_google={})
    evidence = make_evidence(world, result="PASS_WITH_DEGRADED", case_mutation=(4, {
        "status": "degraded", "ok": False, "error": "http_429", "visible_text": "",
        "observed_provider": "", "observed_model": "",
    }))
    with pytest.raises(cr.BindingError):
        cr.check_binding(world["candidate"], world["manifest"], evidence, binding_scope="codex")


@pytest.mark.parametrize("args", [
    ["verify", "--remove-workbuddy", "--external-sub"],
    ["promote", "--remove-workbuddy", "--approved-degraded"],
    ["promote", "--remove-workbuddy", "--external-sub"],
])
def test_scope_flags_cannot_be_mixed_without_touching_runtime(tmp_path, args):
    import shutil
    import subprocess
    root = tmp_path / "project"
    stage = root / "staging"
    stage.mkdir(parents=True)
    (root / "config").mkdir()
    (root / "config/providers.live.yaml").write_text("{}")
    (stage / "providers.candidate.yaml").write_text("{}")
    script = stage / "stage.sh"
    # Old migration protocol remains an offline historical fixture only.
    shutil.copyfile(Path(__file__).parents[1] / "docs/archive/legacy-stage.sh.txt", script)
    result = subprocess.run(["bash", str(script), *args], capture_output=True, text=True, timeout=5)
    assert result.returncode == 2
    assert "cannot be combined with" in result.stdout + result.stderr
