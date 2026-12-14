"""Pool-edit provider prevalidation and isolated loader must not echo raw candidate exceptions."""
from __future__ import annotations

import asyncio
import copy

import httpx
import pytest
import yaml

from orchestra.app import create_app
from orchestra.config import GatewayConfig
from orchestra.model_management import ModelCandidateStore, running_snapshot

MARKER = "synthetic-secret-not-for-response"


@pytest.mark.parametrize("pool", ["agentos-superior", "agentos-subordinate"])
@pytest.mark.parametrize("invalid", ["usage_format", "meter", "context", "context_overflow"])
def test_pool_prevalidation_has_private_422_and_preserves_files(tmp_path, pool, invalid):
    raw = {"providers": {"p": {
        "adapter": "anthropic", "base_url": "http://unused.invalid",
        "api_key_env": "SYNTHETIC_UNUSED", "cache_domain": "synthetic",
        "models": {"m": {}},
    }}, "model_aliases": {
        "agentos-superior": ["p/m"], "agentos-subordinate": ["p/m"],
    }}
    source = tmp_path / "source.yaml"
    source.write_text(yaml.safe_dump(raw))
    cfg = GatewayConfig.load(source)
    running = running_snapshot(cfg)
    candidate = tmp_path / "candidate.yaml"
    changed = copy.deepcopy(raw)
    spec = changed["providers"]["p"]
    if invalid == "usage_format":
        spec["usage"] = {"format": MARKER, "window_map": {"primary": "5h"}}
    elif invalid == "meter":
        spec["meter"] = {"input": MARKER}
    else:
        spec["models"]["m"]["context"] = float("inf") if invalid == "context_overflow" else MARKER
    candidate.write_text(yaml.safe_dump(changed))
    original_candidate, original_source = candidate.read_bytes(), source.read_bytes()
    store = ModelCandidateStore(candidate)
    revision = store.describe(running)["revision"]

    async def scenario():
        app = create_app(cfg, tmp_path / "ledger.db", model_candidate_path=candidate)
        gateway = app.state.gateway
        try:
            # Do not enter lifespan; validation failure must not dispatch generation or publish candidates.
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://local.test",
            ) as client:
                response = await client.put("/admin/model-config/pools", json={
                    "pool": pool, "targets": [{"provider": "p", "model": "m"}],
                    "revision": revision,
                })
            assert response.status_code == 422
            assert MARKER not in response.text
            assert "check" in response.json()["detail"]
            assert "saved" not in response.json()
            assert candidate.read_bytes() == original_candidate
            assert source.read_bytes() == original_source
            assert running_snapshot(cfg) == running
            assert store.describe(running)["revision"] == revision
            assert not list(tmp_path.glob(".providers-candidate-*"))
            assert gateway.ledger.stats() == {"charges": 0, "open_reservations": 0}
        finally:
            gateway.events.close()
            await gateway.aclose()
            gateway.ledger.close()
    asyncio.run(scenario())
