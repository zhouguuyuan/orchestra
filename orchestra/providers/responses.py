"""Responses 原生直通：不翻译工具/推理块，不消费官方订阅认证。"""
from __future__ import annotations

import json

from ..core.ir import Event
from ..types import Usage
from .base import PROTOCOL_RESPONSES, ProviderAdapter, _merge_max


def response_usage(payload) -> Usage | None:
    if not isinstance(payload, dict) or not isinstance(payload.get("usage"), dict):
        return None
    raw = payload["usage"]
    details = raw.get("input_tokens_details") or {}
    if not isinstance(details, dict):
        raise TypeError("无效 Responses 缓存用量")
    counts = [raw.get("input_tokens"), raw.get("output_tokens"), details.get("cached_tokens", 0)]
    if any(type(value) is not int or value < 0 for value in counts):
        raise ValueError("无效 Responses 用量")
    incoming, outgoing, cached = counts
    if cached > incoming:
        raise ValueError("Responses 缓存用量超过输入")
    return Usage(input_tokens=incoming - cached, output_tokens=outgoing,
                 cache_read_tokens=cached, cache_write_tokens=0)


def validate_request(body: dict) -> None:
    """只接无服务端状态的完整历史请求；不暗改 store 或承诺持久化。"""
    if not isinstance(body.get("model"), str) or not body["model"].strip():
        raise ValueError("Responses model 必须为非空字符串")
    if not isinstance(body.get("input"), (str, list)):
        raise TypeError("Responses input 必须为字符串或数组")
    if body.get("store") is not False:
        raise ValueError("本网关 Responses 要求显式 store=false；不提供响应持久化")
    if body.get("previous_response_id") is not None or body.get("conversation") is not None:
        raise ValueError("请提交完整 input 历史；不支持 previous_response_id/conversation 服务端状态")
    if body.get("background") is not None and body.get("background") is not False:
        raise ValueError("不支持 Responses background；请使用同步或 SSE")
    if "stream" in body and type(body["stream"]) is not bool:
        raise ValueError("Responses stream 必须为布尔值")
    budget = body.get("max_output_tokens")
    if budget is not None and (type(budget) is not int or budget < 1):
        raise ValueError("Responses max_output_tokens 必须为正整数")


class ResponsesAdapter(ProviderAdapter):
    protocol = PROTOCOL_RESPONSES
    path = "/v1/responses"

    def auth_headers(self) -> dict[str, str]:
        if not self.api_key:
            raise RuntimeError(f"{self.spec.id}: 环境变量 {self.spec.api_key_env} 未设置")
        return {"authorization": f"Bearer {self.api_key}"}

    def parse_usage(self, payload) -> Usage | None:
        return response_usage(payload)

    def merge_stream_usage(self, obj, acc: dict[str, int]) -> None:
        if not isinstance(obj, dict) or obj.get("type") not in {
            "response.completed", "response.incomplete", "response.failed",
        }:
            return
        usage = response_usage(obj.get("response"))
        if usage is not None:
            for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
                _merge_max(acc, key, getattr(usage, key))


class ResponsesStreamState:
    """只保留终态布尔值与稳定错误；原始 SSE 字节仍直通。"""
    def __init__(self):
        self.terminal = False

    def observe(self, data: str) -> Event | None:
        try:
            obj = json.loads(data)
        except (ValueError, TypeError):
            return self._error("invalid_responses_event")
        if not isinstance(obj, dict) or not isinstance(obj.get("type"), str):
            return self._error("invalid_responses_event")
        kind = obj["type"]
        if kind in {"response.completed", "response.incomplete", "response.failed"}:
            response = obj.get("response")
            expected = kind.removeprefix("response.")
            if (self.terminal or not isinstance(response, dict)
                    or response.get("status") != expected):
                return self._error("invalid_responses_terminal")
            self.terminal = True
            if kind == "response.failed" or response.get("error") is not None:
                return self._error("upstream_response_failed")
        elif kind == "error":
            return self._error("upstream_response_failed")
        elif self.terminal:
            return self._error("event_after_responses_terminal")
        return None

    @staticmethod
    def _error(code):
        return Event("error", code=code, status=502, text="上游 Responses 流未正常完成；不会重放任务")
