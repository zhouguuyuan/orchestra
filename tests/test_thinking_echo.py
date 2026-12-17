"""DeepSeek `/anthropic` Endpoint requires thinking-block replay; Gateway restores it before outbound transmission.

Historical 2026-10-29 local HTTP 400 established the need:

    thinking=enabled with tool_use in the final assistant turn but no thinking block fails.
    400 invalid_request: The `content[].thinking` in the thinking mode must be
                         passed back to the API.

After a channel switch that block belongs to another leg, so each backup invocation
returns 400. Assert the actual outbound JSON from the adapter,
not internal return values that merely prove themselves.
"""
from __future__ import annotations

import json

import pytest

from orchestra.config import ConfigError, _parse_provider
from orchestra.providers.anthropic import AnthropicAdapter
from orchestra.types import ProviderSpec

THINKING_ON = {"type": "enabled", "budget_tokens": 1024}
PLACEHOLDER = {"type": "thinking", "thinking": "", "signature": ""}
TOOL_USE = {
    "type": "tool_use", "id": "toolu_1", "name": "weather", "input": {"city": "Paris"},
}
TOOL_RESULT = {"type": "tool_result", "tool_use_id": "toolu_1", "content": "sunny"}


def spec(**kw) -> ProviderSpec:
    base = dict(
        id="ds_test",
        adapter="anthropic",
        base_url="https://api.deepseek.com/anthropic",
        api_key_env="LG_T_DS_KEY",
        cache_domain="ds_test",
    )
    base.update(kw)
    return ProviderSpec(**base)


def outbound(body: dict, **kw) -> dict:
    """Use the actual adapter and capture outbound JSON."""
    call = AnthropicAdapter(spec(**kw), "sk_test").prepare(
        body, "deepseek-flash", False, "sess-abc"
    )
    return json.loads(call.body)


def tool_history() -> dict:
    return {
        "model": "x",
        "thinking": dict(THINKING_ON),
        "messages": [
            {"role": "user", "content": "What is the weather?"},
            {"role": "assistant", "content": [dict(TOOL_USE)]},
            {"role": "user", "content": [dict(TOOL_RESULT)]},
        ],
    }


# ---------------------------------------------------------- Restore blocks

def test_tool_use_turn_without_thinking_gets_a_placeholder():
    """Insert an empty thinking block in the missing turn, preserving following tool_use unchanged."""
    sent = outbound(tool_history(), thinking_echo_required=True)
    content = sent["messages"][1]["content"]
    assert content[0] == PLACEHOLDER, f"Placeholder not inserted first: {content}"
    assert content[1] == TOOL_USE, "Preserve tool_use unchanged so upstream receives that call"


def test_placeholder_does_not_fabricate_reasoning():
    """Placeholder thinking/signature are empty: restore a replay block, never fabricate reasoning."""
    sent = outbound(tool_history(), thinking_echo_required=True)
    block = sent["messages"][1]["content"][0]
    assert block["thinking"] == ""
    assert block["signature"] == ""


def test_existing_thinking_block_is_not_duplicated():
    body = tool_history()
    body["messages"][1]["content"] = [
        {"type": "thinking", "thinking": "checking", "signature": "sig"}, dict(TOOL_USE),
    ]
    sent = outbound(body, thinking_echo_required=True)
    types = [b["type"] for b in sent["messages"][1]["content"]]
    assert types == ["thinking", "tool_use"], f"Inserted an extra block: {types}"


def test_all_assistant_turns_with_tool_use_are_repaired():
    """Measured upstream behavior requires thinking replay for any assistant tool_use turn missing thinking."""
    body = tool_history()
    body["messages"] += [
        {"role": "assistant", "content": [
            dict(TOOL_USE),
        ]},
        {"role": "user", "content": "thanks"},
    ]
    sent = outbound(body, thinking_echo_required=True)
    assert sent["messages"][1]["content"][0]["type"] == "thinking"
    assert sent["messages"][3]["content"][0]["type"] == "thinking"


# ---------------------------------------------------------- Preserve unaffected inputs

def test_text_only_assistant_turn_is_not_touched():
    """A text-only final turn without tool_use is accepted; do not insert a block."""
    body = tool_history()
    body["messages"][1]["content"] = [{"type": "text", "text": "OK"}]
    assert outbound(body, thinking_echo_required=True)["messages"] == body["messages"]


def test_thinking_disabled_is_not_touched():
    body = tool_history()
    body["thinking"] = {"type": "disabled"}
    assert outbound(body, thinking_echo_required=True)["messages"] == body["messages"]


