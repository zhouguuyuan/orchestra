"""本地 token 预估 HTTP 契约；不加载实例配置、不启动刷新或模型请求。"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from orchestra.app import create_app
from orchestra.config import GatewayConfig


def _post(tmp_path, monkeypatch, body=None, *, raw=None):
    async def scenario():
        app = create_app(
            GatewayConfig(), tmp_path / "ledger.db", tmp_path / "candidate.yaml",
        )
        gateway = app.state.gateway

        async def no_generation(*args, **kwargs):
            pytest.fail("本地 token 预估不能派发模型请求")

        monkeypatch.setattr(gateway, "handle", no_generation)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        try:
            # 不进入应用 lifespan，避免启动周期额度刷新和控制线程。
            async with httpx.AsyncClient(transport=transport, base_url="http://local.test") as client:
                if raw is None:
                    response = await client.post("/v1/messages/count_tokens", json=body)
                else:
                    response = await client.post(
                        "/v1/messages/count_tokens", content=raw,
                        headers={"content-type": "application/json"},
                    )
            assert gateway.ledger.stats() == {"charges": 0, "open_reservations": 0}
            return response
        finally:
            gateway.events.close()
            await gateway.aclose()
            gateway.ledger.close()

    return asyncio.run(scenario())


@pytest.mark.parametrize("body", [
    {"max_tokens": "not-a-number"},
    {"max_tokens": [1]},
    {"max_tokens": {"invalid": 1}},
    {"max_tokens": "NaN"},
    {"max_tokens": "Infinity"},
    {"messages": 12},
])
def test_bad_estimate_fields_return_400_not_500(tmp_path, monkeypatch, body):
    response = _post(tmp_path, monkeypatch, body)
    assert response.status_code == 400, response.text
    assert response.json()["type"] == "error"
    assert response.json()["error"]["type"] == "invalid_request"


@pytest.mark.parametrize("max_tokens", [None, 32, 4096])
def test_estimate_counts_only_input_and_keeps_existing_defaults(tmp_path, monkeypatch, max_tokens):
    body = {"messages": [{"role": "user", "content": "abcdefghijkl"}]}
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    response = _post(tmp_path, monkeypatch, body)
    assert response.status_code == 200, response.text
    assert response.json() == {"input_tokens": 3}


@pytest.mark.parametrize("raw", ["[1]", "{invalid json"])
def test_invalid_json_envelope_stays_400(tmp_path, monkeypatch, raw):
    response = _post(tmp_path, monkeypatch, raw=raw)
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request"
