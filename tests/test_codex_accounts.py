"""Per-account Codex CPA quota parsing, filtering, normalization, and freshness tests."""
from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from orchestra.quota.official import (
    OfficialUsageError,
    UsageRead,
    fetch_cpa_management_usage,
    parse_cpa_management_payload,
    parse_cpa_management_read,
)

NOW = 1_800_000_000.0


def passive_block(
    primary: float | None = None,
    secondary: float | None = None,
    *,
    observed_at: float = NOW - 30,
    reset_at: float = NOW + 3600,
    primary_minutes: int | None = 300,
    secondary_minutes: int | None = 10080,
) -> dict[str, Any]:
    signals: dict[str, Any] = {}
    if primary is not None:
        signals["X-Codex-Primary-Used-Percent"] = str(primary)
        signals["X-Codex-Primary-Reset-At"] = str(reset_at)
        if primary_minutes is not None:
            signals["X-Codex-Primary-Window-Minutes"] = str(primary_minutes)
    if secondary is not None:
        signals["X-Codex-Secondary-Used-Percent"] = str(secondary)
        signals["X-Codex-Secondary-Reset-At"] = str(reset_at)
        if secondary_minutes is not None:
            signals["X-Codex-Secondary-Window-Minutes"] = str(secondary_minutes)
    return {"observed_at": observed_at, "signals": signals}


def auth_file(
    name: str,
    *,
    auth_index: str | None = None,
    account_id: str | None = None,
    quota: dict[str, Any] | None = None,
    model_quotas: dict[str, Any] | None = None,
    disabled: bool = False,
    unavailable: bool = False,
    status: str | None = None,
    provider: str = "codex",
    prefix: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": name,
        "provider": provider,
        "auth_index": auth_index or f"idx-{name}",
        "id_token": {"chatgpt_account_id": account_id or f"acct-{name}"},
        "disabled": disabled,
    }
    if prefix is not None:
        entry["prefix"] = prefix
    if unavailable:
        entry["unavailable"] = True
    if status is not None:
        entry["status"] = status
    if quota is not None:
        entry["quota"] = quota
    if model_quotas is not None:
        entry["model_quotas"] = model_quotas
    return entry


def wham_response(
    *,
    allowed: bool = True,
    limit_reached: bool = False,
    primary_pct: float | None = 20,
    primary_seconds: int | None = 18000,
    secondary_pct: float | None = 40,
    secondary_seconds: int | None = 604800,
    reset_at: float = NOW + 7200,
) -> dict[str, Any]:
    def win(pct: float | None, secs: int | None) -> dict[str, Any] | None:
        if pct is None:
            return None
        out: dict[str, Any] = {"used_percent": pct, "reset_at": reset_at}
        if secs is not None:
            out["limit_window_seconds"] = secs
        return out

    return {
        "rate_limit": {
            "allowed": allowed,
            "limit_reached": limit_reached,
            "primary_window": win(primary_pct, primary_seconds),
            "secondary_window": win(secondary_pct, secondary_seconds),
        }
    }


