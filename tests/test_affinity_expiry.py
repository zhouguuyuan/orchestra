"""Observation and routing share TTL; neither displays nor retains idle expired bindings."""
from __future__ import annotations

import asyncio

import httpx
import pytest

from orchestra.app import create_app
from orchestra.config import GatewayConfig
from orchestra.router import affinity as affinity_module
from orchestra.router.affinity import AffinityStore, scope_key

NOW = 1_800_000_000.0


@pytest.mark.parametrize("reader", ["snapshot", "active_domains"])
@pytest.mark.parametrize("state", ["preferred", "degraded", "reselect"])
def test_observation_removes_expired_without_prior_lookup(reader, state):
    store = AffinityStore(ttl_s=60)
    expired = store.bind("expired", "old", "old-domain", "m", now=NOW - 61,
                         degraded=state == "degraded")
    expired.failed = state == "reselect"
    store.bind("live", "new", "live-domain", "m", now=NOW - 1)
    result = getattr(store, reader)(now=NOW)
    if reader == "snapshot":
        assert [row["session_id"] for row in result] == ["live"]
    else:
        assert result == {"live-domain": 1}
    assert set(store._binds) == {"live"}, "Reclaim idle expired entries rather than merely hiding them"


def test_snapshot_preserves_exact_ttl_and_does_not_refresh_dwell():
    store = AffinityStore(ttl_s=60)
    key = scope_key("shared", "pool-a")
    binding = store.bind(key, "p", "domain", "m", now=NOW - 60,
                         degraded=True, degraded_since=NOW - 120,
                         last_recovery_check_at=NOW - 10)
    rows = store.snapshot(now=NOW)
    assert len(rows) == 1
    assert rows[0]["alias"] == "pool-a"
    assert rows[0]["routing_state"] == "degraded"
    assert rows[0]["age_s"] == rows[0]["dwell_age_s"] == 60
    assert rows[0]["last_recovery_check_age_s"] == 10
    assert store.get(key, now=NOW) is binding
    assert binding.bound_at == NOW - 60
    assert binding.degraded_since == NOW - 120
    assert store.snapshot(now=NOW + 0.01) == []
    assert not store._binds


def test_snapshot_keeps_fresh_failed_binding_for_reselection():
    store = AffinityStore(ttl_s=60)
    binding = store.bind("failed", "p", "domain", "m", now=NOW - 1)
    store.invalidate_provider("p")
    assert store.snapshot(now=NOW)[0]["routing_state"] == "reselect"
    assert store.get("failed", now=NOW) is binding


def test_admin_health_does_not_report_expired_sessions(tmp_path, monkeypatch):
    async def scenario():
        app = create_app(GatewayConfig(), tmp_path / "ledger.db", tmp_path / "candidate.yaml")
        gateway = app.state.gateway
        store = gateway.affinity
        store.ttl_s = 60
        store.bind(scope_key("shared", "pool-a"), "old", "old-domain", "m", now=NOW - 61)
        store.bind(scope_key("shared", "pool-b"), "new", "live-domain", "m", now=NOW - 1)
        monkeypatch.setattr(affinity_module.time, "time", lambda: NOW)
        try:
            # Skip lifespan: no quota refresh, control threads or model requests.
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://local.test") as client:
                response = await client.get("/admin/health")
            assert response.status_code == 200
            body = response.json()
            assert [(row["session_id"], row["alias"]) for row in body["sessions"]] == [
                ("shared", "pool-b"),
            ]
            assert body["active_cache_domains"] == {"live-domain": 1}
            assert set(store._binds) == {scope_key("shared", "pool-b")}
            assert gateway.ledger.stats() == {"charges": 0, "open_reservations": 0}
        finally:
            gateway.events.close()
            await gateway.aclose()
            gateway.ledger.close()
    asyncio.run(scenario())


def test_new_sessions_collect_expired_bindings_without_dashboard():
    store = AffinityStore(ttl_s=60)
    store.bind("idle", "p", "domain", "m", now=NOW)
    active = store.bind("active", "q", "other", "m", now=NOW + 5, degraded=True)
    store.bind("later", "r", "third", "m", now=NOW + 61)
    assert set(store._binds) == {"active", "later"}
    assert store.get("active", now=NOW + 61) is active
    assert active.degraded and active.bound_at == NOW + 5
