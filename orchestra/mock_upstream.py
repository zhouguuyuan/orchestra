"""Local mock upstream for exercising the entire gateway without real API keys and producing readings.

Simulated observable behavior:
  - Normal usage and rate-limit response headers
  -429 after --exhaust-after, distinguishing rate limits from quota exhaustion
  - Optional500 /401 / delay injection
  - SSE streaming with an include_usage final packet

Usage:
    python -m orchestra.mock_upstream --port 9101 --name plan_a --exhaust-after 3
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse


class MockState:
    def __init__(self, name: str, exhaust_after: int | None, fail_mode: str,
                 delay_s: float, token_limit_per_min: int) -> None:
        self.name = name
        self.exhaust_after = exhaust_after
        self.fail_mode = fail_mode
        self.delay_s = delay_s
        self.token_limit_per_min = token_limit_per_min
        self.count = 0
        self.tokens_used = 0
        # Count protocols separately to verify whether Anthropic requests reached OpenAI endpoints.
        # Response bodies alone are insufficient: a wrong-protocol request might still receive200.
        self.paths = {"anthropic": 0, "openai": 0}
        # Last received request headers verify per-channel outbound headers and session substitution.
        # Assert what upstream actually received, not gateway objects describing its own intentions.
        # Reading gateway fields alone would be circular evidence.
        self.last_headers: dict[str, str] = {}
        self.last_body: dict = {}
        # Likewise retain the last received query string, excluding "?". Query passthrough needs evidence
        # from upstream; the gateway’s own query records only intent, not receipt.
        self.last_query: str = ""

    def rate_headers(self) -> dict[str, str]:
        remaining = max(0, self.token_limit_per_min - self.tokens_used)
        return {
            "x-ratelimit-limit-tokens": str(self.token_limit_per_min),
            "x-ratelimit-remaining-tokens": str(remaining),
            "x-ratelimit-reset-tokens": "60s",
            "x-ratelimit-limit-requests": "1000",
            "x-ratelimit-remaining-requests": "999",
            "x-ratelimit-reset-requests": "1s",
        }

    def next_verdict(self) -> tuple[int, dict | None, dict]:
        """Return (status, error_body, extra_headers)."""
        self.count += 1
        if self.fail_mode == "500":
            return 500, {"error": {"type": "server_error", "message": "boom"}}, {}
        if self.fail_mode == "500_once":
            # Inject one transient failure to verify temporary total route failure does not become503.
            # Later requests follow the normal path; count already incremented on function entry.
            if self.count <= 1:
                return 500, {"error": {"type": "server_error", "message": "blip"}}, {}
            return 200, None, {}
        if self.fail_mode == "401":
            return 401, {"error": {"type": "authentication_error",
                                   "message": "invalid api key"}}, {}
        if self.fail_mode == "401_antigravity_token":
            return 401, {"error": {"type": "authentication_error",
                                   "message": "Authentication failed. Make sure Antigravity is running with a valid token."}}, {}
        if self.fail_mode == "429_rpm":
            return 429, {"error": {"type": "rate_limit_error",
                                   "message": "rate limit exceeded"}}, {"retry-after": "1"}
        if self.fail_mode == "429_quota":
            return 429, {"error": {"type": "insufficient_quota",
                                   "message": "You exceeded your current quota"}}, {}
        if self.fail_mode == "400_invalid_request":
            return 400, {"error": {"type": "invalid_request_error",
                                   "message": "messages: field required"}}, {}
        if self.fail_mode == "400_resource_exhausted":
            # Observed Google/Antigravity response shape on 2026-10-24: quota exhaustion wrapped in400.
            # Previously classified as nonretryable invalid_request, returning400 directly to the client.
            return 400, {"type": "error", "error": {
                "type": "invalid_request_error",
                "message": "400 RESOURCE_EXHAUSTED: You have exhausted your capacity "
                           "on gemini-3. Quota will reset after 1h59m59s.",
            }}, {}
        if self.exhaust_after is not None and self.count > self.exhaust_after:
            return 429, {"error": {"type": "insufficient_quota",
                                   "message": "plan quota exhausted"}}, {"retry-after": "3600"}
        return 200, None, {}


def build_app(state: MockState) -> FastAPI:
    app = FastAPI(title=f"mock-upstream-{state.name}")

    async def handle(request: Request, protocol: str):
        state.paths[protocol] = state.paths.get(protocol, 0) + 1
        state.last_headers = {k.lower(): v for k, v in request.headers.items()}
        state.last_query = request.url.query
        body = await request.json()
        state.last_body = body
        if state.fail_mode == "reject_inline_tool_definition":
            inline_definition = any(
                isinstance(msg, dict)
                and isinstance(msg.get("content"), list)
                and any(
                    isinstance(block, dict)
                    and block.get("type") == "tool_addition"
                    and isinstance(block.get("tool"), dict)
                    and block["tool"].get("type") == "tool_definition"
                    for block in msg["content"]
                )
                for msg in body.get("messages", [])
            )
            if inline_definition:
                return JSONResponse({"error": {"type": "invalid_request_error",
                    "message": "messages[4].content: unknown variant `tool_definition`, expected `tool_reference`"}}, status_code=422)
        if state.fail_mode == "400_thinking_echo" and not _echoes_thinking(body):
            # DeepSeek `/anthropic` Endpoint criterion observed on 2026-10-29: thinking
            # with tool_use but no thinking block in the last assistant turn produces 400.
            # Verify outbound placeholder insertion rather than a400 exhausting the entire fallback chain.
            return JSONResponse({"error": {"type": "invalid_request_error",
                "message": "The `content[].thinking` in the thinking mode must be "
                           "passed back to the API."}}, status_code=400)
        if state.delay_s:
            await asyncio.sleep(state.delay_s)

        status, err, extra = state.next_verdict()
        if status != 200:
            headers = state.rate_headers()
            headers.update(extra)
            return JSONResponse(err, status_code=status, headers=headers)

        # Reasoning models may return 200 with thinking only and no visible text under insufficient budgets.
        # Increase max_tokens and retry on this channel; do not record the route as failed.
        if (
            state.fail_mode == "thinking_only_small"
            and protocol == "anthropic"
            and not body.get("stream")
            and 0 < int(body.get("max_tokens") or 0) < 1024
        ):
            return JSONResponse(
                {
                    "id": f"msg_{uuid.uuid4().hex[:12]}",
                    "type": "message",
                    "role": "assistant",
                    "model": body.get("model"),
                    "content": [{"type": "thinking", "thinking": "pondering..."}],
                    "stop_reason": "max_tokens",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 10, "output_tokens": 4},
                },
                headers={**state.rate_headers(), "x-mock-provider": state.name},
            )

        prompt_tokens = max(1, len(json.dumps(body.get("messages") or [])) // 4)
        cached = int(prompt_tokens * 0.6)
        completion_tokens = 12
        state.tokens_used += prompt_tokens + completion_tokens
        stream = bool(body.get("stream"))
        headers = state.rate_headers()
        headers["x-mock-provider"] = state.name

        if protocol == "anthropic":
            usage = {
                "input_tokens": prompt_tokens - cached,
                "output_tokens": completion_tokens,
                "cache_read_input_tokens": cached,
                "cache_creation_input_tokens": 0,
            }
        else:
            usage = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "prompt_tokens_details": {"cached_tokens": cached},
            }

        if not stream:
            if protocol == "anthropic":
                return JSONResponse(
                    {
                        "id": f"msg_{uuid.uuid4().hex[:12]}",
                        "type": "message",
                        "role": "assistant",
                        "model": body.get("model"),
                        "content": [{"type": "text", "text": f"hello from {state.name}"}],
                        "stop_reason": "end_turn",
                        "usage": usage,
                    },
                    headers=headers,
                )
            return JSONResponse(
                {
                    "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                    "object": "chat.completion",
                    "model": body.get("model"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant",
                                        "content": f"hello from {state.name}"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": usage,
                },
                headers=headers,
            )

        async def sse():
            if protocol == "anthropic":
                yield _ev("message_start", {
                    "type": "message_start",
                    "message": {"id": "msg_x", "role": "assistant",
                                "model": body.get("model"), "usage": usage},
                })
                for i, piece in enumerate([f"hello ", f"from {state.name}"]):
                    yield _ev("content_block_delta", {
                        "type": "content_block_delta", "index": 0,
                        "delta": {"type": "text_delta", "text": piece},
                    })
                yield _ev("message_delta", {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": completion_tokens},
                })
                yield _ev("message_stop", {"type": "message_stop"})
            else:
                yield _ev(None, {"id": "chatcmpl-x", "object": "chat.completion.chunk",
                                 "model": body.get("model"),
                                 "choices": [{"index": 0, "delta": {"role": "assistant"},
                                              "finish_reason": None}]})
                for piece in ["hello ", f"from {state.name}"]:
                    yield _ev(None, {"id": "chatcmpl-x", "object": "chat.completion.chunk",
                                     "model": body.get("model"),
                                     "choices": [{"index": 0, "delta": {"content": piece},
                                                  "finish_reason": None}]})
                # OpenAI successful SSE must include an explicit finish_reason; compatible clients
                # such as cli-proxy-api otherwise consider the stream incomplete. Error/interruption paths
                # bypass this branch; never synthesize successful termination for failures.
                yield _ev(None, {"id": "chatcmpl-x", "object": "chat.completion.chunk",
                                 "model": body.get("model"),
                                 "choices": [{"index": 0, "delta": {},
                                              "finish_reason": "stop"}]})
                yield _ev(None, {"id": "chatcmpl-x", "object": "chat.completion.chunk",
                                 "model": body.get("model"), "choices": [],
                                 "usage": usage})
                yield "data: [DONE]\n\n"

        return StreamingResponse(sse(), media_type="text/event-stream", headers=headers)

    @app.post("/v1/messages")
    async def messages(request: Request):
        return await handle(request, "anthropic")

    @app.get("/account-limits")
    async def account_limits():
        """Antigravity proxy quota endpoint: always reports ample capacity.

        This permits the `usage.format: antigravity_limits` + `live_readout` path
        to run in E2E: upstream400 says exhausted quota while readings say100% remains,
        which is the capacity-shedding criterion in router.capacity_shed. Never vary it with fail_mode,
        which would erase the contradictory-readings condition under test.
        """
        # Keys match the route model names in E2E configuration; `write_config` has models
        # `claude-opus-4-6`); `parse_antigravity_limits` and reads quota by model name.
        model = "claude-opus-4-6"
        return {
            "accounts": [{
                "email": "mock@example.com", "status": "ok", "isInvalid": False,
                "modelRateLimits": {model: {"isRateLimited": False}},
                "limits": {model: {"remaining": "100%",
                                   "remainingFraction": 0.9999,
                                   "resetTime": "2099-01-01T00:00:00Z"}},
            }]
        }

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        return await handle(request, "openai")

    @app.get("/_mock/stats")
    async def stats():
        return {"name": state.name, "count": state.count,
                "tokens_used": state.tokens_used, "fail_mode": state.fail_mode,
                "exhaust_after": state.exhaust_after, "paths": dict(state.paths),
                "last_headers": dict(state.last_headers),
                "last_body": state.last_body,
                "last_query": state.last_query}

    @app.post("/_mock/reset")
    async def reset():
        state.count = 0
        state.tokens_used = 0
        state.paths = {"anthropic": 0, "openai": 0}
        state.last_headers = {}
        state.last_body = {}
        state.last_query = ""
        return {"ok": True}

    @app.post("/_mock/fail")
    async def fail(mode: str = "none", exhaust_after: int | None = None):
        """Change mock failure behavior at runtime:`--fail-mode` is a startup argument and cannot modify an already running mock upstream.

        Recovery tests need the same route to fail then succeed in one test,
        so this endpoint enables testing return to Plan after fallback.
        """
        state.fail_mode = mode
        if exhaust_after is not None:
            state.exhaust_after = exhaust_after
        return {"ok": True, "fail_mode": state.fail_mode,
                "exhaust_after": state.exhaust_after}

    return app


def _ev(name: str | None, obj: dict) -> str:
    prefix = f"event: {name}\n" if name else ""
    return prefix + "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def _echoes_thinking(body: dict) -> bool:
    """`400_thinking_echo` criterion: thinking mode with tool_use in the final assistant turn
    requires a replayed thinking block, matching observed DeepSeek `/anthropic` endpoint behavior."""
    thinking = body.get("thinking")
    if not (isinstance(thinking, dict) and thinking.get("type") == "enabled"):
        return True
    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) < 2:
        return True
    for i in range(len(messages) - 2, -1, -1):
        msg = messages[i]
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            content = msg.get("content")
            if not isinstance(content, list):
                return True
            types = {b.get("type") for b in content if isinstance(b, dict)}
            return "tool_use" not in types or "thinking" in types
    return True


FAIL_MODES = (
    "none",
    "500",
    "500_once",
    "401",
    "401_antigravity_token",
    "429_rpm",
    "429_quota",
    "400_resource_exhausted",
    "400_thinking_echo",
    "reject_inline_tool_definition",
    "thinking_only_small",
    "400_invalid_request",
)


def main(argv: list[str] | None = None) -> int:
    import uvicorn

    ap = argparse.ArgumentParser(prog="mock_upstream")
    ap.add_argument("--port", type=int, default=9101)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--name", default="mock")
    ap.add_argument("--exhaust-after", type=int, default=None,
                    help="Return429 quota exhaustion after request N")
    ap.add_argument("--fail-mode", default="none", choices=FAIL_MODES)
    ap.add_argument("--delay", type=float, default=0.0)
    ap.add_argument("--token-limit", type=int, default=1_000_000)
    args = ap.parse_args(argv)

    state = MockState(args.name, args.exhaust_after, args.fail_mode, args.delay,
                      args.token_limit)
    uvicorn.run(build_app(state), host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
