"""Configured account -> Official quota -> selector -> Actual wire model; fake CPA only."""
import asyncio
import json
import time

import httpx
import pytest
import yaml

from orchestra.app import create_app
from orchestra.config import GatewayConfig
from orchestra.engine import Gateway


def config(tmp_path, monkeypatch, *, managed=True):
    monkeypatch.setenv("CPA_TEST_KEY", "fake-inference")
    key = tmp_path / "management.key"
    key.write_text("fake-management")
    spec = {
        "adapter": "anthropic", "base_url": "http://cpa.test",
        "api_key_env": "CPA_TEST_KEY", "cache_domain": "codex",
        "quota_key": "shared-codex", "billing": "plan", "tier": 1,
        "timeout_s": 5,
        "windows": [
            {"name": "5h", "seconds": 18000, "limit": 100},
            {"name": "7d", "seconds": 604800, "limit": 100},
        ],
        "usage": {"format": "cpa_management", "auth_file": str(key),
                  "window_map": {"primary": "5h", "secondary": "7d"}},
        "models": {"gpt-test": {}},
    }
    if managed:
        spec["cliproxy"] = {"group": "codex", "accounts": {"alpha": "a.json", "beta": "b.json"}}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"providers": {"cpa": spec},
        "model_aliases": {"smart": ["cpa/gpt-test"]}, "settings": {"trust_env": False}}))
    return GatewayConfig.load(path)


class Cpa:
    def __init__(self):
        self.now = time.time()
        self.calls = []
        self.reads = 0
        self.fail_alpha = False
        self.alpha_used = 100

    async def __call__(self, req):
        if req.method == "GET":
            self.reads += 1
            await asyncio.sleep(0.01)
            files = []
            for prefix, name, used in [("alpha", "a.json", self.alpha_used), ("beta", "b.json", 31)]:
                files.append({"name": name, "prefix": prefix, "provider": "codex",
                    "auth_index": prefix, "disabled": False, "quota": {
                    "observed_at": self.now, "signals": {
                        "X-Codex-Primary-Used-Percent": 0,
                        "X-Codex-Primary-Reset-At": self.now + 1800,
                        "X-Codex-Secondary-Used-Percent": used,
                        "X-Codex-Secondary-Reset-At": self.now + 10000,
                    }}})
            return httpx.Response(200, json={"files": files})
        if req.url.path.endswith("api-call"):
            pytest.fail("Fresh healthy passive readings must not trigger another account probe")
        model = json.loads(req.content)["model"]
        self.calls.append(model)
        if self.fail_alpha and model.startswith("alpha/"):
            return httpx.Response(429, headers={"retry-after": "86400"},
                json={"error": {"type": "usage_limit_reached", "message": "quota exceeded"}})
        return httpx.Response(200, json={"id": "fake", "type": "message",
            "role": "assistant", "model": "gpt-test", "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn", "usage": {"input_tokens": 2, "output_tokens": 1}})


def body():
    return {"model": "smart", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}


def test_exhausted_binding_moves_to_healthy_account_and_stays(tmp_path, monkeypatch):
    cfg = config(tmp_path, monkeypatch)
    fake = Cpa()

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
            gw = Gateway(cfg, tmp_path / "ledger.db", client=client, retry_backoff_s=0)
            try:
                # Establish the old binding with an actual request, then inject the latest official exhaustion reading.
                initial = await gw.handle("anthropic", body(), {"x-session-id": "old-session"})
                assert initial.status == 200
                assert fake.calls == ["alpha/gpt-test"]
                fake.calls.clear()
                result = await gw.refresh_official_quota()
                assert all(value.startswith("ok(") for value in result.values())
                for session in ["old-session", "old-session", "new-session", "new-session"]:
                    response = await gw.handle("anthropic", body(), {"x-session-id": session})
                    assert response.status == 200
                    assert response.model == "gpt-test"
                rows = {row["id"]: row for row in gw.account_pools()["cpa"]["accounts"]}
                assert not rows["alpha"]["eligible"]
                assert rows["alpha"]["reason"] == "quota_exhausted"
                assert rows["beta"]["eligible"]
                assert rows["beta"]["remaining_fraction"] == pytest.approx(0.69)
                assert {w["window"] for w in rows["alpha"]["windows"]} == {"5h", "7d"}
            finally:
                await gw.aclose()
    asyncio.run(run())
    assert fake.calls == ["beta/gpt-test"] * 4
    assert fake.reads == 1


