"""请求错误可按 request id 定位，但服务日志不能收集提示词或上游私密正文。"""
import asyncio
import logging

import httpx
import pytest

from orchestra.app import _request_error
from orchestra.engine import GatewayError

pytest_plugins = ["test_native_messages"]
PRIVATE = "private-prompt-and-account-detail"


@pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions", "/v1/responses"])
def test_http_error_logs_only_generated_request_id_and_machine_code(native_app, monkeypatch, caplog, path):
    async def fail(*args, **kwargs):
        raise GatewayError(400, "invalid_tool_result", PRIVATE)

    monkeypatch.setattr(native_app.state.gateway, "handle", fail)
    caplog.set_level(logging.WARNING, logger="orchestra.app")

    async def check():
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=native_app), base_url="http://test") as client:
                response = await client.post(path, json={"model": "agentos-subordinate", "messages": [
                    {"role": "user", "content": PRIVATE},
                ]}, headers={"x-gateway-request-id": "forged-by-client"})
            assert response.status_code == 400
            request_id = response.headers["x-gateway-request-id"]
            assert request_id != "forged-by-client"
            messages = [r.getMessage() for r in caplog.records if r.name == "orchestra.app"]
            assert len(messages) == 1
            assert f"request_id={request_id}" in messages[0]
            assert "status=400 code=invalid_tool_result" in messages[0]
            assert PRIVATE not in messages[0]
            assert "forged-by-client" not in messages[0]
        finally:
            await native_app.state.gateway.aclose()
    asyncio.run(check())


@pytest.mark.parametrize("code", ["error\n" + PRIVATE, None, {"detail": PRIVATE}])
def test_untrusted_error_code_cannot_inject_log_lines(caplog, code):
    caplog.set_level(logging.WARNING, logger="orchestra.app")
    _request_error("anthropic", 502, code, PRIVATE, "generated-id")
    assert "code=unclassified_error" in caplog.text
    assert PRIVATE not in caplog.text
