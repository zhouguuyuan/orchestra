"""穿过 HTTP 入口、路由和适配器检查 CPA 实收的缓存身份，不调用模型。"""
import asyncio
import json

import httpx
import pytest
import yaml
from test_cliproxy_gateway import _sse_body
from test_codex_account_gateway import Cpa, body, config
from test_gateway_translation import OPENAI_REPLY

from orchestra.app import create_app
from orchestra.config import GatewayConfig

SESSION = "X-Claude-Code-Session-Id"
AGENT = "X-Claude-Code-Agent-Id"
ROOT = "f4b5a260-92d8-4ad2-9c69-cac26c3d37b7"


def _send(tmp_path, monkeypatch, cases, *, provider="codex", headers=None, chat=False, chat_out=False):
    config(tmp_path, monkeypatch, managed=provider is not None)
    path = tmp_path / "config.yaml"
    raw = yaml.safe_load(path.read_text())
    spec = raw["providers"]["cpa"]
    if chat_out:
        spec["adapter"] = "openai_compatible"
    if chat != chat_out:
        spec["translate"] = True
    if provider:
        spec["cliproxy"]["discover"] = provider
    if headers:
        spec["headers"] = headers
    path.write_text(yaml.safe_dump(raw))
    app = create_app(GatewayConfig.load(path), tmp_path / "ledger.db")
    gw = app.state.gateway
    fake = Cpa()
    sent = []

    async def upstream(req):
        response = await fake(req)
        if req.method == "POST":
            sent.append(req)
            if chat_out:
                return httpx.Response(200, json=OPENAI_REPLY)
            if json.loads(req.content)["stream"]:
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse_body())
        return response

    async def run():
        gw._clients[None] = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw.test") as client:
                for incoming, stream in cases:
                    data = {**body(), "stream": stream}
                    if not chat:
                        data["metadata"] = {"user_id": json.dumps({"session_id": ROOT})}
                    result = await client.post("/v1/chat/completions" if chat else "/v1/messages",
                                               headers=incoming, json=data)
                    assert result.status_code == 200, result.text
                    if stream:
                        assert b"message_stop" in result.content
        finally:
            await gw.aclose()

    asyncio.run(run())
    assert len(sent) == len(cases)
    return sent


def test_interleaved_agents_keep_their_own_scope_on_one_account(tmp_path, monkeypatch):
    other = "475c9334-78c0-437a-bb94-80e244adc534"
    base = {SESSION: ROOT, "x-session-id": "routing-only", "authorization": "private",
            "x-api-key": "private", "x-claude-code-extra": "private"}
    sent = _send(tmp_path, monkeypatch, [
        (base, False), ({**base, AGENT: "agent-a"}, True), ({**base, AGENT: "agent-b"}, False),
        ({**base, AGENT: "agent-a"}, False), ({**base, SESSION: other, AGENT: "agent-a"}, True),
        ({"x-session-id": "routing-only", AGENT: "agent-a"}, False), ({"x-session-id": "routing-only"}, False),
    ])
    models = {json.loads(req.content)["model"] for req in sent}
    assert models in ({"alpha/gpt-test"}, {"beta/gpt-test"})
    scopes = []
    for req in sent:
        data = json.loads(req.content)
        assert "prompt_cache_key" not in data
        assert req.headers["x-api-key"] == "fake-inference"
        assert not {"authorization", "x-claude-code-extra", "x-session-id"}.intersection(req.headers)
        fallback = json.loads(data["metadata"]["user_id"])["session_id"]
        assert fallback == ROOT
        # CPA v8.1.27：专用会话头优先，缺失时读 metadata；没有代理头即主会话。
        scopes.append((req.headers.get(SESSION, fallback), req.headers.get(AGENT, "main")))
    assert scopes == [(ROOT, "main"), (ROOT, "agent-a"), (ROOT, "agent-b"), (ROOT, "agent-a"),
                      (other, "agent-a"), (ROOT, "agent-a"), (ROOT, "main")]
    assert SESSION in sent[0].headers
    assert SESSION not in sent[-2].headers and SESSION not in sent[-1].headers


@pytest.mark.parametrize(("provider", "chat", "chat_out"), [
    (None, False, False), ("other", False, False), ("", False, False),
    ("codex", True, False), ("codex", False, True), ("codex", True, True),
])
def test_no_identity_on_unrelated_routes(tmp_path, monkeypatch, provider, chat, chat_out):
    req, = _send(tmp_path, monkeypatch, [({SESSION: ROOT, AGENT: "agent-a"}, False)],
                 provider=provider, chat=chat, chat_out=chat_out)
    assert SESSION not in req.headers and AGENT not in req.headers


def test_configured_headers_win_case_insensitively(tmp_path, monkeypatch):
    req, = _send(tmp_path, monkeypatch, [({SESSION: ROOT, AGENT: "agent-a"}, False)],
                 headers={SESSION.upper(): "configured", AGENT.lower(): "fixed"})
    assert req.headers.get_list(SESSION) == ["configured"]
    assert req.headers.get_list(AGENT) == ["fixed"]


def test_reject_unsafe_or_oversized_ids(tmp_path, monkeypatch):
    sent = _send(tmp_path, monkeypatch, [({SESSION: "bad:agent:id", AGENT: "a b"}, False),
                                         ({SESSION: "x" * 129, AGENT: "a" * 129}, False)])
    for req in sent:
        assert SESSION not in req.headers and AGENT not in req.headers
