"""Strict migration permits directory replacement but rejects incidental credential/retained-route/control-policy changes."""
import copy
import importlib.util
from pathlib import Path

import pytest
import yaml

from test_execution_targets import _write

spec = importlib.util.spec_from_file_location("unified_sub_release", Path(__file__).parents[1] / "staging/unified_sub_release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


@pytest.fixture
def migration(tmp_path):
    candidate = _write(tmp_path)
    after = yaml.safe_load(candidate.read_text())
    before = copy.deepcopy(after)
    before.pop("execution_targets")
    before.pop("model_pools")
    before["providers"][release.OLD_PROVIDER] = {
        "adapter": "anthropic", "base_url": "http://127.0.0.1:18317", "api_key_env": "OLD_KEY",
        "cache_domain": "old-gemini", "models": {release.OLD_MODEL: {"context": 1000}},
    }
    before["model_aliases"].update({
        release.POOL: ["workbuddy_hy4/hy4-preview-f", f"{release.OLD_PROVIDER}/{release.OLD_MODEL}", "cliproxy_codex_luna/gpt-5.6-luna"],
        "gemini-cc": [f"{release.OLD_PROVIDER}/{release.OLD_MODEL}"],
        "smart-cc": [f"{release.OLD_PROVIDER}/{release.OLD_MODEL}", "cliproxy_codex_luna/gpt-5.6-luna"],
    })
    after["model_aliases"]["smart-cc"] = ["cliproxy_codex_luna/gpt-5.6-luna"]
    for raw in (before, after):
        raw["control"] = {"drain_headroom": 0.0}
    live = tmp_path / "live.yaml"
    live.write_text(yaml.safe_dump(before))
    candidate.write_text(yaml.safe_dump(after))
    return candidate, live, after


def test_scope_accepts_only_approved_canonical_migration(migration):
    candidate, live, _ = migration
    old = live.read_bytes()
    release.assert_scope(candidate, live)
    assert live.read_bytes() == old


@pytest.mark.parametrize("defect", ["provider_key", "provider_model", "provider_removed", "super", "control",
                                    "settings", "external", "target_account", "target_gateway", "order", "extra_alias"])
def test_scope_rejects_unrelated_changes(migration, defect):
    candidate, live, after = migration
    before = live.read_bytes()
    if defect == "provider_key":
        after["providers"]["workbuddy_hy4"]["api_key_env"] = "DIFFERENT_KEY"
    elif defect == "provider_model":
        after["providers"]["workbuddy_hy4"]["models"]["hy4-preview-f"]["context"] = 123
    elif defect == "provider_removed":
        del after["providers"]["workbuddy_hy4"]
    elif defect == "super":
        after["model_aliases"]["agentos-superior"] = ["workbuddy_hy4/hy4-preview-f"]
    elif defect == "control":
        del after["control"]
    elif defect == "settings":
        after["settings"]["env_file"] = "/tmp/different.env"
    elif defect == "external":
        after["external_sub"]["timeout"] = 99
    elif defect == "target_account":
        after["execution_targets"]["wk-hy4"]["account"]["ref"] = "another-account"
    elif defect == "target_gateway":
        after["execution_targets"]["wk-hy4"]["gateway"] = "cpa"
    elif defect == "order":
        after["model_pools"][release.POOL].reverse()
    elif defect == "extra_alias":
        after["model_aliases"]["new-consumer"] = ["workbuddy_hy4/hy4-preview-f"]
    candidate.write_text(yaml.safe_dump(after))
    with pytest.raises(ValueError):
        release.assert_scope(candidate, live)
    assert live.read_bytes() == before


def test_scope_is_not_a_general_release_bypass(migration):
    candidate, _, _ = migration
    with pytest.raises(ValueError, match="single migration"):
        release.assert_scope(candidate, candidate)