def test_shared_ledger_projects_each_model_before_sub_selection(tmp_path, monkeypatch):
    config(tmp_path, monkeypatch)
    path = tmp_path / "config.yaml"
    raw = yaml.safe_load(path.read_text())
    raw["providers"]["sub"] = {**raw["providers"]["cpa"], "models": {"gpt-sub": {}}}
    raw["model_aliases"]["smart-subordinate"] = ["sub/gpt-sub"]
    path.write_text(yaml.safe_dump(raw))
    cfg = GatewayConfig.load(path)
    fake = Cpa()
    fake.alpha_used = 3

    async def upstream(req):
        response = await fake(req)
        if req.method != "GET":
            return response
        data = response.json()
        alpha, beta = data["files"]
        alpha["unavailable"] = True
        beta["model_quotas"] = {"gpt-sub": {**beta["quota"], "signals": {
            **beta["quota"]["signals"], "X-Codex-Secondary-Used-Percent": 73}}}
        return httpx.Response(200, json=data)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            gw = Gateway(cfg, tmp_path / "ledger.db", client=client, retry_backoff_s=0)
            try:
                request = {**body(), "model": "smart-subordinate"}
                headers = {"x-session-id": "sticky"}
                await gw.handle("anthropic", request, headers)
                assert fake.calls == ["alpha/gpt-sub"]
                await gw.refresh_official_quota()
                await gw.handle("anthropic", request, headers)
                assert fake.calls == ["alpha/gpt-sub", "beta/gpt-sub"]
                pools = gw.account_pools()
                assert pools["sub"]["accounts"][0]["reason"] == "model_unavailable"
                assert pools["sub"]["accounts"][1]["remaining_fraction"] == pytest.approx(0.27)
                assert pools["cpa"]["accounts"][1]["remaining_fraction"] == pytest.approx(0.69)
                assert fake.reads == 1
            finally:
                await gw.aclose()
    asyncio.run(run())


def test_concurrent_refresh_is_single_flight(tmp_path, monkeypatch):
    cfg = config(tmp_path, monkeypatch)
    fake = Cpa()

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
            gw = Gateway(cfg, tmp_path / "ledger.db", client=client)
            try:
                results = await asyncio.gather(*(gw.refresh_official_quota() for _ in range(4)))
                assert results == [results[0]] * 4
            finally:
                await gw.aclose()
    asyncio.run(run())
    assert fake.reads == 1


def test_real_long_quota_failure_is_not_shortened_or_reprobed(tmp_path, monkeypatch):
    cfg = config(tmp_path, monkeypatch)
    fake = Cpa()
    fake.alpha_used = 0
    fake.fail_alpha = True

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
            gw = Gateway(cfg, tmp_path / "ledger.db", client=client, retry_backoff_s=0)
            try:
                await gw.refresh_official_quota()
                for _ in range(3):
                    result = await gw.handle("anthropic", body(), {"x-session-id": "same"})
                    assert result.status == 200
                alpha = gw.account_pools()["cpa"]["accounts"][0]
                assert alpha["cooldown_remaining_s"] > 86000
            finally:
                await gw.aclose()
    asyncio.run(run())
    assert fake.calls == ["alpha/gpt-test", "beta/gpt-test", "beta/gpt-test", "beta/gpt-test"]


def test_admin_account_projection_does_not_expose_management_credentials(tmp_path, monkeypatch):
    cfg = config(tmp_path, monkeypatch)
    app = create_app(cfg, tmp_path / "ledger.db")
    gw = app.state.gateway

    async def run():
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway.test") as client:
                response = await client.get("/admin/quota")
                assert response.status_code == 200
                pool = response.json()["account_pools"]["cpa"]
                assert pool["managed"]
                assert len(pool["accounts"]) == 2
                assert "fake-management" not in response.text
                assert "a.json" not in response.text
        finally:
            await gw.aclose()
    asyncio.run(run())


def test_legacy_config_is_explicitly_unmanaged(tmp_path, monkeypatch):
    cfg = config(tmp_path, monkeypatch, managed=False)
    gw = Gateway(cfg, tmp_path / "ledger.db")
    try:
        pool = gw.account_pools()["cpa"]
        assert not pool["managed"]
        assert pool["accounts"] == []
    finally:
        asyncio.run(gw.aclose())
