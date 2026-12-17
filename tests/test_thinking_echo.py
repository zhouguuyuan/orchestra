"""DeepSeek `/anthropic` 端点要求回传 thinking 块 —— 网关在出站前补齐。

这条机制是被真实的 400 逼出来的（2026-10-29 本机 journal）：

    thinking=enabled 且**最后一轮 assistant** 含 tool_use、却没有 thinking 块 ⇒
    400 invalid_request: The `content[].thinking` in the thinking mode must be
                         passed back to the API.

会话中途换过渠道时，那一轮的 thinking 块本来就不在这条腿上 ⇒ 每次切到兜底腿
都被 400 弹回。判据因此是**上游收到了什么**：这里解析 adapter 真正发出去的
JSON，不验内部函数的返回值（只验自己等于拿自己证明自己）。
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
    """走真实 adapter，拿到**出站 JSON**。"""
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


# ────────────────────────────────────────────────────────── 补块

def test_tool_use_turn_without_thinking_gets_a_placeholder():
    """缺块的那一轮补一个空 thinking 块，tool_use 原样保留在后面。"""
    sent = outbound(tool_history(), thinking_echo_required=True)
    content = sent["messages"][1]["content"]
    assert content[0] == PLACEHOLDER, f"占位块没插到最前面：{content}"
    assert content[1] == TOOL_USE, "tool_use 必须原样保留，否则上游看不到那次调用"


def test_placeholder_does_not_fabricate_reasoning():
    """占位块的 thinking / signature 都是空串 —— 补的是「回传块」，不是推理内容。"""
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
    assert types == ["thinking", "tool_use"], f"多补了一个块：{types}"


def test_all_assistant_turns_with_tool_use_are_repaired():
    """实测只要含 tool_use 且缺 thinking 块的 assistant 轮次，上游均要求回传 thinking。"""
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


# ────────────────────────────────────────────────────────── 不该动的

def test_text_only_assistant_turn_is_not_touched():
    """最后一轮只有 text（没有 tool_use）时上游接受，⛔ 不要补块。"""
    body = tool_history()
    body["messages"][1]["content"] = [{"type": "text", "text": "OK"}]
    assert outbound(body, thinking_echo_required=True)["messages"] == body["messages"]


def test_thinking_disabled_is_not_touched():
    body = tool_history()
    body["thinking"] = {"type": "disabled"}
    assert outbound(body, thinking_echo_required=True)["messages"] == body["messages"]


def test_absent_thinking_field_still_gets_a_placeholder():
    """实测（2026-11-09 DeepSeek `/anthropic`）：请求里没有 thinking 字段时，
    含 tool_use 的历史同样要求回传 thinking 块（400 同一句报错）。

    这正是从别的渠道切到兜底腿时的形态：客户端没带 thinking，历史里有上一轮的
    tool_use ⇒ 旧判据（只认 enabled）一次都不补，兜底腿每次 400。
    """
    body = tool_history()
    body.pop("thinking")
    sent = outbound(body, thinking_echo_required=True)
    content = sent["messages"][1]["content"]
    assert content[0] == PLACEHOLDER
    assert content[1] == TOOL_USE


def test_assistant_prefill_is_not_touched():
    """整条消息以 assistant 结尾 = 预填充续写，不是「回传上一轮」。"""
    body = tool_history()
    body["messages"] = body["messages"][:2]
    assert outbound(body, thinking_echo_required=True)["messages"] == body["messages"]


def test_flag_off_sends_body_verbatim():
    """没开这个开关的渠道（Anthropic 官方等）一个字节都不改 —— 它们会校验签名。"""
    body = tool_history()
    assert outbound(body)["messages"] == body["messages"]


def test_inbound_body_is_not_mutated():
    """补块是**出站副本**上的事；engine 手里那份 body 还要给别的腿用。"""
    body = tool_history()
    before = json.dumps(body, sort_keys=True)
    outbound(body, thinking_echo_required=True)
    assert json.dumps(body, sort_keys=True) == before


# ────────────────────────────────────────────────────────── redacted_thinking

def test_redacted_thinking_is_dropped():
    """该端点认不出 `redacted_thinking`（实测 422 unknown variant）⇒ 出站前摘掉。"""
    body = tool_history()
    body["messages"][1]["content"] = [
        {"type": "redacted_thinking", "data": "abc"}, dict(TOOL_USE),
    ]
    sent = outbound(body, thinking_echo_required=True)
    types = [b["type"] for b in sent["messages"][1]["content"]]
    assert "redacted_thinking" not in types
    assert types[0] == "thinking", "摘掉不可解析块后仍然要补回传块"


# ────────────────────────────────────────────────────────── 配置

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
