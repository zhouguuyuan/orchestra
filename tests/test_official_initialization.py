"""Actual registration-to-HTTP initialization: an empty placeholder is not a measured official zero."""
from __future__ import annotations

import asyncio
import time

import httpx
import pytest
import yaml

from orchestra.app import create_app
from orchestra.config import GatewayConfig
from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import OFFICIAL_SOURCE, UNKNOWN_SOURCE, QuotaManager
from orchestra.types import ProviderSpec, UsageEndpointSpec, WindowSpec


@pytest.mark.parametrize("phase", ["pending", "measured_zero", "stale"])
def test_registered_gateway_quota_api_distinguishes_unknown_from_real_zero(tmp_path, phase):
    config = tmp_path / "providers.yaml"
    config.write_text(yaml.safe_dump({"providers": {"p": {
        "adapter": "anthropic", "base_url": "http://unused.invalid",
        "api_key_env": "SYNTHETIC_UNUSED", "cache_domain": "synthetic",
        "models": {"m": {}},
        "windows": [{"name": "5h", "seconds": 18000, "limit": 10}],
        "usage": {"format": "usage", "window_map": {"primary": "5h"}},
    }}, "model_aliases": {"smart": ["p/m"]}}))

    async def scenario():
        cfg = GatewayConfig.load(config)
        app = create_app(cfg, tmp_path / "ledger.db", model_candidate_path=tmp_path / "candidate.yaml")
        gateway = app.state.gateway
        spec = cfg.providers["p"]
        now = time.time()
        # Full local spending cannot replace official percent; this is a synthetic record, not model usage.
        gateway.ledger.record(spec.ledger_key, 10, now=now)
        if phase != "pending":
            gateway.quota.note_official(
                spec.ledger_key, "5h", limit=10, used=0 if phase == "measured_zero" else 2.5,
                reset_at=now + 60, percent=0 if phase == "measured_zero" else 25,
                fetched_at=now if phase == "measured_zero" else now - cfg.control.official_stale_s - 10,
            )
        try:
            # Skip lifespan and all official quota collection, generation or publication.
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://local.test") as client:
                response = await client.get("/admin/quota")
            assert response.status_code == 200
            row = response.json()["providers"]["p"]["windows"][0]
            if phase == "pending":
                assert row["source"] == UNKNOWN_SOURCE
                assert row["official_percent"] is None
                assert row["confidence"] == 0
                assert row["fetched_at"] is None
                assert row["stale"] is True
            else:
                assert row["source"] == OFFICIAL_SOURCE
                assert row["official_percent"] == (0 if phase == "measured_zero" else 25)
                assert row["stale"] is (phase == "stale")
            assert gateway.quota.can_reserve(spec, 100_000)[0], "Preserve admission policy for missing readings/low official usage"
            assert gateway.ledger.stats() == {"charges": 1, "open_reservations": 0}
        finally:
            gateway.events.close()
            await gateway.aclose()
            gateway.ledger.close()
    asyncio.run(scenario())


def test_repeated_register_does_not_replace_a_real_observation():
    ledger = Ledger(":memory:")
    manager = QuotaManager(ledger)
    spec = ProviderSpec(id="p", adapter="anthropic", base_url="http://unused.invalid",
                        api_key_env="SYNTHETIC_UNUSED", cache_domain="synthetic",
                        windows=(WindowSpec("5h", 18000, 10),), usage=UsageEndpointSpec())
    try:
        manager.register(spec)
        manager.note_official(spec.ledger_key, "5h", 10, 9.6, 1100, percent=96, fetched_at=1000)
        manager.register(spec)
        assert manager.snapshots(spec, now=1000)[0].official_percent == 96
        assert manager.can_reserve(spec, 1, now=1000)[0] is False
        manager.clear_official(spec.ledger_key)
        manager.register(spec)
        assert manager.snapshots(spec, now=1000)[0].source == UNKNOWN_SOURCE
        manager.set_official_unavailable(spec.ledger_key, "synthetic inventory unavailable")
        assert manager.can_reserve(spec, 1, now=1000) == (False, "synthetic inventory unavailable")
    finally:
        ledger.close()
