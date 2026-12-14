"""Routing groups: parsing, expansion and ordering semantics."""
from __future__ import annotations

import pytest
import yaml

from orchestra.config import AliasSpec, ConfigError, GatewayConfig
from orchestra.core.groups import GroupSpec
from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import QuotaManager
from orchestra.router.affinity import AffinityStore
from orchestra.router.breaker import Breaker
from orchestra.router.router import Router
from orchestra.types import GatewayRequest, ModelSpec, ProviderSpec


def _spec(pid: str, model: str = "m") -> ProviderSpec:
    return ProviderSpec(
        id=pid, adapter="anthropic", base_url="http://x", api_key_env="K",
        cache_domain=pid, models={model: ModelSpec(name=model)},
    )


def _load(tmp_path, raw: dict) -> GatewayConfig:
    p = tmp_path / "cfg.yaml"
    p.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return GatewayConfig.load(p)


BASE = {
    "providers": {
        "a": {"adapter": "anthropic", "base_url": "http://a", "api_key_env": "K",
              "cache_domain": "a", "models": {"m": {}}},
        "b": {"adapter": "anthropic", "base_url": "http://b", "api_key_env": "K",
              "cache_domain": "b", "models": {"m": {}}},
        "c": {"adapter": "anthropic", "base_url": "http://c", "api_key_env": "K",
              "cache_domain": "c", "models": {"n": {}}},
    },
    "model_aliases": {"plain": ["a/m"]},
}


def test_group_expands_nested_and_dedupes(tmp_path):
    raw = dict(BASE)
    raw["groups"] = {
        "inner": {"members": ["b/m", "c/n"], "routing": "order"},
        "outer": {"members": ["a/m", "group/inner", "b/m"], "routing": "order"},
    }
    cfg = _load(tmp_path, raw)
    assert cfg.groups["outer"].members == (("a", "m"), ("b", "m"), ("c", "n"))
    assert [p.id for p, _ in cfg.candidates("outer")] == ["a", "b", "c"]
    assert cfg.is_ordered("outer") and not cfg.is_ordered("plain")


def test_group_rejects_unknown_key(tmp_path):
    """Misspelled routin must not silently revert policy to smart."""
    raw = dict(BASE)
    raw["groups"] = {"g": {"members": ["a/m"], "routin": "order"}}
    with pytest.raises(ConfigError) as exc:
        _load(tmp_path, raw)
    assert "unknown keys" in str(exc.value)


def test_middleware_unknown_name_is_rejected(tmp_path):
    raw = dict(BASE)
    raw["middleware"] = [{"name": "typo_not_builtin"}]
    with pytest.raises(ConfigError) as exc:
        _load(tmp_path, raw)
    assert "Unknown middleware" in str(exc.value)


def test_group_rejects_cycle(tmp_path):
    raw = dict(BASE)
    raw["groups"] = {"x": {"members": ["group/y"]}, "y": {"members": ["group/x"]}}
    with pytest.raises(ConfigError) as exc:
        _load(tmp_path, raw)
    assert "cyclic nesting" in str(exc.value)


def test_group_rejects_unknown_member(tmp_path):
    raw = dict(BASE)
    raw["groups"] = {"g": {"members": ["zzz/m"]}}
    with pytest.raises(ConfigError) as exc:
        _load(tmp_path, raw)
    assert "unknown provider" in str(exc.value)


def test_group_rejects_unsupported_routing(tmp_path):
    raw = dict(BASE)
    raw["groups"] = {"g": {"members": ["a/m"], "routing": "rotate"}}
    with pytest.raises(ConfigError) as exc:
        _load(tmp_path, raw)
    assert "routing" in str(exc.value)


def test_group_name_clashing_with_alias_is_refused(tmp_path):
    raw = dict(BASE)
    raw["groups"] = {"plain": {"members": ["a/m"]}}
    with pytest.raises(ConfigError) as exc:
        _load(tmp_path, raw)
    assert "conflict" in str(exc.value)


