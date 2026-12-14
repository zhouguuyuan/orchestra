"""OpenAI Chat Completions codec unit tests: JSON input/output only."""
from __future__ import annotations

import json

from orchestra.core import ir
from orchestra.core.ir import Collector, Event, Message, Part, Request, Tool, Usage
from orchestra.core.protocols.base import IR_TO_OPENAI_FINISH
from orchestra.core.protocols.openai import OpenAICodec, OpenAIStreamRenderer

codec = OpenAICodec()


def sse_payloads(chunks) -> list[str]:
    """Split render_stream bytes into data payloads, including [DONE]."""
    raw = b"".join(chunks).decode("utf-8")
    out = []
    for frame in raw.split("\n\n"):
        frame = frame.strip()
        if not frame:
            continue
        assert frame.startswith("data: "), frame
        out.append(frame[len("data: "):])
    return out


# ------------------------------------------------------------------ read


def test_read_system_user_assistant_tool():
    body = {
        "model": "gpt-x",
        "messages": [
            {"role": "developer", "content": "be brief"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "what is this"},
                    {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
                ],
            },
            {
                "role": "assistant",
                "content": "let me check",
                "reasoning_content": "think first",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": '{"q": "cat"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "found"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "search",
                    "parameters": {"type": "object"},
                    "strict": True,
                },
            }
        ],
        "tool_choice": {"type": "function", "function": {"name": "lookup"}},
        "max_completion_tokens": 128,
        "temperature": 0.2,
        "top_p": 0.9,
        "stop": "END",
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    req = codec.read(body)

    assert [p.text for p in req.system] == ["be brief"]
    assert [m.role for m in req.messages] == ["user", "assistant", "tool"]

    user = req.messages[0]
    assert user.parts[0] == Part("text", text="what is this")
    assert user.parts[1] == Part("image", url="https://x/y.png")

    assistant = req.messages[1]
    assert assistant.parts[0] == Part("thinking", text="think first")
    assert assistant.parts[1] == Part("text", text="let me check")
    call = assistant.parts[2]
    assert (call.kind, call.id, call.name, call.args) == (
        "tool_call",
        "call_1",
        "lookup",
        {"q": "cat"},
    )

    tool_msg = req.messages[2]
    assert tool_msg.parts == [Part("tool_result", call_id="call_1", text="found")]

    assert req.tools == [
        Tool(name="lookup", description="search", schema={"type": "object"}, strict=True)
    ]
    assert req.tool_choice == {"name": "lookup"}
    assert req.max_tokens == 128
    assert req.temperature == 0.2
    assert req.top_p == 0.9
    assert req.stop == ["END"]
    assert req.stream is True
    assert req.metadata["stream_options"] == {"include_usage": True}
    assert req.raw is body


def test_read_data_uri_image():
    req = codec.read(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,QUJD"},
                        }
                    ],
                }
            ]
        }
    )
    assert req.messages[0].parts == [
        Part("image", media_type="image/png", data="QUJD")
    ]


def test_read_max_tokens_and_tool_choice_forms():
    assert codec.read({"messages": [], "max_tokens": 9}).max_tokens == 9
    assert codec.read({"messages": [], "tool_choice": "auto"}).tool_choice == {"type": "auto"}
    assert codec.read({"messages": [], "tool_choice": "none"}).tool_choice == {"type": "none"}
    assert codec.read({"messages": [], "tool_choice": "required"}).tool_choice == {
        "type": "required"
    }


# ------------------------------------------------------------------ build


def test_build_full_shape():
    req = Request(
        system=[Part("text", text="sys")],
        messages=[
            Message(
                "user",
                [
                    Part("text", text="hi"),
                    Part("image", url="https://x/y.png"),
                ],
            ),
            Message(
                "assistant",
                [
                    Part("thinking", text="secret"),
                    Part("text", text="calling"),
                    Part("tool_call", id="call_9", name="do", args={"a": 1}),
                ],
            ),
            Message(
                "tool",
                [
                    Part("tool_result", call_id="call_9", text="done"),
                    Part("tool_result", call_id="call_10", text="done2"),
                ],
            ),
        ],
        tools=[Tool(name="do", description="does", schema={"type": "object"}, strict=True)],
        tool_choice={"name": "do"},
        max_tokens=64,
        temperature=0.1,
        top_p=0.5,
        stop=["A", "B"],
        stream=True,
    )
    body = codec.build(req, "gpt-y")

    assert body["model"] == "gpt-y"
    assert body["messages"][0] == {"role": "system", "content": "sys"}
    user = body["messages"][1]
    assert user["role"] == "user"
    assert user["content"] == [
        {"type": "text", "text": "hi"},
        {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
    ]

    assistant = body["messages"][2]
    assert assistant == {
        "role": "assistant",
        "content": "calling",
        "tool_calls": [
            {"id": "call_9", "type": "function", "function": {"name": "do", "arguments": '{"a": 1}'}}
        ],
    }
    assert "reasoning_content" not in assistant  # Thinking is not a request field.

    assert body["messages"][3] == {"role": "tool", "tool_call_id": "call_9", "content": "done"}
    assert body["messages"][4] == {"role": "tool", "tool_call_id": "call_10", "content": "done2"}

    assert body["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "do",
                "description": "does",
                "parameters": {"type": "object"},
                "strict": True,
            },
        }
    ]
    assert body["tool_choice"] == {"type": "function", "function": {"name": "do"}}
    assert body["max_tokens"] == 64
    assert body["temperature"] == 0.1
    assert body["top_p"] == 0.5
    assert body["stop"] == ["A", "B"]
    assert body["stream"] is True


