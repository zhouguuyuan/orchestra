"""HY4 candidate wiring: isolated config, temporary ledgers/fake upstreams without real credentials."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path

import httpx
import pytest
import yaml

from orchestra.config import GatewayConfig
from orchestra.core.candidates import outbound_for
from orchestra.engine import Gateway
from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import QuotaManager
from orchestra.router.affinity import AffinityStore
from orchestra.router.breaker import Breaker
from orchestra.router.router import Router
from orchestra.types import GatewayRequest

ROOT = Path(__file__).resolve().parents[1]
SUB_TARGETS = (
    ("antigravity_gemini", "gemini-3.8-flash-high"),
    ("workbuddy_hy4", "hy4-preview-f"),
)
SUPER_TARGETS = (
    ("cliproxy_codex_anthropic", "gpt-6.1-sol"),
    ("antigravity_opus", "claude-opus-4-6-thinking"),
    ("workbuddy_ds_sg", "deepseek-v4.1-flash-sg"),
    ("deepseek_anthropic", "deepseek-flash"),
)


@pytest.fixture
def candidate(tmp_path):
    raw = yaml.safe_load((ROOT / "staging/providers.candidate.yaml").read_text())
    raw["settings"] = {}
    raw.pop("pool", None)
    path = tmp_path / "candidate.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return GatewayConfig.load(path)


def test_candidate_contract_and_other_aliases_preserved(candidate):
    assert candidate.aliases["agentos-subordinate"].targets == SUB_TARGETS
    assert candidate.aliases["agentos-superior"].targets == SUPER_TARGETS
    assert candidate.aliases["workbuddy-hy4"].targets == (SUB_TARGETS[1],)
    spec = candidate.providers["workbuddy_hy4"]
    assert spec.api_key_env == "WORKBUDDY_API_KEY"
    assert spec.base_url == "http://127.0.0.1:8788"
    assert spec.proxy is None
    # All accounts are intl; X-Realm: cn would return 503 for no account, so select automatically.
    assert "X-Realm" not in spec.headers
    assert spec.billing == "plan" and spec.translate
    outbound = outbound_for(spec, "anthropic")
    assert outbound.protocol == "openai" and outbound.translates
    live = yaml.safe_load((ROOT / "config/providers.live.yaml").read_text())
    for alias, targets in live["model_aliases"].items():
        # Only the two role pools intentionally change; other aliases remain byte-for-byte unchanged.
        if alias not in ("agentos-superior", "agentos-subordinate"):
            expected = tuple(tuple(target.split("/", 1)) for target in targets)
            assert candidate.aliases[alias].targets == expected


@pytest.mark.parametrize(
    "alias,exclude,expected,quota_exhausted",
    [
        ("agentos-subordinate", frozenset(), SUB_TARGETS[0], frozenset()),
        ("agentos-subordinate", frozenset({SUB_TARGETS[0][0]}), SUB_TARGETS[1], frozenset()),
        ("agentos-superior", frozenset(), SUPER_TARGETS[0], frozenset()),
        ("agentos-superior", frozenset({SUPER_TARGETS[0][0], SUPER_TARGETS[1][0]}), SUPER_TARGETS[2], frozenset()),
        # Official PAYG requires confirmed plan exhaustion, not mere request-local exclusions.
        ("agentos-superior", frozenset({p for p, _ in SUPER_TARGETS[:3]}), SUPER_TARGETS[3],
         frozenset({p for p, _ in SUPER_TARGETS[:3]})),
    ],
)
def test_role_pool_order(candidate, tmp_path, alias, exclude, expected, quota_exhausted):
    candidate.providers = {
        pid: replace(spec, windows=(), usage=None)
        for pid, spec in candidate.providers.items()
    }
    ledger = Ledger(tmp_path / "route.db")
    try:
        quota = QuotaManager(ledger)
        for spec in candidate.providers.values():
            quota.register(spec)
        router = Router(candidate, quota, AffinityStore(), Breaker())
        decision = router.select(GatewayRequest(
            alias, "fresh", protocol="anthropic", exclude=exclude,
            quota_exhausted=quota_exhausted,
            required_capabilities=frozenset({"tool_calling", "reasoning"}),
        ))
        assert (decision.provider.id, decision.model) == expected
        if decision.provider.id.startswith("workbuddy_"):
            assert decision.protocol == "openai"
    finally:
        ledger.close()


@pytest.mark.parametrize("stream", [False, True])
def test_candidate_hy4_translates_with_auto_realm(candidate, tmp_path, monkeypatch, stream):
    monkeypatch.setenv("WORKBUDDY_API_KEY", "test-workbuddy-key")
    candidate.providers = {"workbuddy_hy4": candidate.providers["workbuddy_hy4"]}
    candidate.aliases = {"workbuddy-hy4": candidate.aliases["workbuddy-hy4"]}
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        assert str(request.url) == "http://127.0.0.1:8788/v1/chat/completions"
        assert "x-realm" not in request.headers
        assert request.headers["authorization"] == "Bearer test-workbuddy-key"
        assert body["model"] == "hy4-preview-f"
        if stream:
            frames = [
                {"id": "c1", "choices": [{"index": 0, "delta": {"content": "HY4 mock ok"}, "finish_reason": None}]},
                {"id": "c1", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 7, "completion_tokens": 3}},
            ]
            data = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
            return httpx.Response(200, content=(data + "data: [DONE]\n\n").encode(), headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={
            "id": "c1", "model": "hy4-preview-f",
            "choices": [{"message": {"role": "assistant", "content": "HY4 mock ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3},
        })

    gw = Gateway(candidate, tmp_path / "gateway.db", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    async def go():
        try:
            result = await gw.handle("anthropic", {
                "model": "workbuddy-hy4", "max_tokens": 1024, "stream": stream,
                "messages": [{"role": "user", "content": "hello"}],
            }, {"x-session-id": "hy4-mock"})
            assert result.provider_id == "workbuddy_hy4"
            assert "translate:anthropic->openai" in result.decision_reason
            if stream:
                output = b"".join([piece async for piece in result.stream]).decode()
                assert "HY4 mock ok" in output and "event: message_stop" in output
            else:
                assert result.body["content"][0]["text"] == "HY4 mock ok"
                assert result.body["usage"]["input_tokens"] == 7
        finally:
            await gw.aclose()

    asyncio.run(go())
    assert len(seen) == 1


def test_candidate_hy4_tool_result_roundtrip(candidate, tmp_path, monkeypatch):
    monkeypatch.setenv("WORKBUDDY_API_KEY", "test-workbuddy-key")
    candidate.providers = {"workbuddy_hy4": candidate.providers["workbuddy_hy4"]}
    candidate.aliases = {"workbuddy-hy4": candidate.aliases["workbuddy-hy4"]}
    seen = []

    def handler(request):
        payload = json.loads(request.content)
        seen.append(payload)
        if len(seen) == 1:
            assert payload["tools"][0]["function"]["name"] == "echo"
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_echo", "type": "function",
                "function": {"name": "echo", "arguments": '{"text":"hello"}'},
            }]}
            finish = "tool_calls"
        else:
            assert payload["messages"][-1] == {
                "role": "tool", "tool_call_id": "call_echo", "content": "hello",
            }
            message = {"role": "assistant", "content": "tool roundtrip ok"}
            finish = "stop"
        return httpx.Response(200, json={
            "id": "c1", "model": "hy4-preview-f",
            "choices": [{"message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3},
        })

    gw = Gateway(candidate, tmp_path / "tools.db", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    async def go():
        body = {
            "model": "workbuddy-hy4", "max_tokens": 1024,
            "tools": [{"name": "echo", "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}}}],
            "messages": [{"role": "user", "content": "echo hello"}],
        }
        try:
            first = await gw.handle("anthropic", body, {"x-session-id": "hy4-tools"})
            assert first.body["stop_reason"] == "tool_use"
            tool = next(block for block in first.body["content"] if block["type"] == "tool_use")
            assert tool["id"] == "call_echo" and tool["input"] == {"text": "hello"}
            body["messages"] += [
                {"role": "assistant", "content": first.body["content"]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool["id"], "content": "hello"}]},
            ]
            second = await gw.handle("anthropic", body, {"x-session-id": "hy4-tools"})
            assert second.body["content"][0]["text"] == "tool roundtrip ok"
        finally:
            await gw.aclose()

    asyncio.run(go())
    assert len(seen) == 2