def make_client(files: list[dict[str, Any]], live_by_index: dict[str, tuple[int, Any]] | None = None):
    calls: list[tuple[str, str, str | None]] = []
    live_map = live_by_index or {}

    def handle(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            calls.append((req.method, req.url.path, None))
            return httpx.Response(200, json={"files": files})
        payload = json.loads(req.content)
        auth_idx = payload.get("auth_index")
        calls.append((req.method, req.url.path, auth_idx))
        status_code, body = live_map[auth_idx]
        return httpx.Response(200, json={"status_code": status_code, "body": json.dumps(body)})

    return httpx.AsyncClient(transport=httpx.MockTransport(handle)), calls


def test_a_exhausted_b_healthy_passive_skips_live_probe_and_keeps_coherent_windows():
    files = [
        auth_file("a.json", quota=passive_block(100, 5)),
        auth_file("b.json", quota=passive_block(50, 40)),
    ]
    client, calls = make_client(files)

    async def run() -> UsageRead:
        async with client:
            return await fetch_cpa_management_usage(
                client,
                base_url="http://cpa.test",
                api_key="mgmt-key",
                accounts={"acc_a": "a.json", "acc_b": "b.json"},
                now=NOW,
                stale_after_s=1800.0,
            )

    read = asyncio.run(run())
    assert len(calls) == 1, "complete fresh usable passive account B must skip live probe"
    assert set(read.accounts) == {"acc_a", "acc_b"}
    assert read.accounts["acc_a"]["primary"].percent == 100
    assert read.accounts["acc_a"]["secondary"].percent == 5
    assert read.accounts["acc_b"]["primary"].percent == 50
    assert read.accounts["acc_b"]["secondary"].percent == 40
    # Coherent aggregate picks B's windows together, never stitching B.primary=50 with A.secondary=5.
    assert read.windows["primary"].percent == 50
    assert read.windows["secondary"].percent == 40
    assert read.notes["acc_a"] == "exhausted"


def test_a_exhausted_b_healthy_live_probe_retains_per_account_outcomes():
    files = [
        auth_file("a.json", auth_index="idx-a", quota={"signals": {}}),
        auth_file("b.json", auth_index="idx-b", quota={"signals": {}}),
    ]
    live = {
        "idx-a": (200, wham_response(allowed=False, limit_reached=True, primary_pct=100, secondary_pct=5)),
        "idx-b": (200, wham_response(allowed=True, limit_reached=False, primary_pct=50, secondary_pct=40)),
    }
    client, calls = make_client(files, live)

    async def run() -> UsageRead:
        async with client:
            return await fetch_cpa_management_usage(
                client,
                base_url="http://cpa.test",
                api_key="mgmt-key",
                accounts={"acc_a": "a.json", "acc_b": "b.json"},
                now=NOW,
            )

    read = asyncio.run(run())
    assert [c[2] for c in calls if c[0] == "POST"] == ["idx-a", "idx-b"]
    assert read.availability_confirmed is True
    assert set(read.accounts) == {"acc_a", "acc_b"}
    assert read.accounts["acc_a"]["primary"].percent == 100
    assert read.accounts["acc_a"]["secondary"].percent == 5
    assert read.accounts["acc_b"]["primary"].percent == 50
    assert read.accounts["acc_b"]["secondary"].percent == 40
    assert read.windows["primary"].percent == 50
    assert read.windows["secondary"].percent == 40
    assert read.notes["acc_a"] == "exhausted"
    assert read.notes["acc_b"] == "ok"


def test_all_exhausted_live_probe_returns_unconfirmed_exhausted_accounts():
    files = [
        auth_file("a.json", auth_index="idx-a", quota=passive_block(100, 100)),
        auth_file("b.json", auth_index="idx-b", quota=passive_block(100, 100)),
    ]
    live = {
        "idx-a": (200, wham_response(allowed=False, limit_reached=True, primary_pct=100, secondary_pct=60)),
        "idx-b": (200, wham_response(allowed=False, limit_reached=True, primary_pct=100, secondary_pct=80)),
    }
    client, calls = make_client(files, live)

    async def run() -> UsageRead:
        async with client:
            return await fetch_cpa_management_usage(
                client,
                base_url="http://cpa.test",
                api_key="mgmt-key",
                accounts={"acc_a": "a.json", "acc_b": "b.json"},
                now=NOW,
            )

    read = asyncio.run(run())
    assert len([c for c in calls if c[0] == "POST"]) == 2
    assert read.availability_confirmed is False
    assert read.accounts["acc_a"]["primary"].percent == 100
    assert read.accounts["acc_a"]["secondary"].percent == 60
    assert read.accounts["acc_b"]["secondary"].percent == 80
    assert read.windows["primary"].percent == 100


def test_disabled_and_unavailable_accounts_excluded_and_reported():
    files = [
        auth_file("dis.json", disabled=True, quota=passive_block(0, 0)),
        auth_file("unavail.json", unavailable=True, quota=passive_block(0, 0)),
        auth_file("bad_auth.json", auth_index="idx-bad", quota={"signals": {}}),
        auth_file("ok.json", auth_index="idx-ok", quota=passive_block(30, 40)),
    ]
    # Force live probe by making ok.json stale; disabled/unavailable must not be probed.
    files[3]["quota"] = passive_block(30, 40, observed_at=NOW - 3600)
    live = {
        "idx-bad": (401, {"error": "invalid_token"}),
        "idx-ok": (200, wham_response(primary_pct=25, secondary_pct=35)),
    }
    client, calls = make_client(files, live)

    async def run() -> UsageRead:
        async with client:
            return await fetch_cpa_management_usage(
                client,
                base_url="http://cpa.test",
                api_key="mgmt-key",
                accounts={
                    "p_dis": "dis.json",
                    "p_unav": "unavail.json",
                    "p_miss": "missing.json",
                    "p_bad": "bad_auth.json",
                    "p_ok": "ok.json",
                },
                now=NOW,
                stale_after_s=1800.0,
            )

    read = asyncio.run(run())
    probed = [c[2] for c in calls if c[0] == "POST"]
    assert probed == ["idx-bad", "idx-ok"]
    assert read.disabled == {"p_dis"}
    assert read.unavailable == {"p_unav", "p_miss", "p_bad"}
    assert set(read.accounts) == {"p_ok"}
    assert read.windows["primary"].percent == 25
    assert "p_dis" in read.notes and "p_miss" in read.notes and "p_bad" in read.notes


def test_configured_filter_ignores_unconfigured_accounts_and_keys_by_prefix():
    files = [
        auth_file("stranger.json", prefix="stranger", quota=passive_block(0, 0)),
        auth_file("a.json", quota=passive_block(100, 100)),
        auth_file("b.json", quota=passive_block(60, 70)),
    ]
    client, calls = make_client(files)

    async def run() -> UsageRead:
        async with client:
            return await fetch_cpa_management_usage(
                client,
                base_url="http://cpa.test",
                api_key="mgmt-key",
                accounts={"opaque_a": "a.json", "opaque_b": "b.json"},
                now=NOW,
            )

    read = asyncio.run(run())
    assert len(calls) == 1
    assert set(read.accounts) == {"opaque_a", "opaque_b"}
    assert "stranger" not in read.accounts
    assert read.windows["primary"].percent == 60
    assert read.windows["secondary"].percent == 70

    # Without accounts argument, fallback uses response prefix or name.
    unfiltered = parse_cpa_management_read({"files": files}, now=NOW)
    assert set(unfiltered.accounts) == {"stranger", "a.json", "b.json"}


def test_model_isolation_and_account_quota_fallback():
    files = [
        auth_file(
            "a.json",
            quota=passive_block(20, 30, observed_at=NOW - 100),
            model_quotas={
                "gpt-5.3-codex": passive_block(100, 100, observed_at=NOW - 10),
                "gpt-5-mini": passive_block(15, 25, observed_at=NOW - 5),
            },
        ),
    ]
    calls: list[tuple[str, str, str | None]] = []

    async def run(model: str | None) -> UsageRead:
        client, run_calls = make_client(files)
        try:
            async with client:
                return await fetch_cpa_management_usage(
                    client,
                    base_url="http://cpa.test",
                    api_key="mgmt-key",
                    accounts={"acc_a": "a.json"},
                    model=model,
                    now=NOW,
                )
        finally:
            calls.extend(run_calls)

    # Unrelated exhausted model must not taint gpt-5-mini.
    mini = asyncio.run(run("gpt-5-mini"))
    assert mini.windows["primary"].percent == 15
    assert mini.windows["secondary"].percent == 25
    assert mini.windows["primary"].observed_at == NOW - 5

    # Unknown model falls back to account quota, not unrelated model_quotas.
    other = asyncio.run(run("gpt-5.4"))
    assert other.windows["primary"].percent == 20
    assert other.windows["secondary"].percent == 30
    assert other.windows["primary"].observed_at == NOW - 100
    assert len(calls) == 2


def test_week_only_pro_account_normalizes_7d_without_fabricating_5h():
    # Passive path: primary slot reports 10080 minutes (7d).
    passive_only = {
        "files": [
            auth_file(
                "pro.json",
                quota=passive_block(
                    primary=42,
                    secondary=None,
                    primary_minutes=10080,
                    observed_at=NOW - 10,
                ),
            ),
        ]
    }
    parsed = parse_cpa_management_payload(passive_only, now=NOW)
    assert set(parsed) == {"secondary"}
    assert parsed["secondary"].percent == 42

    # Live wham/usage path: primary_window reports 604800s (7d), secondary_window=None.
    files = [auth_file("pro.json", auth_index="idx-pro", quota={"signals": {}})]
    live = {
        "idx-pro": (
            200,
            wham_response(
                allowed=True,
                limit_reached=False,
                primary_pct=35,
                primary_seconds=604800,
                secondary_pct=None,
                secondary_seconds=None,
            ),
        )
    }
    client, _ = make_client(files, live)

    async def run() -> UsageRead:
        async with client:
            return await fetch_cpa_management_usage(
                client,
                base_url="http://cpa.test",
                api_key="mgmt-key",
                accounts={"pro": "pro.json"},
                now=NOW,
            )

    read = asyncio.run(run())
    assert read.availability_confirmed is True
    assert set(read.windows) == {"secondary"}
    assert set(read.accounts["pro"]) == {"secondary"}
    assert read.accounts["pro"]["secondary"].percent == 35
    assert "primary" not in read.accounts["pro"]

    # Swapped limit_window_seconds also normalize cleanly to primary=5h, secondary=7d.
    live["idx-pro"] = (
        200,
        wham_response(
            primary_pct=65,
            primary_seconds=604800,
            secondary_pct=12,
            secondary_seconds=18000,
        ),
    )
    client2, _ = make_client(files, live)

    async def run2() -> UsageRead:
        async with client2:
            return await fetch_cpa_management_usage(
                client2,
                base_url="http://cpa.test",
                api_key="mgmt-key",
                accounts={"pro": "pro.json"},
                now=NOW,
            )

    swapped = asyncio.run(run2())
    assert swapped.accounts["pro"]["primary"].percent == 12
    assert swapped.accounts["pro"]["secondary"].percent == 65


def test_stale_passive_triggers_live_probe_and_preserves_real_observed_at_on_probe_failure():
    stale_time = NOW - 3600.0
    files = [
        auth_file("a.json", auth_index="idx-a", quota=passive_block(5, 10, observed_at=stale_time)),
    ]
    # Live probe recovers with fresh reading; at most 1 POST per account.
    client_ok, calls_ok = make_client(
        files,
        {"idx-a": (200, wham_response(primary_pct=18, secondary_pct=28))},
    )

    async def run_ok() -> UsageRead:
        async with client_ok:
            return await fetch_cpa_management_usage(
                client_ok,
                base_url="http://cpa.test",
                api_key="mgmt-key",
                accounts={"acc_a": "a.json"},
                now=NOW,
                stale_after_s=1800.0,
            )

    refreshed = asyncio.run(run_ok())
    assert len([c for c in calls_ok if c[0] == "POST"]) == 1
    assert refreshed.availability_confirmed is True
    assert refreshed.accounts["acc_a"]["primary"].percent == 18
    assert refreshed.accounts["acc_a"]["primary"].observed_at == NOW

    # When live probe fails transiently (503), stale passive observed_at is NOT rewritten to NOW.
    client_fail, calls_fail = make_client(files, {"idx-a": (503, {"error": "upstream_down"})})

    async def run_fail() -> UsageRead:
        async with client_fail:
            return await fetch_cpa_management_usage(
                client_fail,
                base_url="http://cpa.test",
                api_key="mgmt-key",
                accounts={"acc_a": "a.json"},
                now=NOW,
                stale_after_s=1800.0,
            )

    fallback = asyncio.run(run_fail())
    assert len([c for c in calls_fail if c[0] == "POST"]) == 1
    assert fallback.availability_confirmed is False
    assert fallback.accounts["acc_a"]["primary"].percent == 5
    assert fallback.accounts["acc_a"]["primary"].observed_at == stale_time
    assert "stale" in fallback.notes["acc_a"]

    # Duplicate configured prefix pointing to the same auth_index probes at most once.
    client_dedup, calls_dedup = make_client(
        files,
        {"idx-a": (200, wham_response(primary_pct=18, secondary_pct=28))},
    )

    async def run_dedup() -> UsageRead:
        async with client_dedup:
            return await fetch_cpa_management_usage(
                client_dedup,
                base_url="http://cpa.test",
                api_key="mgmt-key",
                accounts={"acc_a": "a.json", "acc_a_alias": "a.json"},
                now=NOW,
                stale_after_s=1800.0,
            )

    dedup = asyncio.run(run_dedup())
    assert len([c for c in calls_dedup if c[0] == "POST"]) == 1
    assert set(dedup.accounts) == {"acc_a", "acc_a_alias"}


def test_exact_plus_and_pro_passive_fixture_skips_live_probe_and_confirms_pro():
    files = [
        auth_file(
            "plus.json",
            quota={
                "observed_at": NOW - 20,
                "signals": {
                    "X-Codex-Primary-Used-Percent": "0",
                    "X-Codex-Primary-Reset-At": str(NOW + 18000),
                    "X-Codex-Primary-Window-Minutes": "300",
                    "X-Codex-Secondary-Used-Percent": "100",
                    "X-Codex-Secondary-Reset-At": str(NOW + 86400),
                    "X-Codex-Secondary-Window-Minutes": "10080",
                },
            },
        ),
        auth_file(
            "pro.json",
            quota={
                "observed_at": NOW - 15,
                "signals": {
                    "X-Codex-Primary-Used-Percent": "33",
                    "X-Codex-Primary-Reset-At": str(NOW + 200000),
                    "X-Codex-Primary-Window-Minutes": "10080",
                    "X-Codex-Secondary-Used-Percent": "0",
                    "X-Codex-Secondary-Window-Minutes": "0",
                },
            },
        ),
        auth_file("dis.json", disabled=True, quota=passive_block(0, 0)),
        auth_file("cold.json", quota={"signals": {}}),
    ]
    client, calls = make_client(files)

    async def run() -> UsageRead:
        async with client:
            return await fetch_cpa_management_usage(
                client,
                base_url="http://cpa.test",
                api_key="mgmt-key",
                accounts={
                    "plus": "plus.json",
                    "pro": "pro.json",
                    "dis": "dis.json",
                    "cold": "cold.json",
                },
                now=NOW,
                stale_after_s=1800.0,
            )

    read = asyncio.run(run())
    assert calls == [("GET", "/v0/management/auth-files", None)]
    assert read.availability_confirmed is True
    assert read.complete_accounts == {"plus", "pro"}
    assert set(read.accounts) == {"plus", "pro"}
    assert read.accounts["plus"]["primary"].percent == 0
    assert read.accounts["plus"]["secondary"].percent == 100
    assert set(read.accounts["pro"]) == {"secondary"}
    assert read.accounts["pro"]["secondary"].percent == 33
    assert set(read.windows) == {"secondary"}
    assert read.windows["secondary"].percent == 33
    assert read.disabled == {"dis"}
    assert read.notes["plus"] == "exhausted"
    assert read.notes["dis"] == "disabled"
    assert read.notes["cold"] == "no passive observation"


def test_missing_observed_at_on_selected_model_is_rejected():
    payload = {
        "files": [
            auth_file(
                "a.json",
                quota={"signals": {}},
                model_quotas={"gpt-5": {"signals": {"X-Codex-Primary-Used-Percent": "10"}}},
            )
        ]
    }
    with pytest.raises(OfficialUsageError, match="observed_at"):
        parse_cpa_management_payload(payload, model="gpt-5", now=NOW)
