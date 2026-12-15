"""token 计数只有一份非负整数解析规则，不把非法输入钳制成已知零。"""
import pytest

from orchestra.core.protocols.openai import OpenAICodec
from orchestra.providers.openai_compat import OpenAICompatAdapter
from orchestra.types import ModelSpec, ProviderSpec, parse_token_count


@pytest.mark.parametrize("value,expected", [(None, 0), (0, 0), (12, 12), (12.0, 12), ("12", 12), ("0", 0)])
def test_valid_token_count(value, expected):
    assert parse_token_count(value) == expected


@pytest.mark.parametrize("value", [-1, "-1", 0.5, True, False, float("inf"), float("nan"), {}, "bad"])
def test_invalid_token_count(value):
    with pytest.raises(ValueError):
        parse_token_count(value)


def test_cache_cannot_exceed_total_or_disguise_bad_counters():
    adapter = OpenAICompatAdapter(ProviderSpec(id="synthetic", adapter="openai_compatible",
        base_url="http://unused.invalid", api_key_env="UNUSED", cache_domain="synthetic",
        billing="payg", models={"m": ModelSpec(name="m")}), "synthetic")
    usage = {"prompt_tokens": 5, "completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": 6}}
    with pytest.raises(ValueError):
        adapter.parse_usage({"usage": usage})
    assert OpenAICodec._read_usage(usage) is None
    collector = adapter.stream_usage_collector()
    import json
    collector.add(json.dumps({"usage": usage}))
    assert collector.usage is None


def test_explicit_zero_cache_is_not_replaced_with_another_field():
    usage = {"prompt_tokens": 10, "completion_tokens": 1,
             "prompt_tokens_details": {"cached_tokens": 4}, "prompt_cache_hit_tokens": 0}
    result = OpenAICodec._read_usage(usage)
    assert result.input == 10 and result.cache_read == 0


@pytest.mark.parametrize("details", [False, True, [], "bad", 1])
def test_bad_cache_details_remain_unknown(details):
    usage = {"prompt_tokens": 10, "completion_tokens": 1, "prompt_tokens_details": details}
    assert OpenAICodec._read_usage(usage) is None
    adapter = OpenAICompatAdapter(ProviderSpec(id="synthetic", adapter="openai_compatible",
        base_url="http://unused.invalid", api_key_env="UNUSED", cache_domain="synthetic",
        billing="payg", models={"m": ModelSpec(name="m")}), "synthetic")
    with pytest.raises(ValueError):
        adapter.parse_usage({"usage": usage})
