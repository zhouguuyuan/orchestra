"""纯 SeatMux 原生池不需要虚构 HTTP provider 或 HTTP alias。"""
import asyncio

import pytest
import yaml
from test_native_concurrency import continuation
from test_native_messages import request

from orchestra.app import create_app
from orchestra.config import GatewayConfig

pytest_plugins = ["test_native_messages"]


@pytest.mark.parametrize("pool", ["agentos-superior", "agentos-subordinate"])
def test_seatmux_only_config_executes_a_complete_tool_round(native_app, tmp_path, pool):
    original = native_app.state.gateway
    spec = original.cfg.external_sub
    config = tmp_path / "native-only.yaml"
    config.write_text(yaml.safe_dump({
        "settings": {"env_file": str(tmp_path / "missing.env")},
        "providers": {},
        "external_sub": {"executable": spec.executable, "home": spec.home,
                         "model": "gemini-4-hydrogen-medium", "timeout": 15},
        "execution_targets": {"native": {"agent": "agy", "gateway": "seatmux",
            "model": "gemini-4-hydrogen-medium", "account": {"mode": "auto", "ref": "antigravity"},
            "provider": None}},
        "model_pools": {pool: ["native"]},
    }))
    cfg = GatewayConfig.load(config)
    assert cfg.providers == {}
    assert cfg.aliases == {}
    assert cfg.uses_native_backend(pool)
    app = create_app(cfg, tmp_path / "native-only.sqlite3")

    async def check():
        gw = app.state.gateway
        try:
            initial = {**request(), "model": pool}
            first = await gw.handle("anthropic", initial)
            assert first.body["stop_reason"] == "tool_use"
            final = await gw.handle("anthropic", continuation(initial, first.body, "synthetic result"))
            assert final.body["stop_reason"] == "end_turn"
            assert "synthetic result" in str(final.body)
            assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
            await original.aclose()
    asyncio.run(check())