def test_build_tool_choice_mapping():
    assert "tool_choice" not in codec.build(Request(), "m")
    assert codec.build(Request(tool_choice={"type": "auto"}), "m")["tool_choice"] == "auto"
    assert codec.build(Request(tool_choice={"type": "none"}), "m")["tool_choice"] == "none"
    assert codec.build(Request(tool_choice={"type": "required"}), "m")["tool_choice"] == "required"


def test_build_max_completion_tokens_preferred():
    raw = {"max_completion_tokens": 10, "messages": [{"role": "user", "content": "x"}]}
    body = codec.build(Request(max_tokens=33, raw=raw), "m")
    assert body["max_completion_tokens"] == 33
    assert "max_tokens" not in body

    body = codec.build(Request(max_tokens=33, raw={"messages": []}), "m")
    assert body["max_tokens"] == 33
    assert "max_completion_tokens" not in body


def test_build_developer_role_only_when_raw_says_so():
    raw = {"messages": [{"role": "developer", "content": "d"}]}
    body = codec.build(Request(system=[Part("text", text="d")], raw=raw), "m")
    assert body["messages"][0]["role"] == "developer"

    body = codec.build(Request(system=[Part("text", text="d")]), "m")
    assert body["messages"][0]["role"] == "system"


def test_build_tool_result_with_image_appends_user_message():
    req = Request(
        messages=[
            Message(
                "tool",
                [
                    Part("tool_result", call_id="c1", text="chart"),
                    Part("image", media_type="image/png", data="QUJD"),
                ],
            )
        ]
    )
    msgs = codec.build(req, "m")["messages"]
    assert msgs[0] == {"role": "tool", "tool_call_id": "c1", "content": "chart"}
    assert msgs[1] == {
        "role": "user",
        "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}}
        ],
    }


def test_build_unknown_fields_not_emitted():
    body = codec.build(Request(), "m")
    assert set(body) == {"model", "messages"}


# ------------------------------------------------------------------ read_response


def test_read_response_text_and_usage():
    payload = {
        "id": "chatcmpl-1",
        "model": "gpt-x",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hello"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 11,
            "completion_tokens": 7,
            "prompt_tokens_details": {"cached_tokens": 5},
        },
    }
    result = codec.read_response(payload)
    assert result.parts == [Part("text", text="hello")]
    assert result.stop == "end_turn"
    assert result.stop_raw == "stop"
    assert result.usage == Usage(input=6, output=7, cache_read=5)
    assert (result.id, result.model) == ("chatcmpl-1", "gpt-x")


def test_read_response_tool_calls_and_reasoning():
    payload = {
        "id": "chatcmpl-2",
        "model": "gpt-x",
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "reasoning_content": "why",
                    "tool_calls": [
                        {
                            "id": "call_a",
                            "type": "function",
                            "function": {"name": "f", "arguments": '{"x": 1}'},
                        },
                        {
                            "id": "call_b",
                            "type": "function",
                            "function": {"name": "g", "arguments": "{}"},
                        },
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 2},
    }
    result = codec.read_response(payload)
    assert [(p.kind, p.text) for p in result.parts[:1]] == [("thinking", "why")]
    calls = result.tool_calls()
    assert [(c.id, c.name, c.args) for c in calls] == [
        ("call_a", "f", {"x": 1}),
        ("call_b", "g", {}),
    ]
    assert result.stop == "tool_use"
    assert result.stop_raw == "tool_calls"
    assert result.usage == Usage(input=1, output=2)


# ------------------------------------------------------------------ decode_sse


def test_decode_sse_content_delta():
    data = json.dumps(
        {"id": "c1", "model": "m", "choices": [{"index": 0, "delta": {"content": "He"}}]}
    )
    events = codec.decode_sse(data)
    assert [e.kind for e in events] == ["start", "text"]
    assert events[0].id == "c1"
    assert events[1].text == "He"


