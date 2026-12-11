"""额度读数采集与错误分类。

优先级（高 → 低）：
    官方 quota API  >  响应头  >  本地账本  >  429/错误反推
置信度依次下降，**任何读数都必须带 source 与 confidence**，否则下游会把
「本地估计」当成「官方精值」用。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from math import isfinite
from typing import Any, Mapping

# --------------------------------------------------------------------------- 错误分类

OK = "ok"
INVALID_REQUEST = "invalid_request"      # 400 请求本身错 → 不切
AUTH = "auth"                            # 401/403 → 凭据坏了 → 禁用+告警
REGION_BLOCKED = "region_blocked"        # 403 出口地区不受支持 → 换 key 没用，得换出口
RATE_LIMIT = "rate_limit"                # 429 RPM/TPM → cooldown → 可切
CAPACITY_SHED = "capacity_shed"          # 实时额度有余量但上游削峰 → 短暂让路，不在本请求内重撞
QUOTA_EXHAUSTED = "quota_exhausted"      # 429/402 plan 额度耗尽 → 等 reset
SERVER_ERROR = "server_error"            # 5xx → 重试/切换
MODEL_UNAVAILABLE = "model_unavailable"  # 400「模型不存在/不可用」→ 该渠道配错了，切下一个
# 200 但 max_tokens 全被 thinking 吃掉、没有可见 text。**不是渠道故障**：
# 换个 max_tokens 就能出话，记进熔断会让一条健康的腿被小 token 请求打成 cooldown。
EMPTY_TEXT = "empty_text"
TIMEOUT = "timeout"
UNKNOWN = "unknown"

# 默认**没有**致命类：上游模型/协议是**网关自己**选的，同一条请求在一家被拒、
# 在另一家能过是常态（实测 2026-10-24：DeepSeek 官方对 Claude Code 的某条请求回
# 400，而同一请求走 Google 200）。被判成致命时，客户端直接拿到 400，后面的候选
# 一次都没被调用 —— 对一个**依赖本网关**的客户端等于当场断。
# ⇒ 400 也先换腿；所有腿都 400 时，客户端拿到的仍是那一条上游原话，只是多几次往返。
# 协议不匹配（`_Fatal` 直接抛，不经分类）仍然是致命的：换谁都一样。
FATAL_CLIENT: frozenset[str] = frozenset()
# 换一个 provider 可能就好了 ⇒ 本次请求内排除它、继续试下一个
RETRYABLE = frozenset({
    SERVER_ERROR, TIMEOUT, RATE_LIMIT, CAPACITY_SHED, QUOTA_EXHAUSTED, AUTH, REGION_BLOCKED,
    MODEL_UNAVAILABLE, UNKNOWN,
})
# 熔断器不该计数的：请求本身错、额度耗尽（后者由 QuotaManager 管，重复计会双重惩罚）
NO_COUNT = frozenset({INVALID_REQUEST, QUOTA_EXHAUSTED, EMPTY_TEXT})

_QUOTA_HINTS = (
    "insufficient_quota",
    "quota exceeded",
    "quota_exceeded",
    "credit balance is too low",
    "exceeded your current quota",
    "billing",
    "spend limit",
    "usage limit",
    "plan limit",
    # Google 的额度耗尽用的是**另一个词**，且常常包在 400 里：
    #   实测（2026-10-24，本机 Antigravity 代理）：
    #   {"error":{"type":"invalid_request_error","message":
    #     "400 RESOURCE_EXHAUSTED: You have exhausted your capacity on gemini-3.
    #      Quota will reset after 1h59m59s."}}
    # ⛔ 不认它 ⇒ 被归成 INVALID_REQUEST（不可重试）⇒ **整条兜底链当场中断**，
    # 请求带着上游的 400 直接回给客户端，而不是下沉到下一级。
    "resource_exhausted",
    "exhausted your capacity",
    "quota will reset",
    # Google 在 429 里的**显式配额耗尽陈述**（不是 RPM 抖动）：
    #   实测（2026-11-08 21:04，生产 antigravity_opus）：
    #   429 {"error":{"message":"Resource has been exhausted (e.g. check quota)."}}
    # ⛔ 不认它就会被归成 RATE_LIMIT ⇒ 只当瞬时削峰让路，永远不封这条已耗尽的腿。
    # 对 `live_readout` 渠道 on_error 已把封禁封顶到 600s，不会长期误封。
    "resource has been exhausted",
    "check quota",
    # Antigravity 的**个人配额**耗尽措辞（带明确重置倒计时）：
    #   实测（2026-11-08 21:21，生产 antigravity_opus）：
    #   429 "Individual quota reached. Please upgrade your subscription to increase
    #        your limits. Resets in 2h29m36s."
    # ⛔ 不认它 ⇒ 归成 RATE_LIMIT ⇒ 只当瞬时抖动，这条已耗尽的腿每分钟被重复撞。
    "individual quota",
    "quota reached",
)

# 「这个渠道上没有这个模型」的特征串。判据：模型名是**网关配置**从候选集里选的，
# 客户端从没写过它 ⇒ 这类 400 不是客户端请求错，而是渠道配置/上游下架。
_MODEL_HINTS = (
    "model is unavailable",
    "requested model is unavailable",
    "model is not available",
    "model not found",
    "model_not_found",
    "does not support this protocol",
    # 上游把模型**下线/改名**时用的措辞（不是「这个渠道没有这个模型」，而是
    # 「这个名字已经不叫这个了」）。实测 2026-10-28，本机 OpenCode Go：
    #   410 {"error":{"type":"api_error","message":"Model deepseek-flash has been
    #        deprecated. Use deepseek-v4.1-flash instead."}}
    # 判成 UNKNOWN 的代价是实测过的：UNKNOWN ∈ RETRYABLE 但不 ∈ NO_COUNT ⇒
    # **每撞一次就记一次熔断失败**，三次之后整条 Go 腿进 cooldown 30s→翻倍，
    # 于是「tier 3 还有额度却一次都没被真正用上」，流量直接掉到 tier 4 的 PAYG。
    # 而它的处置与「模型下架」完全一样：换下一个渠道，⛔ 不是冷却。
    # ⛔ 只认「模型」这个词的主语：裸 `deprecated` 会把「某参数已废弃」这类
    #    **请求侧** 400 也吞进来，那会让一条健康腿被计成「模型下架」并逐条连坐。
    "has been deprecated",
    "has been retired",
    "model has been decommissioned",
)

# 地区封锁的**特征串**。必须单独认它：它和「凭据坏了」同为 403，处置却完全相反 ——
# 换 key、查余额、重试**全都无效**，唯一的开关是**出口地区**。
# 实测（2026-10-06，本机）openai_official 经代理返：
#   {"error":{"code":"unsupported_country_region_territory",
#             "message":"Country, region, or territory not supported",
#             "type":"request_forbidden"}}
# 判成 AUTH 的代价是实测过的：运维读到的信号会变成「去查 key / 查余额」，
# 排查方向整个反过来 —— 而且这两者的读数会**互相冒充**（同一个 403）。
_REGION_HINTS = (
    "unsupported_country_region_territory",
    "country, region, or territory not supported",
    "unsupported_country",
    # Google 同样把「地区不受支持」包在 **400** 里（不是 403）：
    #   实测（2026-10-24，本机 Antigravity 代理 gemini-* 模型）：
    #   {"code":400,"message":"User location is not supported for the API use.",
    #    "status":"FAILED_PRECONDITION"}
    # ⛔ 不认它 ⇒ 归成 INVALID_REQUEST ⇒ 直接回给客户端，且排查方向会变成「去查请求体」。
    "user location is not supported",
    "location is not supported for the api use",
)


def classify_error(status: int, body: Any = None, message: str = "") -> str:
    """把上游错误归成一类。

    ⚠️ 429 必须分两类：RPM/TPM 限流是**暂时**的，plan 额度耗尽是**要等 reset** 的。
    混为一谈会让网关在额度耗尽时疯狂重试。
    """
    text = (message or "").lower()
    if isinstance(body, Mapping):
        err = body.get("error")
        if isinstance(err, Mapping):
            text += " " + str(err.get("type", "")).lower()
            text += " " + str(err.get("code", "")).lower()
            text += " " + str(err.get("message", "")).lower()
        text += " " + str(body.get("status", "")).lower()

    if status == 200:
        return OK
    if status == 403 and any(h in text for h in _REGION_HINTS):
        # 排在 AUTH 前面：同为 403，但「换 key」救不了地区封锁
        return REGION_BLOCKED
    if status in (401, 403):
        return AUTH
    # 410 Gone = 上游把这条资源**永久移除**了。本仓只在这个位置见到它（模型下架），
    # 所以与 400/404/422 同一支：靠关键词分流，⛔ 不能落到最后的 UNKNOWN ——
    # UNKNOWN 会记进熔断，把「配置写错了模型名」变成「这条腿坏了」。
    if status in (400, 404, 410, 422):
        # 400 也可能是「余额不足」「地区封锁」「渠道模型配错了」，靠关键词兜一层。
        # ⛔ 地区必须先判：它的处置是「换渠道」，与 403 那条同一个理由。
        if any(h in text for h in _REGION_HINTS):
            return REGION_BLOCKED
        if any(h in text for h in _QUOTA_HINTS):
            return QUOTA_EXHAUSTED
        if any(h in text for h in _MODEL_HINTS):
            # 上游模型名是**本仓配置选的**，不是客户端选的 ⇒ 「模型不可用」是
            # 渠道侧的配置/下架问题，换下一个渠道可能就好了。
            # ⛔ 判成 INVALID_REQUEST（不可重试）的代价是实测过的（2026-10-24）：
            #    Go 兜底腿的 `deepseekv4.1flashfree` 下线后，整条会话直接收到
            #    400 "Upstream request failed: Model is unavailable."。
            return MODEL_UNAVAILABLE
        return INVALID_REQUEST
    if status == 402:
        return QUOTA_EXHAUSTED
    if status == 429:
        if any(h in text for h in _QUOTA_HINTS):
            return QUOTA_EXHAUSTED
        return RATE_LIMIT
    if 500 <= status < 600:
        return SERVER_ERROR
    return UNKNOWN


# --------------------------------------------------------------------------- 头解析

_DUR_RE = re.compile(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?$")


def parse_duration(value: str | None) -> float | None:
    """把 '1s' / '6m0s' / '1h2m3s' / '120' / ISO8601 解析成秒。"""
    if value is None:
        return None
    v = str(value).strip()
    if not v:
        return None
    try:
        seconds = float(v)
    except ValueError:
        pass
    else:
        return seconds if isfinite(seconds) else None
    if v.endswith("Z") or "T" in v:  # ISO8601
        from datetime import datetime

        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
            seconds = dt.timestamp() - __import__("time").time()
            return max(0.0, seconds) if isfinite(seconds) else None
        except (ValueError, OverflowError, OSError):
            return None
    m = _DUR_RE.match(v)
    if m and any(m.groups()):
        h, mi, s = (float(g) if g else 0.0 for g in m.groups())
        seconds = h * 3600 + mi * 60 + s
        return seconds if isfinite(seconds) else None
    return None


_RESET_RE = re.compile(r"reset\s+(?:after|in)\s+((?:\d+(?:\.\d+)?[hms])+)", re.IGNORECASE)


def retry_after_from_text(text: str) -> float | None:
    """从错误正文里取「多久后重置」。

    有些上游把重置时刻只写在 message 里、**不给 Retry-After 头**
    （实测 2026-10-24：'Quota will reset after 1h59m59s.'）。
    不取它 ⇒ 只能按 1 小时的兜底冷却，短于真实窗口 ⇒ 每小时白撞一次同样的 400。
    """
    if not text:
        return None
    m = _RESET_RE.search(text)
    return parse_duration(m.group(1)) if m else None


@dataclass(frozen=True)
class HeaderReading:
    """一次响应里读到的一组限流读数（通用形状，两个厂商都能落进来）。"""

    bucket: str          # requests | tokens | input_tokens | output_tokens
    limit: float
    remaining: float
    reset_after_s: float | None
    source: str = "response_header"
    confidence: float = 1.0


_PREFIXES = ("x-ratelimit", "anthropic-ratelimit")


def parse_rate_limit_headers(headers: Mapping[str, str]) -> list[HeaderReading]:
    """解析两家官方的 rate-limit 响应头。

    形如：
        x-ratelimit-limit-tokens / -remaining-tokens / -reset-tokens
        anthropic-ratelimit-tokens-limit / -remaining / -reset
    ⚠️ 这些是 **rate limit**，不是 plan 的 5h/周/月 quota，两者不可互相冒充。
    """
    low = {k.lower(): v for k, v in headers.items()}
    found: dict[str, dict[str, Any]] = {}

    for key, value in low.items():
        base = None
        for p in _PREFIXES:
            if key.startswith(p + "-"):
                base = key[len(p) + 1:]
                break
        if base is None:
            continue
        # 两种词序： tokens-limit / limit-tokens
        m = re.match(r"^(.*?)-(limit|remaining|reset)$", base)
        if m:
            bucket, field = m.group(1), m.group(2)
        else:
            m = re.match(r"^(limit|remaining|reset)-(.*)$", base)
            if not m:
                continue
            field, bucket = m.group(1), m.group(2)
        found.setdefault(bucket, {})[field] = value

    out: list[HeaderReading] = []
    for bucket, fields in sorted(found.items()):
        if "limit" not in fields or "remaining" not in fields:
            continue
        try:
            limit = float(fields["limit"])
            remaining = float(fields["remaining"])
        except (TypeError, ValueError, OverflowError):
            continue
        if not isfinite(limit) or not isfinite(remaining):
            continue
        out.append(
            HeaderReading(
                bucket=bucket,
                limit=limit,
                remaining=remaining,
                reset_after_s=parse_duration(fields.get("reset")),
            )
        )
    return out


def header_usage(headers: Mapping[str, str]) -> dict[str, int]:
    """从响应里取**本次实际消耗**（用于 settle）。

    两家字段名不同，这里做一次归一。
    """
    low = {k.lower(): v for k, v in headers.items()}
    out: dict[str, int] = {}

    def pick(*names: str) -> int | None:
        for n in names:
            if n in low:
                try:
                    return int(float(low[n]))
                except (TypeError, ValueError, OverflowError):
                    pass
        return None

    for slot, names in (
        ("input_tokens", ("anthropic-input-tokens", "x-input-tokens")),
        ("output_tokens", ("anthropic-output-tokens", "x-output-tokens")),
        ("cache_read_tokens", ("anthropic-cache-read-input-tokens",)),
        ("cache_write_tokens", ("anthropic-cache-creation-input-tokens",)),
    ):
        v = pick(*names)
        if v is not None:
            out[slot] = v
    return out
