"""上游失败 → Rest（到何时、为什么、作用域）。

magpie 的基础里，失败不是一个布尔值，而是一条**带到期时刻的状态**：
同一个账号在下一次可用之前不再被规划进候选。本模块是它的 Python 对应物。

⛔ 单一职责边界：**错误分类**归 `quota.collectors.classify_error`（既有唯一实现），
本模块只负责把「分类 + 响应头 + 正文」折成**冷却时长与作用域**。两处各写一份
分类器 ⇒ 同一个 429 会得到两种解释，而差异只在某个关键词上显形。

作用域（scope）决定谁进冷却：
  provider —— 这条腿/这个 key（鉴权、额度耗尽、限流）
  model    —— 只有这个模型名（模型下架/改名）
  request  —— 请求本身错，换谁都没用（不进冷却）
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Literal, Mapping

from ..quota.collectors import (
    AUTH,
    CAPACITY_SHED,
    INVALID_REQUEST,
    MODEL_UNAVAILABLE,
    QUOTA_EXHAUSTED,
    RATE_LIMIT,
    REGION_BLOCKED,
    SERVER_ERROR,
    TIMEOUT,
    classify_error,
    parse_duration,
    retry_after_from_text,
)

Scope = Literal["provider", "model", "request"]

# 没有上游读数时的兜底冷却。⛔ 宁可短：额度窗的下一段计时往往要「重新发一次」
# 才开始，封得越久恢复得越晚（见 router.QUOTA_BLIND_COOLDOWN_S 同一条理由）。
DEFAULT_COOLDOWN_S: dict[str, float] = {
    RATE_LIMIT: 60.0,
    CAPACITY_SHED: 1.0,
    QUOTA_EXHAUSTED: 600.0,
    SERVER_ERROR: 30.0,
    TIMEOUT: 30.0,
    AUTH: 3600.0,
    REGION_BLOCKED: 3600.0,
    MODEL_UNAVAILABLE: 3600.0,
}

# 这些类根本不该进冷却：请求本身错，换腿可能仍有用（见 collectors.FATAL_CLIENT
# 的注释），但惩罚这条腿是错的。
_NO_REST = frozenset({INVALID_REQUEST})


@dataclass(frozen=True)
class Rest:
    kind: str
    until: float
    why: str
    scope: Scope = "provider"
    # 上游自己说出的重置时刻（epoch 秒）；None = 时长是本地兜底
    reset_at: float | None = None

    def expired(self, now: float | None = None) -> bool:
        return (time.time() if now is None else now) >= self.until

    def remaining(self, now: float | None = None) -> float:
        return max(0.0, self.until - (time.time() if now is None else now))


def retry_after_seconds(headers: Mapping[str, str] | Any, now: float | None = None) -> float | None:
    """从响应头取「多久后可重试」，依次看通用与两家厂商的头。"""
    now = time.time() if now is None else now
    for name in (
        "retry-after",
        "x-ratelimit-reset-requests",
        "x-ratelimit-reset-tokens",
        "anthropic-ratelimit-requests-reset",
        "anthropic-ratelimit-tokens-reset",
    ):
        try:
            raw = headers.get(name)
        except AttributeError:
            return None
        if not raw:
            continue
        secs = parse_duration(str(raw))
        if secs is None:
            # HTTP-date 形式的 Retry-After（RFC 7231）parse_duration 不认
            try:
                from email.utils import parsedate_to_datetime

                dt = parsedate_to_datetime(str(raw))
                secs = max(0.0, dt.timestamp() - now)
            except (TypeError, ValueError):
                secs = None
        if secs is not None and math.isfinite(secs):
            return max(0.0, secs)
    return None


def rest_for(
    status: int,
    *,
    headers: Mapping[str, str] | Any = (),
    body: Any = None,
    text: str = "",
    now: float | None = None,
    scope: Scope = "provider",
) -> Rest | None:
    """把一次失败折成 `Rest`；不该进冷却时返回 None。"""
    now = time.time() if now is None else now
    kind = classify_error(status, body, text)
    if kind in _NO_REST:
        return None

    # 正文里的重置倒计时优先于兜底值：上游说了就听上游的。
    secs = retry_after_seconds(headers, now)
    if secs is None:
        secs = retry_after_from_text(text)
    if secs is not None and not math.isfinite(secs):
        secs = None
    reset_at = None if secs is None else now + secs
    if secs is None:
        secs = DEFAULT_COOLDOWN_S.get(kind, 30.0)

    if kind == MODEL_UNAVAILABLE:
        scope = "model"

    return Rest(
        kind=kind,
        until=now + secs,
        why=f"{status} {kind}",
        scope=scope,
        reset_at=reset_at,
    )
