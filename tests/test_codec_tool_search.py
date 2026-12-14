"""Cross-protocol tool discovery retains results; codecs do not register or execute tools."""
from __future__ import annotations

import asyncio
import copy
import json

import pytest
from orchestra.core import tools
from orchestra.core.fidelity import describe, losses
from orchestra.core.protocols.anthropic import AnthropicCodec
from orchestra.core.protocols.openai import OpenAICodec


def request(content):
    return {
        "model": "test", "max_tokens": 128,
        "tools": [
            {"name": "ToolSearch", "input_schema": {"type": "object"}},
            {"name": "repo_lookup", "description": "Find declared tools for the caller repository", "defer_loading": True,
             "input_schema": {"type": "object", "properties": {"query": {"type": "string"}},
                              "required": ["query"]}},
        ],
        "messages": [
            {"role": "user", "content": "Find and use repo_lookup"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "search_1",
                                                "name": "ToolSearch", "input": {"query": "repo"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "search_1",
                                          "content": content}]},
        ],
    }


def translate(body):
    req = AnthropicCodec().read(body)
    req.messages, dropped = tools.repair(req.messages)
    assert dropped == []
    return req, OpenAICodec().build(req, "translated-model")


@pytest.mark.parametrize("field", ["tool_name", "name"])
def test_references_survive_cross_protocol_conversion_with_eager_definitions(field):
    body = request([{"type": "tool_reference", field: "repo_lookup"}])
    before = copy.deepcopy(body)
    req, outgoing = translate(body)
    result = outgoing["messages"][-1]
    assert result["role"] == "tool" and result["tool_call_id"] == "search_1"
    assert json.loads(result["content"]) == {"type": "tool_reference", "tool_name": "repo_lookup"}
    assert outgoing["tools"][1]["function"]["name"] == "repo_lookup"
    assert outgoing["tools"][1]["function"]["parameters"] == body["tools"][1]["input_schema"]
    assert "defer_loading" not in outgoing["tools"][1]
    assert "deferred_tool_loading" in losses(req, "openai")
    assert "Full" in describe(["deferred_tool_loading"])
    assert losses(req, "anthropic") == []
    assert body == before


def test_mixed_text_and_multiple_discovered_names_keep_order():
    _, outgoing = translate(request([
        {"type": "text", "text": "before\n"},
        {"type": "tool_reference", "tool_name": "repo_lookup"},
        {"type": "text", "text": "\nmiddle\n"},
        {"type": "tool_reference", "tool_name": "ToolSearch"},
        {"type": "text", "text": "\nafter"},
    ]))
    text = outgoing["messages"][-1]["content"]
    assert text.startswith("before\n") and text.endswith("\nafter")
    assert text.index("repo_lookup") < text.index("middle") < text.index('"ToolSearch"')


@pytest.mark.parametrize("block", [
    {"type": "tool_reference"},
    {"type": "tool_reference", "tool_name": []},
    {"type": "tool_reference", "tool_name": ""},
])
def test_invalid_references_fail_instead_of_becoming_empty_tool_results(block):
    with pytest.raises(ValueError, match="tool_reference"):
        translate(request([block]))


def test_reference_text_cannot_add_an_undeclared_tool():
    body = request([{"type": "tool_reference", "tool_name": "not_declared"}])
    _, outgoing = translate(body)
    assert len(outgoing["tools"]) == 2
    assert all(tool["function"]["name"] != "not_declared" for tool in outgoing["tools"])
    assert "not_declared" in outgoing["messages"][-1]["content"]


def test_gateway_passes_discovered_tool_identity_to_translated_http_upstream(tmp_path, monkeypatch):
    from dataclasses import replace

    import httpx
    from orchestra.engine import Gateway
    from test_gateway_translation import OPENAI_REPLY, _write_cfg

    monkeypatch.setenv("TRANSLATE_KEY", "sk-test")
    body = request([{"type": "tool_reference", "tool_name": "repo_lookup"}])
    body["model"] = "claude-alias"
    seen = []

    def upstream(incoming):
        assert incoming.url.path == "/v1/chat/completions"
        outgoing = json.loads(incoming.content)
        result = outgoing["messages"][-1]
        assert result["role"] == "tool" and result["tool_call_id"] == "search_1"
        assert json.loads(result["content"])["tool_name"] == "repo_lookup"
        assert outgoing["tools"][1]["function"]["name"] == "repo_lookup"
        assert outgoing["tools"][1]["function"]["parameters"] == body["tools"][1]["input_schema"]
        seen.append(outgoing)
        return httpx.Response(200, json=OPENAI_REPLY)

    cfg = _write_cfg(tmp_path)
    # Declare only synthetic-upstream test capabilities; preserve actual routing gates and production configuration.
    model = cfg.providers["ds"].models["ds-chat"]
    cfg.providers["ds"].models["ds-chat"] = replace(model, capabilities=frozenset({"tool_calling"}))
    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    gateway = Gateway(cfg, tmp_path / "ledger.db", client=client)

    async def run():
        try:
            return await gateway.handle("anthropic", body, {"x-session-id": "tool-discovery"})
        finally:
            await gateway.aclose()

    result = asyncio.run(run())
    assert len(seen) == 1
    assert result.body["content"][0]["text"] == "hi from openai"
    assert "translate:anthropic->openai" in result.decision_reason


def test_regular_tools_do_not_report_a_deferred_loading_loss():
    body = request("plain result")
    body["tools"][1].pop("defer_loading")
    req, outgoing = translate(body)
    assert outgoing["messages"][-1]["content"] == "plain result"
    assert "deferred_tool_loading" not in losses(req, "openai")
