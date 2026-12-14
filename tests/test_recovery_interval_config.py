"""Control-plane recovery-check interval configuration contract."""
from __future__ import annotations

import math

import pytest

from orchestra.config import ConfigError, _parse_control


def test_lifecycle_reports_effective_recovery_schedule(tmp_path):
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from orchestra.app import create_app
    from orchestra.config import GatewayConfig

    cfg = GatewayConfig()
    cfg.control = replace(
        cfg.control, recovery_min_dwell_s=7200, recovery_check_interval_s=300
    )
    app = create_app(cfg, tmp_path / "ledger.db")
    # Skip lifespan to avoid any background official quota query.
    response = TestClient(app).get("/admin/lifecycle")
    assert response.status_code == 200
    control = response.json()["control"]
    assert control["recovery_min_dwell_s"] == 7200
    assert control["recovery_check_interval_s"] == 300


def test_recovery_check_interval_default():
    assert _parse_control(None).recovery_check_interval_s == 60.0
    assert _parse_control({}).recovery_check_interval_s == 60.0


@pytest.mark.parametrize("value", [0, 12.5])
def test_recovery_check_interval_accepts_nonnegative_finite(value):
    control = _parse_control({"recovery_check_interval_s": value})
    assert control.recovery_check_interval_s == value


@pytest.mark.parametrize("value", [-1, math.nan, math.inf, -math.inf])
def test_recovery_check_interval_rejects_negative_or_nonfinite(value):
    with pytest.raises(ConfigError, match="recovery_check_interval_s"):
        _parse_control({"recovery_check_interval_s": value})
