"""IR/ledger usage conversion and cross-protocol accounting units."""
from __future__ import annotations

from orchestra.core.ir import Usage as IRUsage
from orchestra.core.protocols import codec_for
from orchestra.core.usage import from_ledger, merge_max, to_ledger
from orchestra.types import Usage as LedgerUsage


def test_round_trip_identity():
    led = LedgerUsage(input_tokens=60, output_tokens=5,
                      cache_read_tokens=40, cache_write_tokens=7)
    assert to_ledger(from_ledger(led)) == led


def test_openai_prompt_tokens_excludes_cached_for_ledger():
    """OpenAI prompt_tokens includes cache reads; ledger input excludes them.

    prompt=100, cached=40 means input=60, cache_read=40, not 100/40.
    """
    payload = {
        "id": "c", "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "x"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 5,
                  "prompt_tokens_details": {"cached_tokens": 40}},
    }
    res = codec_for("openai").read_response(payload)
    led = to_ledger(res.usage)
    assert led.input_tokens == 60
    assert led.cache_read_tokens == 40
    assert led.output_tokens == 5


def test_anthropic_usage_is_already_split():
    payload = {
        "id": "m", "type": "message", "role": "assistant", "model": "m",
        "content": [{"type": "text", "text": "x"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 60, "output_tokens": 5,
                  "cache_read_input_tokens": 40,
                  "cache_creation_input_tokens": 7},
    }
    led = to_ledger(codec_for("anthropic").read_response(payload).usage)
    assert (led.input_tokens, led.cache_read_tokens, led.cache_write_tokens) == (60, 40, 7)


def test_merge_max_never_double_counts():
    a = IRUsage(input=10, output=2, cache_read=3)
    merge_max(a, IRUsage(input=10, output=5, cache_read=3))
    assert a.input == 10 and a.output == 5 and a.cache_read == 3
