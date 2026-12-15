import json
from copy import deepcopy

from orchestra import claude_bridge as bridge


def test_no_clipping_skips_budget_encoding(monkeypatch):
    old = {"type": "tool_result", "content": [{"type": "image", "source": {"data": "opaque"}}]}
    latest = {"type": "tool_result", "content": "中" * 10000}
    request = {"messages": [
        {"role": "user", "content": [old]},
        {"role": "assistant", "content": [{"type": "thinking"}, {"type": "text", "text": "ok"}]},
        {"role": "user", "content": [latest]},
    ]}
    before = deepcopy(request)
    with monkeypatch.context() as patch:
        patch.setattr(bridge.json, "dumps", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("不应编码")))
        messages = bridge._native_history(request)["messages"]
    assert messages[0]["content"][0]["content"][0]["text"] == bridge._OMITTED_IMAGE
    assert messages[1]["content"] == [{"type": "text", "text": "ok"}]
    assert messages[2]["content"] == [latest]
    assert request == before


def test_clip_oldest_only_at_exact_utf8_budget(monkeypatch):
    text = "😀" * 4097
    block = {"type": "tool_result", "tool_use_id": "a", "is_error": True,
             "content": [{"type": "text", "text": text}]}
    request = {"system": "中", "tools": [{"name": "read"}], "messages": [
        {"role": "user", "content": [block]},
        {"role": "user", "content": [{**block, "tool_use_id": "b"}]},
        {"role": "assistant", "content": "done"},
    ]}
    size = sum(len(json.dumps(x, ensure_ascii=False).encode()) for x in
               [*request["messages"], request["system"], request["tools"]]) + 2 * len(request["messages"])
    monkeypatch.setattr(bridge, "NATIVE_PROMPT_BUDGET", size)
    assert bridge._native_history(request) == request
    monkeypatch.setattr(bridge, "NATIVE_PROMPT_BUDGET", size - 1)
    result = bridge._native_history(request)
    first = result["messages"][0]["content"][0]
    assert first["tool_use_id"] == "a" and first["is_error"]
    assert bridge._OMITTED_TOOL_TEXT in first["content"][0]["text"]
    assert result["messages"][1:] == request["messages"][1:]
    assert block["content"][0]["text"] == text


def test_completed_history_prompt_stable_across_message_key_order():
    content = [{"type": "tool_result", "tool_use_id": "tool", "content": "原文"}]
    left = bridge.completed_tool_http_prompt({"messages": [{"role": "user", "content": content}]})
    right = bridge.completed_tool_http_prompt({"messages": [{"content": content, "role": "user"}]})
    assert left == right