def test_ordered_group_tries_first_member_first(tmp_path):
    a, b = _spec("a"), _spec("b")
    cfg = GatewayConfig(
        providers={"a": a, "b": b},
        aliases={"plain": AliasSpec("plain", (("a", "m"),))},
        groups={"g": GroupSpec("g", (("a", "m"), ("b", "m")), "order")},
    )
    qm = QuotaManager(Ledger(tmp_path / "l.db"))
    for p in (a, b):
        qm.register(p)
    router = Router(cfg, qm, AffinityStore(), Breaker())
    decision = router.select(
        GatewayRequest(model_alias="g", session_id="s", protocol="anthropic")
    )
    assert decision.provider.id == "a"


def test_translated_leg_rejects_structured_output_to_anthropic(tmp_path):
    """Translation must not silently discard json_schema constraints."""
    spec = ProviderSpec(
        id="p", adapter="anthropic", base_url="http://p", api_key_env="K",
        cache_domain="p", translate=True,
        models={"m": ModelSpec(name="m",
                               capabilities=frozenset({"structured_output"}))},
    )
    cfg = GatewayConfig(
        providers={"p": spec},
        aliases={"x": AliasSpec("x", (("p", "m"),))},
    )
    qm = QuotaManager(Ledger(tmp_path / "l.db"))
    qm.register(spec)
    router = Router(cfg, qm, AffinityStore(), Breaker())
    with pytest.raises(Exception) as exc:
        router.select(
            GatewayRequest(
                model_alias="x", session_id="s", protocol="openai",
                required_capabilities=frozenset({"structured_output"}),
            )
        )
    assert "Unsupported translation" in str(exc.value)


def test_exact_protocol_beats_translated_candidate(tmp_path):
    """Translated routes must not displace byte-preserving routes through priority/score alone."""
    native = ProviderSpec(
        id="native", adapter="anthropic", base_url="http://n", api_key_env="K",
        cache_domain="n", priority=0,
        models={"m": ModelSpec(name="m")},
    )
    translated = ProviderSpec(
        id="translated", adapter="openai_compatible", base_url="http://t",
        api_key_env="K", cache_domain="t", priority=100, translate=True,
        models={"m": ModelSpec(name="m")},
    )
    cfg = GatewayConfig(
        providers={"native": native, "translated": translated},
        # The translated route appears first with higher priority, but must still yield.
        aliases={"mix": AliasSpec("mix", (("translated", "m"), ("native", "m")))},
    )
    qm = QuotaManager(Ledger(tmp_path / "l.db"))
    for p in (native, translated):
        qm.register(p)
    router = Router(cfg, qm, AffinityStore(), Breaker())
    decision = router.select(
        GatewayRequest(model_alias="mix", session_id="s", protocol="anthropic")
    )
    assert decision.provider.id == "native"
    assert decision.protocol == "anthropic"


def test_group_only_config_is_loadable_and_discoverable(tmp_path):
    import asyncio
    import httpx
    from orchestra.app import create_app

    raw = {"providers": BASE["providers"], "groups": {"only": {"members": ["a/m"]}}}
    cfg = _load(tmp_path, raw)
    assert [p.id for p, _ in cfg.candidates("only")] == ["a"]
    app = create_app(cfg, tmp_path / "l.db", tmp_path / "candidate.yaml")

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
            response = await client.get("/v1/models")
            assert response.status_code == 200
            assert [row["id"] for row in response.json()["data"]] == ["only"]

    asyncio.run(go())


def test_ordered_payg_group_keeps_translated_member_order(tmp_path):
    from dataclasses import replace

    native = replace(_spec("native"), billing="payg")
    translated = replace(_spec("translated"), billing="payg", adapter="openai_compatible", translate=True)
    cfg = GatewayConfig(providers={p.id: p for p in (native, translated)},
                        groups={"g": GroupSpec("g", (("translated", "m"), ("native", "m")), "order")})
    qm = QuotaManager(Ledger(tmp_path / "l.db"))
    for p in (native, translated):
        qm.register(p)
    router = Router(cfg, qm, AffinityStore(), Breaker())
    decision = router.select(GatewayRequest(model_alias="g", session_id="s", protocol="anthropic"))
    assert decision.provider.id == "translated"
    assert decision.protocol == "openai"
