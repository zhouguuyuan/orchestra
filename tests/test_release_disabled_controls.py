"""Release excludes only natively disabled production channels; reenablement invalidates old exclusion evidence."""
import json

import pytest
import yaml
from fastapi.testclient import TestClient

from orchestra.app import create_app
from orchestra.config import GatewayConfig
from orchestra.quota.ledger import Ledger, read_disabled_providers
from orchestra.types import ModelSpec, ProviderSpec
from test_cpa_release import cr, make_evidence, make_receipt, write_world
import cpa_verify as cv


def prepare(tmp_path):
    world = write_world(tmp_path)
    ledger_path = tmp_path / "controls.db"
    ledger = Ledger(ledger_path)
    ledger.set_provider_disabled("gemini_secondary", True)
    ledger.close()
    evidence_path = make_evidence(world)
    data = json.loads(evidence_path.read_text())
    excluded = [row for row in data["required"] if row["provider"] == "gemini_secondary"]
    data["required"] = [row for row in data["required"] if row["provider"] != "gemini_secondary"]
    data["excluded_by_policy"] = excluded
    for row in data["cases"]:
        if row["provider"] == "gemini_secondary":
            row.update(status="excluded_by_policy", error="provider_disabled", ok=False,
                       observed_provider=None, observed_model=None, visible_text="")
    evidence_path.write_text(json.dumps(data))
    return world, ledger_path, evidence_path


def test_real_disabled_state_accepts_exclusion_and_receipt(tmp_path):
    world, ledger, evidence = prepare(tmp_path)
    cr.check_binding(world["candidate"], world["manifest"], evidence, control_ledger=ledger)
    receipt = make_receipt(world, evidence)
    cr.check_receipt(world["candidate"], receipt, control_ledger=ledger)
    assert read_disabled_providers(ledger) == frozenset({"gemini_secondary"})


def test_reenabled_provider_rejects_old_exclusion(tmp_path):
    world, path, evidence = prepare(tmp_path)
    ledger = Ledger(path)
    ledger.set_provider_disabled("gemini_secondary", False)
    ledger.close()
    with pytest.raises(cr.BindingError, match="evidence_required_missing"):
        cr.check_binding(world["candidate"], world["manifest"], evidence, control_ledger=path)


def test_exclusion_without_trusted_control_ledger_is_rejected(tmp_path):
    world, _, evidence = prepare(tmp_path)
    with pytest.raises(cr.BindingError, match="evidence_required_missing"):
        cr.check_binding(world["candidate"], world["manifest"], evidence)


@pytest.mark.parametrize("status", ["not_run", "fail", "pass"])
def test_disabled_case_must_not_pretend_to_be_a_pass_or_missing_measurement(tmp_path, status):
    world, ledger, evidence = prepare(tmp_path)
    data = json.loads(evidence.read_text())
    for case in data["cases"]:
        if case["provider"] == "gemini_secondary":
            case["status"] = status
    evidence.write_text(json.dumps(data))
    with pytest.raises(cr.BindingError, match="evidence_required_not_pass"):
        cr.check_binding(world["candidate"], world["manifest"], evidence, control_ledger=ledger)


def test_missing_control_ledger_fails_closed_and_does_not_create_file(tmp_path):
    world, _, evidence = prepare(tmp_path)
    missing = tmp_path / "missing.db"
    with pytest.raises(cr.BindingError, match="controls_unavailable"):
        cr.check_binding(world["candidate"], world["manifest"], evidence, control_ledger=missing)
    assert not missing.exists()


def test_probe_plan_keeps_paid_excluded_and_disabled_explicit(tmp_path):
    targets = [cv.ProbeTarget("on", "m", "anthropic", "plan"),
               cv.ProbeTarget("off", "m", "anthropic", "plan"),
               cv.ProbeTarget("paid", "m", "anthropic", "payg")]
    plans = cv._build_plan(targets, include_paid=False, disabled=frozenset({"off"}))
    assert [p.target.provider for p in plans if p.required] == ["on", "on"]
    assert all(p.error == "provider_disabled" and not p.ok for p in plans if p.target.provider == "off")
    assert all(not p.required and p.error == "" for p in plans if p.target.provider == "paid")


def test_sync_controls_is_consumed_by_isolated_gateway_without_changing_production(tmp_path, monkeypatch):
    world, ledger, _ = prepare(tmp_path)
    raw = yaml.safe_load(world["candidate"].read_text())
    providers = {
        name: ProviderSpec(id=name, adapter="anthropic", base_url="http://unused.test",
                           api_key_env="TEST_KEY", cache_domain=name,
                           models={"m": ModelSpec("m")}) for name in raw["providers"]
    }
    app = create_app(GatewayConfig(providers=providers), tmp_path / "isolated.db")
    monkeypatch.setattr(cv.httpx, "Client", lambda **kwargs: TestClient(app))
    disabled = cv.sync_provider_controls(world["candidate"], "http://127.0.0.1:8010", ledger)
    assert disabled == frozenset({"gemini_secondary"})
    assert app.state.gateway.ledger.is_provider_disabled("gemini_secondary")
    assert not app.state.gateway.ledger.is_provider_disabled("gemini_primary")
    assert read_disabled_providers(ledger) == disabled


def test_sync_controls_cannot_target_production(tmp_path):
    world, ledger, _ = prepare(tmp_path)
    with pytest.raises(cv.VerifyUsageError):
        cv.sync_provider_controls(world["candidate"], "http://127.0.0.1:8000", ledger)
