"""宿主接入原生错误标签时，不把不可信正文或任意字段写进日志。"""
import copy

import pytest

from orchestra import claude_bridge
from orchestra.native_messages import NativeMessages


@pytest.mark.parametrize("stage,exception,expected", [
    ("non_json", "JSONDecodeError", ("non_json", "JSONDecodeError")),
    ("exit_wait_timeout", "TimeoutError", ("exit_wait_timeout", "TimeoutError")),
    ("private-secret", "private-secret", ("unknown", "unknown")),
    ({"private-secret": 1}, ["private-secret"], ("unknown", "unknown")),
    (None, None, ("unknown", "unknown")),
])
def test_bridge_diagnostics_only_log_allowlisted_labels(caplog, stage, exception, expected):
    failure = NativeMessages(None).bridge_failure("fixture", {"error": {
        "code": "native_protocol_error", "message": "private-secret",
        "diagnostic_stage": stage, "exception_type": exception,
    }}, "fixture-request")
    assert failure.status == 502
    assert "diagnostic_stage=" + expected[0] in caplog.text
    assert "exception_type=" + expected[1] in caplog.text
    assert "private-secret" not in caplog.text
    assert "no replay" in caplog.text


@pytest.mark.parametrize("messages", [None, [], "private-secret", [None],
    [{"role": "assistant", "content": None}], [{"role": "user", "content": ["bad block"]}]])
def test_invalid_history_fails_before_plugin_coalescing(monkeypatch, messages):
    def unexpected(_):
        pytest.fail("无效历史不得传给插件")
    monkeypatch.setattr(claude_bridge, "_coalesce", unexpected)
    with pytest.raises(ValueError, match="messages"):
        claude_bridge.coalesce_history({"messages": messages})


def test_optional_plugin_compatibility_and_copy_on_coalesce(monkeypatch):
    body = {"messages": [{"role": "user", "content": "question"}]}
    original = copy.deepcopy(body)
    monkeypatch.setattr(claude_bridge, "_coalesce", None)
    assert claude_bridge.coalesce_history(body) is body
    monkeypatch.setattr(claude_bridge, "_coalesce", lambda messages: list(messages))
    result = claude_bridge.coalesce_history(body)
    assert result == original and body == original
    assert result is not body and result["messages"] is not body["messages"]
