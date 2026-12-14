"""Tool-exchange invariants: pairing repair and reversible ID encoding."""
from __future__ import annotations

from orchestra.core.ir import Message, Part
from orchestra.core.tools import (
    from_anthropic_id,
    is_safe_id,
    repair,
    sanitize_ids,
    to_anthropic_id,
)


def _call(cid: str) -> Part:
    return Part("tool_call", id=cid, name="f", args={})


def _result(cid: str, text: str = "ok") -> Part:
    return Part("tool_result", call_id=cid, text=text)


def test_repair_drops_orphan_result():
    msgs = [Message("user", [_result("nope")])]
    out, dropped = repair(msgs)
    assert out == [] and dropped == ["orphan_tool_result:nope"]


def test_repair_drops_duplicate_result():
    msgs = [
        Message("user", [_result("c1")]),
    ]
    msgs = [Message("assistant", [_call("c1")])] + msgs + [
        Message("user", [_result("c1", "again")])
    ]
    out, dropped = repair(msgs)
    results = [p for m in out for p in m.parts if p.kind == "tool_result"]
    assert len(results) == 1 and results[0].text == "ok"
    assert dropped == ["duplicate_tool_result:c1"]


def test_repair_keeps_valid_pairing_and_empty_messages_removed():
    msgs = [
        Message("assistant", [_call("c1")]),
        Message("user", [_result("c1")]),
        Message("user", []),  # Keeping/removing empty messages must not affect later pairing.
    ]
    out, dropped = repair(msgs)
    assert dropped == []
    assert [m.role for m in out] == ["assistant", "user"]


def test_tool_id_encoding_is_reversible_and_safe():
    for raw in ["call_abc123", "Bash:0#x", "a|b", "Tool"]:
        enc = to_anthropic_id(raw)
        assert is_safe_id(enc), (raw, enc)
        assert from_anthropic_id(enc) == raw


def test_already_safe_ids_are_not_reencoded():
    assert to_anthropic_id("toolu_01ABC") == "toolu_01ABC"


def test_from_unknown_prefix_returns_input():
    assert from_anthropic_id("msg_123") == "msg_123"
    assert from_anthropic_id("mp_not_base64!!") == "mp_not_base64!!"


def test_sanitize_ids_only_touches_tool_parts():
    msgs = [
        Message("assistant", [_call("Bash:0#x"), Part("text", text="hi")]),
        Message("user", [_result("Bash:0#x")]),
    ]
    out = sanitize_ids(msgs)
    call = out[0].parts[0]
    result = out[1].parts[0]
    assert call.id == result.call_id
    assert is_safe_id(call.id)
    assert out[0].parts[1].text == "hi"
