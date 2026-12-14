"""Regression for non-streaming response memory copies."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
import yaml

from orchestra.config import GatewayConfig
from orchestra.engine import Gateway, GatewayError


class TextAccessProbeResponse(httpx.Response):
    """Fail immediately if the success path fully decodes the response through .text."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.text_accessed = False

    @property
    def text(self) -> str:
        self.text_accessed = True
        raise AssertionError("successful large JSON response accessed Response.text")


def _cfg(tmp_path: Path) -> GatewayConfig:
    raw = {
        "providers": {
            "p1": {
                "adapter": "openai_compatible",
                "base_url": "http://up.test",
                "api_key_env": "TEST_KEY",
                "cache_domain": "test",
                "billing": "payg",
                "tier": 1,
                "models": {"m-test": {}},
            }
        },
        "model_aliases": {"model-alias": ["p1/m-test"]},
    }
    path = tmp_path / "providers.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return GatewayConfig.load(path)


def _body() -> dict:
    return {
        "model": "model-alias",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 8,
        "stream": False,
    }


def _run(coro):
    return asyncio.run(coro)


def test_successful_large_json_does_not_decode_response_text(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_KEY", "sk-test")
    payload = {"id": "resp-1", "choices": [{"message": {"content": "ok"}}],
               "usage": {"prompt_tokens": 3, "completion_tokens": 2},
               "padding": "x" * (2 * 1024 * 1024)}
    probe = TextAccessProbeResponse(
        200,
        content=json.dumps(payload).encode(),
        headers={"content-type": "application/json"},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return probe

    async def run_case():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        gw = Gateway(_cfg(tmp_path), tmp_path / "ledger.db", client=client)
        try:
            result = await gw.handle("openai", _body(), {})
            return result.body, probe.text_accessed
        finally:
            await client.aclose()
            await gw.aclose()

    body, text_accessed = _run(run_case())
    assert body["choices"][0]["message"]["content"] == "ok"
    assert text_accessed is False


@pytest.mark.parametrize(
    "status,error_type,message,expected_status",
    [
        (400, "invalid_request_error", "bad request marker", 400),
        (401, "invalid_api_key", "auth marker", 401),
        (429, "insufficient_quota", "quota marker", 429),
    ],
)
def test_nonstream_client_and_quota_errors_keep_existing_text_semantics(
    tmp_path, monkeypatch, status, error_type, message, expected_status
):
    monkeypatch.setenv("TEST_KEY", "sk-test")
    raw = json.dumps({"error": {"type": error_type, "message": message}}).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=raw, headers={"content-type": "application/json"})

    async def run_case():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        gw = Gateway(_cfg(tmp_path), tmp_path / "ledger.db", client=client)
        gw.max_attempts = 1
        gw.retry_backoff_s = 0
        try:
            with pytest.raises(GatewayError) as exc_info:
                await gw.handle("openai", _body(), {})
            return exc_info.value
        finally:
            await client.aclose()
            await gw.aclose()

    error = _run(run_case())
    assert error.status == expected_status
    assert message in error.message