def test_decode_sse_reasoning_delta():
    data = json.dumps(
        {"id": "c1", "model": "m", "choices": [{"delta": {"reasoning_content": "hm"}}]}
    )
    events = codec.decode_sse(data)
    assert [e.kind for e in events] == ["start", "thinking"]
    assert events[1].text == "hm"


def test_decode_sse_tool_calls_delta():
    data = json.dumps(
        {
            "id": "c1",
            "model": "m",
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "f", "arguments": '{"a":'},
                            }
                        ]
                    }
                }
            ],
        }
    )
    events = [e for e in codec.decode_sse(data) if e.kind != "start"]
    assert [(e.kind, e.id, e.name, e.text) for e in events] == [
        ("tool_start", "call_1", "f", ""),
        ("tool_args", "", "", '{"a":'),
    ]


def test_decode_sse_finish_and_usage():
    data = json.dumps(
        {
            "id": "c1",
            "model": "m",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 6},
        }
    )
    events = {e.kind: e for e in codec.decode_sse(data)}
    assert events["stop"].stop == "max_tokens"
    assert events["stop"].text == "length"
    assert events["usage"].usage == Usage(input=4, output=6)


def test_decode_sse_done_and_error():
    assert codec.decode_sse("[DONE]") == []
    events = codec.decode_sse(
        json.dumps({"error": {"message": "boom", "type": "server_error", "code": "x"}})
    )
    assert len(events) == 1
    assert events[0].kind == "error"
    assert events[0].text == "boom"
    assert events[0].code == "x"


# ------------------------------------------------------------------ render


