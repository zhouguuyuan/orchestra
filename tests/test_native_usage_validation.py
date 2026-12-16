"""Invalid native-event usage must not interrupt an already successful model reply."""
import asyncio
import json

import pytest

from orchestra.native_messages import _usage
from test_native_messages import replace_native_worker, request

pytest_plugins = ["test_native_messages"]


@pytest.mark.parametrize("bad", [float("inf"), float("nan"), -1, 0.5, True, False, "10", {"value": 10}])
def test_invalid_counter_is_unknown_not_zero(bad):
    assert _usage({"input_tokens": 5, "output_tokens": bad}) is None


@pytest.mark.parametrize("raw", [None, {}, {"other": 5}])
def test_missing_counters_remain_unknown(raw):
    assert _usage(raw) is None


def test_real_zero_and_supported_aliases_are_preserved():
    assert _usage({"input_tokens": 0, "output_tokens": 0}).input == 0
    usage = _usage({"inputTokens": 4, "outputTokens": 2, "cachedReadTokens": 3, "cachedWriteTokens": 1})
    assert (usage.input, usage.output, usage.cache_read, usage.cache_write) == (4, 2, 3, 1)


@pytest.mark.parametrize("stream", [False, True])
def test_nonfinite_usage_does_not_crash_valid_native_completion(native_app, stream):
    replace_native_worker(native_app, '''#!/usr/bin/env python3
import json,sys
sys.stdin.readline()
def emit(v): print(json.dumps(v), flush=True)
emit({"type":"ready","account":"synthetic"})
emit({"type":"text","text":"valid response"})
emit({"type":"done","status":"success","protocol":"acp","auth_method":"oauth-personal","stop_reason":"end_turn","process_cleanup":"exited","native_exit_code":0,"usage":{"inputTokens":1,"outputTokens":float("inf")}})
''')

    async def check():
        gw = native_app.state.gateway
        try:
            result = await gw.handle("anthropic", request(stream))
            if stream:
                text = b"".join([chunk async for chunk in result.stream]).decode()
                assert "valid response" in text and "message_stop" in text
                assert "event: error" not in text
            else:
                assert result.body["stop_reason"] == "end_turn"
                assert "valid response" in json.dumps(result.body)
            assert not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(check())
