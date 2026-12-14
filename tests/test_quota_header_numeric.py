"""Nonfinite response-header/retry values must not become trusted readings."""
from __future__ import annotations

import math

import pytest

from orchestra.quota.collectors import header_usage, parse_duration, parse_rate_limit_headers


_BAD = ["NaN", "Infinity", "-Infinity", "1e999"]


@pytest.mark.parametrize("bad", [*_BAD, pytest.param("9" * 400 + "h", id="duration-overflow")])
def test_nonfinite_retry_delay_is_unknown(bad):
    assert parse_duration(bad) is None


@pytest.mark.parametrize("field", ["limit", "remaining"])
@pytest.mark.parametrize("bad", _BAD)
def test_invalid_header_bucket_does_not_poison_other_buckets(field, bad):
    headers = {"x-ratelimit-limit-tokens": "100", "x-ratelimit-remaining-tokens": "50",
               "x-ratelimit-limit-requests": "20", "x-ratelimit-remaining-requests": "10"}
    headers[f"x-ratelimit-{field}-tokens"] = bad
    readings = parse_rate_limit_headers(headers)
    assert [reading.bucket for reading in readings] == ["requests"]
    assert readings[0].limit == 20 and readings[0].remaining == 10


@pytest.mark.parametrize("bad", _BAD)
def test_invalid_usage_header_can_fall_back_to_another_real_header(bad):
    assert header_usage({"anthropic-input-tokens": bad, "x-input-tokens": "7",
                         "x-output-tokens": "2"}) == {"input_tokens": 7, "output_tokens": 2}
    assert header_usage({"anthropic-input-tokens": bad}) == {}


def test_invalid_reset_does_not_erase_valid_rate_limits():
    reading, = parse_rate_limit_headers({"anthropic-ratelimit-tokens-limit": "100",
                                         "anthropic-ratelimit-tokens-remaining": "25",
                                         "anthropic-ratelimit-tokens-reset": "Infinity"})
    assert reading.limit == 100 and reading.remaining == 25
    assert reading.reset_after_s is None


@pytest.mark.parametrize("raw,expected", [("0", 0), ("120", 120), ("1h2m3s", 3723), ("1.5s", 1.5)])
def test_finite_duration_formats_remain(raw, expected):
    assert parse_duration(raw) == expected
    assert math.isfinite(parse_duration(raw))


def test_real_zero_header_usage_is_not_missing():
    assert header_usage({"x-input-tokens": "0", "x-output-tokens": "0"}) == {
        "input_tokens": 0, "output_tokens": 0,
    }
