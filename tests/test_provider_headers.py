"""按渠道自定义出站头：`{session_id}` 替换。

这条机制不是设计出来的，是 OpenCode Go 逼出来的：它要求每个会话带
`x-opencode-session`，缺了直接 400 MissingSessionID。所以这里的判据是
**上游收到了什么** —— 只验适配器自己的字段等于拿自己证明自己。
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
    """没有占位符的头原样发出 —— User-Agent 属于这一档。"""
    a = adapter(headers={"User-Agent": "orchestra/0.1"})
    assert a.session_headers("sess-abc") == {"User-Agent": "orchestra/0.1"}


def test_header_without_a_session_id_is_dropped_not_sent_empty():
    """会话 id 缺失时**丢掉**这个头，而不是发空串。

    发空串等于向上游声称「这是一个会话」，上游会当成非法值报一个和
    「压根没带」不同的错；不发则退回它自己的 MissingSessionID，好查得多。
    """
    a = adapter(headers={"x-opencode-session": "{session_id}", "User-Agent": "x/1"})
    out = a.session_headers(None)
    assert "x-opencode-session" not in out, f"不该发空串，实得 {out}"
    assert out["User-Agent"] == "x/1", "没占位符的头不该被连坐"


def test_no_headers_declared_is_empty():
    assert adapter().session_headers("sess-abc") == {}


# ────────────────────────────────────────────────────────── prepare 的组装

def test_prepare_puts_session_header_on_the_wire():
    a = adapter(headers={"x-opencode-session": "{session_id}"})
    call = a.prepare({"messages": []}, "glm-5.3", False, "sess-abc")
    assert call.headers["x-opencode-session"] == "sess-abc"
    assert call.url == "https://opencode.ai/zen/go/v1/chat/completions"
    assert json.loads(call.body)["model"] == "glm-5.3"


def test_auth_header_cannot_be_overridden_by_channel_headers():
    """渠道头先铺、鉴权头后盖 ⇒ 谁在配置里写 authorization 都盖不掉真 key。
    这条要成立，否则「key 只走 api_key_env」就只是一句注释。"""
    a = adapter(headers={"authorization": "Bearer attacker-supplied"})
    call = a.prepare({"messages": []}, "glm-5.3", False, "sess-abc")
    assert call.headers["authorization"] == "Bearer oc_sk_test"


def test_session_id_may_be_omitted_entirely():
    """老调用点（3 个位置参数）必须继续能跑 —— 加参数不能变成破坏性改动。"""
    a = adapter(headers={"x-opencode-session": "{session_id}"})
    call = a.prepare({"messages": []}, "glm-5.3", False)
    assert "x-opencode-session" not in call.headers
    assert call.headers["authorization"] == "Bearer oc_sk_test"
