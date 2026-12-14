"""Pure conversion and temporary Codex directories; no live credentials, GPG or token refresh."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

STAGING = Path(__file__).resolve().parents[1] / "staging"


def _load(name):
    module_name = f"numeric_{name}"
    spec = importlib.util.spec_from_file_location(module_name, STAGING / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


AUTH = _load("cpa_auth")
RUNTIME = _load("cpa_runtime")
NOW = 1000.0
HUGE = 10 ** 400
BAD = [float("nan"), float("inf"), float("-inf"), HUGE]
IDS = ["nan", "positive-inf", "negative-inf", "overflow-int"]


def _auth(expired, account="synthetic-account"):
    return {
        "type": "codex", "access_token": "SYNTHETIC_ACCESS_NO_AUTHORITY",
        "refresh_token": "SYNTHETIC_REFRESH_NOT_COPIED",
        "account_id": account, "expired": expired,
    }


@pytest.mark.parametrize("expired", BAD, ids=IDS)
def test_expiry_must_be_finite(expired):
    raw = _auth(expired)
    before = dict(raw)
    with pytest.raises(ValueError) as error:
        AUTH.codex_access_snapshot(raw, now=NOW)
    assert "SYNTHETIC" not in str(error.value)
    assert raw == before


@pytest.mark.parametrize("field", ["now", "minimum_validity_s"])
def test_overflowing_validation_number_is_a_value_error(field):
    kwargs = {"now": NOW, field: HUGE}
    with pytest.raises(ValueError) as error:
        AUTH.codex_access_snapshot(_auth(NOW + 600), **kwargs)
    assert field in str(error.value)
    assert "SYNTHETIC" not in str(error.value)


@pytest.mark.parametrize("expired", [NOW + 300, NOW + 600])
def test_finite_expiry_preserves_boundary_and_whitelist(expired):
    raw = _auth(expired)
    snapshot = AUTH.codex_access_snapshot(raw, now=NOW)
    assert snapshot == {key: value for key, value in raw.items() if key != "refresh_token"}
    assert raw["refresh_token"] == "SYNTHETIC_REFRESH_NOT_COPIED"


@pytest.mark.parametrize("expired", BAD, ids=IDS)
def test_collector_skips_bad_snapshot_and_preserves_healthy_file(tmp_path, expired):
    bad = tmp_path / "00-bad.json"
    good = tmp_path / "01-healthy.json"
    bad.write_text(json.dumps(_auth(expired, "bad-account")))
    good.write_text(json.dumps(_auth(NOW + 600, "healthy-account")))
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    result = RUNTIME._collect_codex(tmp_path, AUTH, NOW)
    assert len(result) == 1
    snapshot = next(iter(result.values()))
    assert snapshot["account_id"] == "healthy-account"
    assert snapshot["expired"] == NOW + 600
    assert "refresh_token" not in snapshot
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before
