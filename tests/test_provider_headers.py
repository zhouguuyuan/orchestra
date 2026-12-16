"""Custom outbound headers per channel:`{session_id}` substitution.

OpenCode Go requires each session to carry
`x-opencode-session`or returns 400 MissingSessionID. The criterion therefore checks
what upstream received, not the adapter’s own self-reported fields.
"""
from __future__ import annotations

import json

from orchestra.providers.openai_compat import OpenAICompatAdapter
from orchestra.types import ProviderSpec


def spec(**kw) -> ProviderSpec:
    base = dict(
        id="go_test",
        adapter="openai_compatible",
        base_url="https://opencode.ai/zen/go",
        api_key_env="LG_T_GO_KEY",
        cache_domain="go_test",
    )
    base.update(kw)
    return ProviderSpec(**base)


def adapter(**kw) -> OpenAICompatAdapter:
    return OpenAICompatAdapter(spec(**kw), "oc_sk_test")


# ────────────────────────────────────────────────────────── session_headers

def test_prepare_compact_utf8_preserves_nested_values_and_query():
    body = {"messages": [{"role": "user", "content": "中文🚀  A, B: C\n" * 64}],
            "tools": [{"name": "fn", "arguments": '{"arg": "  "}'}], "model": "alias"}
    call = adapter().prepare(body, "wire", False, query="beta=true")
    expected = {**body, "model": "wire", "stream": False}
    assert json.loads(call.body) == expected
    assert len(call.body) < len(json.dumps(expected, ensure_ascii=False).encode())
    assert "中文🚀".encode() in call.body
    assert call.url.endswith("?beta=true") and body["model"] == "alias" and "stream" not in body
    escaped = adapter().prepare({"messages": ["\ud800"]}, "wire", False)
    assert json.loads(escaped.body)["messages"] == ["\ud800"]


def test_session_id_placeholder_is_substituted():
    a = adapter(headers={"x-opencode-session": "{session_id}"})
    assert a.session_headers("sess-abc") == {"x-opencode-session": "sess-abc"}


def test_static_header_passes_through_unchanged():
    """Headers without placeholders pass through unchanged, including User-Agent."""
    a = adapter(headers={"User-Agent": "orchestra/0.1"})
    assert a.session_headers("sess-abc") == {"User-Agent": "orchestra/0.1"}


def test_header_without_a_session_id_is_dropped_not_sent_empty():
    """Drop a session header when its ID is missing rather than sending an empty string.

    An empty string claims a session exists and produces a different invalid-value error
    from absence; omission preserves the clearer MissingSessionID diagnosis.
    """
    a = adapter(headers={"x-opencode-session": "{session_id}", "User-Agent": "x/1"})
    out = a.session_headers(None)
    assert "x-opencode-session" not in out, f"Must not send an empty header; observed {out}"
    assert out["User-Agent"] == "x/1", "Headers without placeholders must remain unaffected"


def test_no_headers_declared_is_empty():
    assert adapter().session_headers("sess-abc") == {}


# ---------------------------------------------------------- prepare assembly

def test_prepare_puts_session_header_on_the_wire():
    a = adapter(headers={"x-opencode-session": "{session_id}"})
    call = a.prepare({"messages": []}, "glm-5.3", False, "sess-abc")
    assert call.headers["x-opencode-session"] == "sess-abc"
    assert call.url == "https://opencode.ai/zen/go/v1/chat/completions"
    assert json.loads(call.body)["model"] == "glm-5.3"


def test_auth_header_cannot_be_overridden_by_channel_headers():
    """Populate channel headers first, then authentication, so configured authorization cannot override the actual key.
    Otherwise keys-only-through-api_key_env would be merely a comment."""
    a = adapter(headers={"authorization": "Bearer attacker-supplied"})
    call = a.prepare({"messages": []}, "glm-5.3", False, "sess-abc")
    assert call.headers["authorization"] == "Bearer oc_sk_test"


def test_session_id_may_be_omitted_entirely():
    """Existing callers with three positional arguments must still work; added parameters must not break them."""
    a = adapter(headers={"x-opencode-session": "{session_id}"})
    call = a.prepare({"messages": []}, "glm-5.3", False)
    assert "x-opencode-session" not in call.headers
    assert call.headers["authorization"] == "Bearer oc_sk_test"
