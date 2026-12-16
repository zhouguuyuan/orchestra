"""Empty CPA passive readings reuse the official read-only quota query, never inference or fabricated full quota."""
import asyncio
import json
from copy import deepcopy
from dataclasses import replace

import httpx
import pytest

from orchestra.config import AliasSpec, GatewayConfig
from test_model_pools import request
from orchestra.engine import Gateway
from orchestra.quota.manager import UNKNOWN_SOURCE
from orchestra.quota.official import OfficialUsageError, fetch_cpa_management_reads, fetch_cpa_management_usage
from orchestra.types import ModelSpec, ProviderSpec, UsageEndpointSpec, WindowSpec

NOW = 1_800_000_000.0


def account(index="a"):
    return {"provider": "codex", "auth_index": index, "disabled": False,
            "id_token": {"chatgpt_account_id": "test-account"}, "quota": {"signals": {}}}


def limits(percent=22):
    return {"rate_limit": {"allowed": True, "limit_reached": False,
            "primary_window": {"used_percent": percent, "reset_at": NOW + 7200},
            "secondary_window": None}}


def transport(payload=None, upstream_status=200, files=None):
    calls = []

    def handle(req):
        calls.append(req)
        assert req.headers["authorization"] == "Bearer management-test"
        if req.method == "GET":
            assert req.url.path == "/v0/management/auth-files"
            return httpx.Response(200, json={"files": files if files is not None else [account()]})
        assert req.method == "POST"
        assert req.url.path == "/v8/management/requests/api-call"
        body = json.loads(req.content)
        assert body["method"] == "GET"
        assert body["url"] == "https://chatgpt.com/backend-api/wham/usage"
        assert body["header"]["Authorization"] == "Bearer $TOKEN$"
        return httpx.Response(200, json={"status_code": upstream_status,
                                       "body": json.dumps(payload if payload is not None else limits())})

    return httpx.MockTransport(handle), calls


def read(mock):
    async def run():
        async with httpx.AsyncClient(transport=mock) as client:
            return await fetch_cpa_management_usage(
                client, base_url="http://cpa.test", api_key="management-test", now=NOW
            )
    return asyncio.run(run())


def test_missing_passive_observation_uses_real_read_only_account_availability():
    mock, calls = transport()
    result = read(mock)
    assert len(calls) == 2
    assert result.availability_confirmed
    assert result.windows["primary"].percent == 22
    assert result.windows["primary"].observed_at == NOW
    assert "secondary" not in result.windows  # Never turn official null into 0%.


def test_shared_ledger_probes_each_credential_once_per_refresh():
    mock, calls = transport()

    async def run():
        async with httpx.AsyncClient(transport=mock) as client:
            for _ in range(2):
                reads = await fetch_cpa_management_reads(
                    client, base_url="http://cpa.test", api_key="management-test",
                    models=("main", "sub"), now=NOW,
                )
                assert reads["main"].accounts == reads["sub"].accounts
                assert reads["sub"].windows["primary"].percent == 22

    asyncio.run(run())
    assert [req.method for req in calls] == ["GET", "POST"] * 2


def test_cached_exhaustion_is_rechecked_before_old_reset_time():
    file = account()
    file["quota"] = {"observed_at": NOW, "signals": {
        "X-Codex-Primary-Used-Percent": 100,
        "X-Codex-Primary-Reset-At": NOW + 7200,
        "X-Codex-Secondary-Used-Percent": 100,
        "X-Codex-Secondary-Reset-At": NOW + 7200,
    }}
    mock, calls = transport(files=[file])
    result = read(mock)
    assert len(calls) == 2
    assert result.availability_confirmed
    assert result.windows["primary"].percent == 22


@pytest.mark.parametrize("failure", ["auth", "limited", "missing_window", "bad_percent", "contradiction"])
def test_failed_or_malformed_live_read_never_claims_recovery(failure):
    body = deepcopy(limits())
    status = 200
    if failure == "auth":
        status = 401
    elif failure == "limited":
        body["rate_limit"].update(allowed=False, limit_reached=True)
    elif failure == "missing_window":
        del body["rate_limit"]["secondary_window"]
    elif failure == "bad_percent":
        body["rate_limit"]["primary_window"]["used_percent"] = "unknown"
    else:
        body["rate_limit"]["primary_window"]["used_percent"] = 100
    mock, _ = transport(body, status)
    with pytest.raises(OfficialUsageError, match="no_observation"):
        read(mock)


def test_disabled_or_non_codex_accounts_are_not_actively_queried():
    files = [dict(account(), disabled=True), dict(account(), provider="antigravity")]
    mock, calls = transport(files=files)
    with pytest.raises(OfficialUsageError, match="no_accounts"):
        read(mock)
    assert len(calls) == 1


def test_engine_consumes_live_availability_without_fabricating_missing_percent(tmp_path, monkeypatch):
    key = tmp_path / "management.key"
    key.write_text("management-test")
    spec = ProviderSpec(
        id="codex", adapter="anthropic", base_url="http://cpa.test",
        api_key_env="TEST_CPA_KEY", cache_domain="codex", billing="plan",
        models={"m": ModelSpec("m")},
        windows=(WindowSpec("5h", 18000, 100), WindowSpec("7d", 604800, 100)),
        usage=UsageEndpointSpec(format="cpa_management", auth_file=str(key),
                                path="/v0/management/auth-files",
                                window_map={"primary": "5h", "secondary": "7d"}),
    )
    monkeypatch.setenv("TEST_CPA_KEY", "inference-test")
    backup = replace(spec, id="backup", cache_domain="backup", windows=(), usage=None)
    cfg = GatewayConfig(
        providers={spec.id: spec, backup.id: backup},
        aliases={"agentos-superior": AliasSpec("agentos-superior", ((spec.id, "m"), (backup.id, "m")))},
        control=replace(GatewayConfig().control, recovery_min_dwell_s=7200, recovery_check_interval_s=300),
    )
    gw = Gateway(cfg, tmp_path / "ledger.db")
    mock, _ = transport()

    async def run():
        async with httpx.AsyncClient(transport=mock) as client:
            async def client_for(_spec):
                return client
            monkeypatch.setattr(gw, "_client_for", client_for)
            gw.quota.set_official_unavailable(spec.ledger_key, "no_observation")
            assert gw.router.select(request("agentos-superior"), NOW).provider.id == "backup"
            result = await gw.refresh_official_quota(now=NOW + 7199)
            assert "live availability confirmed" in result[spec.ledger_key]
            assert gw.quota.official_unavailable_reason(spec.ledger_key) is None
            assert gw.quota.can_reserve(spec, 1, NOW + 7199)[0]
            snaps = {s.window: s for s in gw.quota.snapshots(spec, NOW + 7199)}
            assert snaps["5h"].official_percent == 22
            assert snaps["7d"].official_percent is None
            assert snaps["7d"].source == UNKNOWN_SOURCE
            assert gw.router.select(request("agentos-superior"), NOW + 7199).provider.id == "backup"
            assert gw.router.select(request("agentos-superior"), NOW + 7200).provider.id == "codex"
        await gw.aclose()

    asyncio.run(run())