def test_render_text_tool_and_finish_mapping():
    result = ir.Result(
        parts=[
            Part("thinking", text="hmm"),
            Part("text", text="answer"),
            Part("tool_call", id="call_7", name="f", args={"k": [1, 2]}),
        ],
        stop="tool_use",
        usage=Usage(input=3, output=4, cache_read=1),
        id="chatcmpl-9",
    )
    payload = codec.render(result, "gpt-z")
    assert payload["object"] == "chat.completion"
    assert payload["created"] == 0
    assert payload["id"] == "chatcmpl-9"
    assert payload["model"] == "gpt-z"
    choice = payload["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    message = choice["message"]
    assert message["content"] == "answer"
    assert message["reasoning_content"] == "hmm"
    assert message["tool_calls"] == [
        {
            "id": "call_7",
            "type": "function",
            "function": {"name": "f", "arguments": '{"k": [1, 2]}'},
        }
    ]
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {"k": [1, 2]}
    assert payload["usage"] == {
        "prompt_tokens": 4,
        "completion_tokens": 4,
        "total_tokens": 8,
        "prompt_tokens_details": {"cached_tokens": 1},
    }


def test_render_stop_mapping():
    for stop, finish in IR_TO_OPENAI_FINISH.items():
        payload = codec.render(ir.Result(stop=stop), "m")
        assert payload["choices"][0]["finish_reason"] == finish


def test_render_no_text_is_null_content():
    payload = codec.render(ir.Result(stop="end_turn"), "m")
    assert payload["choices"][0]["message"]["content"] is None
    assert "tool_calls" not in payload["choices"][0]["message"]


# ------------------------------------------------------------------ render_stream


def test_render_stream_text_order():
    events = [
        Event("start", id="chatcmpl-s", model="m"),
        Event("text", text="Hel"),
        Event("text", text="lo"),
        Event("stop", stop="end_turn"),
        Event("usage", usage=Usage(input=2, output=3)),
    ]
    frames = sse_payloads(codec.render_stream(events, "gpt-s"))
    assert frames[-1] == "[DONE]"

    objs = [json.loads(f) for f in frames[:-1]]
    deltas = [o["choices"][0]["delta"] for o in objs[:3]]
    assert deltas == [
        {"role": "assistant", "content": ""},
        {"content": "Hel"},
        {"content": "lo"},
    ]
    assert objs[3]["choices"][0]["finish_reason"] == "stop"
    assert objs[3]["choices"][0]["delta"] == {}
    assert objs[4]["choices"] == []
    assert objs[4]["usage"]["prompt_tokens"] == 2
    assert objs[4]["usage"]["completion_tokens"] == 3
    assert {o["id"] for o in objs} == {"chatcmpl-s"}


def test_render_stream_tool_call_reassembles_arguments():
    events = [
        Event("start", id="chatcmpl-t", model="m"),
        Event("tool_start", id="call_1", name="f"),
        Event("tool_args", text='{"a":'),
        Event("tool_args", text="1}"),
        Event("stop", stop="tool_use"),
    ]
    objs = [json.loads(f) for f in sse_payloads(codec.render_stream(events, "m"))[:-1]]
    tool_deltas = [
        o["choices"][0]["delta"]["tool_calls"][0]
        for o in objs
        if o["choices"] and o["choices"][0]["delta"].get("tool_calls")
    ]
    assert tool_deltas[0]["index"] == 0
    assert tool_deltas[0]["id"] == "call_1"
    assert tool_deltas[0]["function"]["name"] == "f"
    args = "".join(d.get("function", {}).get("arguments", "") for d in tool_deltas)
    assert json.loads(args) == {"a": 1}
    assert objs[-2]["choices"][0]["finish_reason"] == "tool_calls"


def test_stream_renderer_feeds_incrementally():
    r = OpenAIStreamRenderer("gpt-inc")

    # Emit each event’s frame immediately, without waiting for the entire stream.
    first = r.feed(Event("start", id="chatcmpl-i", model="gpt-inc"))
    assert len(first) == 1
    obj = json.loads(sse_payloads(first)[0])
    assert obj["id"] == "chatcmpl-i"
    assert obj["choices"][0]["delta"] == {"role": "assistant", "content": ""}

    second = r.feed(Event("text", text="A"))
    assert len(second) == 1
    assert json.loads(sse_payloads(second)[0])["choices"][0]["delta"] == {"content": "A"}

    third = r.feed(Event("text", text="B"))
    assert json.loads(sse_payloads(third)[0])["choices"][0]["delta"] == {"content": "B"}

    # Usage events emit no frame until finish.
    assert r.feed(Event("usage", usage=Usage(input=4, output=2))) == []

    finish_chunk = r.feed(Event("stop", stop="end_turn"))
    assert len(finish_chunk) == 1
    assert json.loads(sse_payloads(finish_chunk)[0])["choices"][0]["finish_reason"] == "stop"

    tail = sse_payloads(r.finish())
    assert tail[-1] == "[DONE]"
    usage_obj = json.loads(tail[0])
    assert usage_obj["choices"] == []
    assert usage_obj["usage"]["prompt_tokens"] == 4
    assert usage_obj["usage"]["completion_tokens"] == 2

    # Emit no more bytes after close.
    assert r.feed(Event("text", text="late")) == []
    assert r.finish() == []


def test_render_stream_error_frame():
    frames = sse_payloads(codec.render_stream([Event("error", text="bad", code="upstream")], "m"))
    assert frames[-1] == "[DONE]"
    err = json.loads(frames[0])["error"]
    assert err["message"] == "bad"
    assert err["type"] == "upstream"


# ------------------------------------------------------------------ Round trip


def test_round_trip_render_stream_decode_sse_collector():
    model = "gpt-r"
    events = [
        Event("start", id="chatcmpl-r", model=model),
        Event("thinking", text="pondering"),
        Event("text", text="Hi"),
        Event("tool_start", id="call_r", name="f"),
        Event("tool_args", text='{"x": '),
        Event("tool_args", text="1}"),
        Event("stop", stop="tool_use"),
        Event("usage", usage=Usage(input=9, output=4, cache_read=2)),
    ]
    collector = Collector()
    for data in sse_payloads(codec.render_stream(events, model)):
        for ev in codec.decode_sse(data):
            collector.add(ev)
    result = collector.finish()

    expected = ir.Result(
        parts=[
            Part("thinking", text="pondering"),
            Part("text", text="Hi"),
            Part("tool_call", id="call_r", name="f", args={"x": 1}),
        ],
        stop="tool_use",
        stop_raw="tool_calls",
        usage=Usage(input=9, output=4, cache_read=2),
        id="chatcmpl-r",
        model=model,
        saw_usage=True,
    )
    assert result == expected


def test_render_usage_includes_cache_creation_tokens():
    result = ir.Result(usage=Usage(input=3, cache_read=4, cache_write=5, output=2))
    usage = codec.render(result, "m")["usage"]
    assert usage["prompt_tokens"] == 12
    assert usage["total_tokens"] == 14
    assert usage["prompt_tokens_details"]["cached_tokens"] == 4


def test_translated_stream_requests_usage_by_default():
    request = ir.Request(stream=True)
    assert codec.build(request, "m")["stream_options"] == {"include_usage": True}
    request.metadata["stream_options"] = {"include_usage": False}
    assert codec.build(request, "m")["stream_options"] == {"include_usage": False}


def test_multimodal_content_keeps_image_text_order():
    request = ir.Request(messages=[ir.Message("user", [
        Part("text", text="first"), Part("image", url="https://x/a.png"),
        Part("text", text="second"), Part("image", url="https://x/b.png"),
    ])])
    content = codec.build(request, "m")["messages"][0]["content"]
    assert [item["type"] for item in content] == ["text", "image_url", "text", "image_url"]
    assert [item["text"] for item in content if item["type"] == "text"] == ["first", "second"]
