"""渠道人工启停：Ledger 持久化 + /admin/providers + Router 统一闸门。

语义固定：`disabled=true` 就停用该 provider，取消勾选恢复；不是暂停刷新，
也不是停共享代理进程。所有用例只用**临时新账本 + 假 key**，不碰真实服务。
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace

import httpx
import pytest

from orchestra.app import create_app
from orchestra.router.affinity import scope_key
from orchestra.config import AliasSpec, GatewayConfig
from orchestra.quota.ledger import Ledger
from orchestra.router.router import NoProviderAvailable
from orchestra.types import GatewayRequest, ModelSpec, ProviderSpec, WindowSpec

FAKE_KEY_ENV = "LLM_GATEWAY_TEST_FAKE_KEY"
W5H = WindowSpec("5h", 18000, 1000.0, "rolling")
CAPS = frozenset({"tool_calling", "vision"})


@pytest.fixture(autouse=True)
def _fake_key(monkeypatch):
    """ProviderSpec 只引用环境变量名；给个假值，避免任何路径去读真实凭据。"""
    monkeypatch.setenv(FAKE_KEY_ENV, "fake-key")


def provider(
    pid: str,
    *,
    billing: str = "plan",
    windows=(W5H,),
    last_resort: bool = False,
    base_url: str = "http://127.0.0.1:9",
) -> ProviderSpec:
    spec = ProviderSpec(
        id=pid,
        adapter="anthropic",
        base_url=base_url,
        api_key_env=FAKE_KEY_ENV,
        cache_domain=f"dom_{pid}",
        billing=billing,
        priority=0,
        models={
            "m": ModelSpec(name="m", capabilities=CAPS, context=200_000),
        },
        windows=tuple(windows),
    )
    return replace(spec, last_resort=True) if last_resort else spec


def cfg_for(providers: list[ProviderSpec], targets=None) -> GatewayConfig:
    targets = targets or [(p.id, "m") for p in providers]
    return GatewayConfig(
        providers={p.id: p for p in providers},
        aliases={"smart": AliasSpec("smart", tuple(targets))},
    )


def req(session: str = "s1") -> GatewayRequest:
    return GatewayRequest(
        model_alias="smart",
        session_id=session,
        required_capabilities=frozenset(),
        estimated_usage=1.0,
        cache_domain_hint=None,
        protocol="anthropic",
    )


def client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://gateway",
        timeout=10.0,
    )


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- Ledger

def test_ledger_control_is_persistent_idempotent_and_rejects_non_bool(tmp_path):
    path = tmp_path / "ledger.db"
    led = Ledger(path)
    try:
        assert led.is_provider_disabled("plan_a") is False, "无记录必须是启用（默认）"
        led.set_provider_disabled("plan_a", True)
        led.set_provider_disabled("plan_a", True)      # 幂等
        assert led.is_provider_disabled("plan_a") is True
        assert led.is_provider_disabled("plan_b") is False

        # ⛔ 字符串 "false" 不得被当成 True（否则取消勾选反而继续停用）
        with pytest.raises(TypeError):
            led.set_provider_disabled("plan_a", "false")
        assert led.is_provider_disabled("plan_a") is True

        led.set_provider_disabled("plan_a", False)
        led.set_provider_disabled("plan_a", False)     # 幂等
        assert led.is_provider_disabled("plan_a") is False
    finally:
        led.close()

    # 同一账本文件重新打开，状态仍在（重建 app/刷新页面不会偷偷恢复）
    again = Ledger(path)
    try:
        assert again.is_provider_disabled("plan_a") is False
        again.set_provider_disabled("plan_b", True)
    finally:
        again.close()
    reopened = Ledger(path)
    try:
        assert reopened.is_provider_disabled("plan_b") is True
    finally:
        reopened.close()


# --------------------------------------------------------------------------- API

def test_api_lists_defaults_without_leaking_keys(tmp_path):
    async def body():
        app = create_app(cfg_for([provider("plan_a"), provider("plan_b")]), tmp_path / "l.db")
        gw = app.state.gateway
        try:
            async with client(app) as c:
                r = await c.get("/admin/providers")
                assert r.status_code == 200
                payload = r.json()
                by = {p["id"]: p for p in payload["providers"]}
                assert set(by) == {"plan_a", "plan_b"}, "必须按真实 provider id 枚举"
                for p in by.values():
                    assert p["disabled"] is False, "缺记录默认启用"
                    assert p["enabled"] is True
                    assert p["adapter"] == "anthropic"
                    assert p["models"] == ["m"]
                text = json.dumps(payload, ensure_ascii=False)
                assert FAKE_KEY_ENV not in text and "fake-key" not in text, (
                    "admin 列表不得泄露密钥/环境变量值"
                )
        finally:
            await gw.aclose()

    run(body())


def test_api_disable_really_removes_provider_and_reenable_restores(tmp_path):
    async def body():
        app = create_app(cfg_for([provider("plan_a"), provider("plan_b")]), tmp_path / "l.db")
        gw = app.state.gateway
        try:
            async with client(app) as c:
                r = await c.put("/admin/providers/plan_a", json={"disabled": True})
                assert r.status_code == 200
                assert r.json()["id"] == "plan_a"
                assert r.json()["disabled"] is True and r.json()["enabled"] is False

                # 真的消费这次设置：选择不再落到 plan_a
                landed = {gw.router.select(req(f"s{i}")).provider.id for i in range(6)}
                assert landed == {"plan_b"}, landed
                assert gw.ledger.is_provider_disabled("plan_a") is True

                r2 = await c.put("/admin/providers/plan_a", json={"disabled": False})
                assert r2.status_code == 200
                assert r2.json()["disabled"] is False and r2.json()["enabled"] is True
                assert gw.ledger.is_provider_disabled("plan_a") is False
                gw.router._active_plan = None       # 清掉热路径指针，验证恢复后的冷路径
                assert gw.router.select(req("after")).provider.id == "plan_a"
        finally:
            await gw.aclose()

    run(body())


def test_api_rejects_bad_writes_without_mutating_state(tmp_path):
    async def body():
        app = create_app(cfg_for([provider("plan_a"), provider("plan_b")]), tmp_path / "l.db")
        gw = app.state.gateway
        try:
            async with client(app) as c:
                # 未知 ID -> 404，且不写
                assert (await c.put(
                    "/admin/providers/does-not-exist", json={"disabled": True}
                )).status_code == 404
                assert gw.ledger.is_provider_disabled("does-not-exist") is False

                # 坏类型/坏字段 -> 422，且不写
                assert (await c.put(
                    "/admin/providers/plan_a", json={"disabled": "false"}
                )).status_code == 422
                assert (await c.put(
                    "/admin/providers/plan_a", json={"disabled": 1}
                )).status_code == 422
                assert (await c.put(
                    "/admin/providers/plan_a", json={"disabled": True, "extra": 1}
                )).status_code == 422
                assert (await c.put("/admin/providers/plan_a", json={})).status_code == 422
                assert gw.ledger.is_provider_disabled("plan_a") is False

                # text/plain 伪装的 JSON -> 415，且不写
                form = await c.put(
                    "/admin/providers/plan_a",
                    content=b'{"disabled": true}',
                    headers={"content-type": "text/plain"},
                )
                assert form.status_code == 415
                assert gw.ledger.is_provider_disabled("plan_a") is False

                # 跨源浏览器写入 -> 403，且不写
                cross = await c.put(
                    "/admin/providers/plan_a",
                    json={"disabled": True},
                    headers={"origin": "http://evil.example"},
                )
                assert cross.status_code == 403
                assert gw.ledger.is_provider_disabled("plan_a") is False

                # 同源浏览器 / 无 Origin 的 CLI 都可以写
                same = await c.put(
                    "/admin/providers/plan_a",
                    json={"disabled": True},
                    headers={"origin": "http://gateway"},
                )
                assert same.status_code == 200
                assert gw.ledger.is_provider_disabled("plan_a") is True

                cli = await c.put("/admin/providers/plan_a", json={"disabled": False})
                assert cli.status_code == 200
                assert gw.ledger.is_provider_disabled("plan_a") is False
        finally:
            await gw.aclose()

    run(body())


# ---------------------------------------------------------------- Router 统一闸门

def test_sticky_binding_cannot_bypass_disable(tmp_path):
    async def body():
        app = create_app(cfg_for([provider("plan_a"), provider("plan_b")]), tmp_path / "l.db")
        gw = app.state.gateway
        try:
            async with client(app) as c:
                gw.affinity.bind(scope_key("s1", "smart"), "plan_a", "dom_plan_a", "m")
                assert gw.router.select(req("s1")).provider.id == "plan_a"

                assert (await c.put(
                    "/admin/providers/plan_a", json={"disabled": True}
                )).status_code == 200
                d = gw.router.select(req("s1"))
                assert d.provider.id == "plan_b", "老粘滞不能豁免人工停用"
                assert "sticky:dom_plan_a" not in d.reason
        finally:
            await gw.aclose()

    run(body())


def test_last_resort_and_forced_safety_net_cannot_bypass_disable(tmp_path):
    async def body():
        provs = [
            provider("plan_a"),
            provider("plan_b"),
            provider("payg", billing="payg", windows=(), last_resort=True),
        ]
        app = create_app(cfg_for(provs), tmp_path / "l.db")
        gw = app.state.gateway
        try:
            async with client(app) as c:
                for pid in ("plan_a", "plan_b", "payg"):
                    r = await c.put(f"/admin/providers/{pid}", json={"disabled": True})
                    assert r.status_code == 200

                with pytest.raises(NoProviderAvailable) as ei:
                    gw.router.select(req("s1"))
                reasons = " ".join(ei.value.reasons)
                # last_resort 自己的 `_admissible(ignore_breaker=True)` 也被同一闸门挡住
                assert "payg" in reasons and "人工停用" in reasons, reasons
        finally:
            await gw.aclose()

    run(body())


def test_disabled_plans_do_not_fake_quota_exhaustion_to_unlock_payg(tmp_path):
    """停用 ≠ 额度耗尽：⛔ 不得因为勾掉 Plan 就把付费兜底放出来烧现金。"""
    async def body():
        provs = [
            provider("plan_a"),
            provider("plan_b"),
            provider("payg", billing="payg", windows=()),
        ]
        app = create_app(cfg_for(provs), tmp_path / "l.db")
        gw = app.state.gateway
        try:
            async with client(app) as c:
                for pid in ("plan_a", "plan_b"):
                    assert (await c.put(
                        f"/admin/providers/{pid}", json={"disabled": True}
                    )).status_code == 200
                assert gw.ledger.is_provider_disabled("payg") is False

                with pytest.raises(NoProviderAvailable) as ei:
                    gw.router.select(req("s1"))
                assert "PAYG 未启用" in " ".join(ei.value.reasons), ei.value.reasons
        finally:
            await gw.aclose()

    run(body())


def test_all_disabled_is_explicitly_unavailable(tmp_path):
    async def body():
        app = create_app(cfg_for([provider("only")]), tmp_path / "l.db")
        gw = app.state.gateway
        try:
            async with client(app) as c:
                assert (await c.put(
                    "/admin/providers/only", json={"disabled": True}
                )).status_code == 200
                with pytest.raises(NoProviderAvailable) as ei:
                    gw.router.select(req("s1"))
                assert "only" in " ".join(ei.value.reasons)
                assert "人工停用" in " ".join(ei.value.reasons)
        finally:
            await gw.aclose()

    run(body())


def test_disable_is_per_provider_not_per_upstream_server(tmp_path):
    """同一 server 上的另一条协议腿/另一个 provider 不能被顺手停掉。"""
    async def body():
        a = provider("leg_a", base_url="http://same-server")
        b = provider("leg_b", base_url="http://same-server")
        app = create_app(cfg_for([a, b]), tmp_path / "l.db")
        gw = app.state.gateway
        try:
            async with client(app) as c:
                assert (await c.put(
                    "/admin/providers/leg_a", json={"disabled": True}
                )).status_code == 200
                assert gw.ledger.is_provider_disabled("leg_a") is True
                assert gw.ledger.is_provider_disabled("leg_b") is False

                d = gw.router.select(req("s1"))
                assert d.provider.id == "leg_b"

                by = {p["id"]: p for p in (await c.get("/admin/providers")).json()["providers"]}
                assert by["leg_a"]["disabled"] is True
                assert by["leg_b"]["disabled"] is False
        finally:
            await gw.aclose()

    run(body())


# --------------------------------------------------------------------------- 持久化

def test_state_survives_app_rebuild_and_does_not_reset_quota_or_breaker(tmp_path):
    ledger_path = tmp_path / "ledger.db"

    async def first():
        app = create_app(cfg_for([provider("plan_a"), provider("plan_b")]), ledger_path)
        gw = app.state.gateway
        try:
            async with client(app) as c:
                assert (await c.put(
                    "/admin/providers/plan_a", json={"disabled": True}
                )).status_code == 200
        finally:
            await gw.aclose()

    async def second():
        provs = [provider("plan_a"), provider("plan_b")]
        app = create_app(cfg_for(provs), ledger_path)
        gw = app.state.gateway
        try:
            async with client(app) as c:
                by = {
                    p["id"]: p
                    for p in (await c.get("/admin/providers")).json()["providers"]
                }
                assert by["plan_a"]["disabled"] is True, "重建 app 后停用状态必须还在"
                assert by["plan_b"]["enabled"] is True
                assert gw.router.select(req("new")).provider.id == "plan_b"

                # 给 plan_a 留下额度读数 + 打开熔断，再关/开一次
                now = time.time()
                gw.ledger.record("plan_a", 123.0, now=now)
                before = gw.ledger.usage("plan_a", now - 3600, now + 3600)
                for _ in range(10):
                    gw.router.breaker.record_failure("plan_a", "server_error", now)

                assert (await c.put(
                    "/admin/providers/plan_a", json={"disabled": False}
                )).status_code == 200

                # ⛔ 恢复启用不重置额度、不重置熔断：plan_a 仍被旧闸门挡着，
                #    请求只能落到 plan_b（而不是因为「刚启用」就获得特权）。
                assert gw.ledger.usage("plan_a", now - 3600, now + 3600) == before
                assert gw.router.breaker.state("plan_a", now) == "open"
                assert gw.router.select(req("after")).provider.id == "plan_b"
        finally:
            await gw.aclose()

    async def third():
        app = create_app(cfg_for([provider("plan_a"), provider("plan_b")]), ledger_path)
        gw = app.state.gateway
        try:
            async with client(app) as c:
                by = {
                    p["id"]: p
                    for p in (await c.get("/admin/providers")).json()["providers"]
                }
                assert by["plan_a"]["disabled"] is False
                # 账本里还留着上一轮记的 123 用量 ⇒ plan_a 的 headroom 低于 plan_b；
                # 这里只验「恢复启用后重新通过原 quota/breaker 闸门」，不假定它会赢下打分。
                spec, model = next(
                    (p, m) for p, m in gw.cfg.candidates("smart") if p.id == "plan_a"
                )
                ok, why = gw.router._admissible(
                    spec, model, req("fresh"), time.time(), new_session=True
                )
                assert ok, why
        finally:
            await gw.aclose()

    run(first())
    run(second())
    run(third())