def test_absent_thinking_field_still_gets_a_placeholder():
    """Historical 2026-11-09 DeepSeek `/anthropic`): even without a request thinking field,
    tool_use history requires replay with the same HTTP 400 otherwise.

    That is the cross-channel backup shape: no thinking field, but historical
    tool_use; enabled-only checks never restore it and backup always returns 400.
    """
    body = tool_history()
    body.pop("thinking")
    sent = outbound(body, thinking_echo_required=True)
    content = sent["messages"][1]["content"]
    assert content[0] == PLACEHOLDER
    assert content[1] == TOOL_USE


def test_assistant_prefill_is_not_touched():
    """A request ending with assistant is prefill continuation, not replay of a preceding turn."""
    body = tool_history()
    body["messages"] = body["messages"][:2]
    assert outbound(body, thinking_echo_required=True)["messages"] == body["messages"]


def test_flag_off_sends_body_verbatim():
    """Channels without this option, such as official Anthropic, remain byte-for-byte unchanged because signatures are verified."""
    body = tool_history()
    assert outbound(body)["messages"] == body["messages"]


def test_inbound_body_is_not_mutated():
    """Restore only on the outbound copy; engine’s body is reused by other legs."""
    body = tool_history()
    before = json.dumps(body, sort_keys=True)
    outbound(body, thinking_echo_required=True)
    assert json.dumps(body, sort_keys=True) == before


# ────────────────────────────────────────────────────────── redacted_thinking

def test_redacted_thinking_is_dropped():
    """This endpoint cannot parse `redacted_thinking`(measured 422 unknown variant); remove it before sending."""
    body = tool_history()
    body["messages"][1]["content"] = [
        {"type": "redacted_thinking", "data": "abc"}, dict(TOOL_USE),
    ]
    sent = outbound(body, thinking_echo_required=True)
    types = [b["type"] for b in sent["messages"][1]["content"]]
    assert "redacted_thinking" not in types
    assert types[0] == "thinking", "After removing unsupported blocks, still restore the replay block"


# ---------------------------------------------------------- Configuration

def test_config_reads_the_flag():
    raw = {
        "adapter": "anthropic",
        "base_url": "https://api.deepseek.com/anthropic",
        "api_key_env": "DS_KEY",
        "cache_domain": "ds",
        "thinking_echo_required": True,
        "models": {"deepseek-flash": {}},
    }
    assert _parse_provider("ds", raw).thinking_echo_required is True
    assert _parse_provider("ds", {**raw, "thinking_echo_required": False}).thinking_echo_required is False
    assert _parse_provider("ds", {k: v for k, v in raw.items() if k != "thinking_echo_required"}).thinking_echo_required is False


def test_config_rejects_non_bool_flag():
    raw = {
        "adapter": "anthropic",
        "base_url": "https://api.deepseek.com/anthropic",
        "api_key_env": "DS_KEY",
        "cache_domain": "ds",
        "thinking_echo_required": "yes",
        "models": {"deepseek-flash": {}},
    }
    with pytest.raises(ConfigError, match=r"thinking_echo_required (?:必须是布尔值|must be a boolean)$"):
        _parse_provider("ds", raw)


def test_adaptive_and_stale_tool_references():
    from copy import deepcopy

    body = tool_history()
    body["thinking"] = {"type": "adaptive"}
    body["output_config"] = {"effort": "high"}
    body["tools"] = [{"name": "weather", "input_schema": {"type": "object"}}]
    stale = {"type": "tool_reference", "tool_name": "gone"}
    valid = {"type": "tool_reference", "tool_name": "weather"}
    text = {"type": "text", "text": "sunny"}
    body["system"] = [{"type": "tool_addition", "tool": {"type": "tool_reference", "name": "gone"}}, text]
    result = body["messages"][-1]["content"][0]
    result["content"] = [stale, valid, text]
    before = deepcopy(body)
    sent = outbound(body, thinking_echo_required=True, supports_inline_tool_additions=False)
    assert sent["thinking"] == body["thinking"] and sent["output_config"] == body["output_config"]
    assert sent["system"] == [text]
    assert sent["messages"][1]["content"] == [PLACEHOLDER, TOOL_USE]
    assert sent["messages"][-1]["content"] == [{**result, "content": [valid, text]}]
    assert body == before and outbound(body)["messages"] == before["messages"]
    result["content"] = [stale]
    assert outbound(body, thinking_echo_required=True)["messages"][-1]["content"] == [{**result, "content": ""}]
