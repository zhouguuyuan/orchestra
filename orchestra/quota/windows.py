"""窗口边界计算。

两种口径必须分清，否则「用了 30%」这句话没有意义：
  rolling —— 窗的起点是 now - seconds，随每次请求滑动；**没有未来的归零点**，
             真正的 reset_at 由账本里最老的那笔决定（见 QuotaManager._snapshot
             的滚动窗分支；窗内一笔都没有时记为 None）
  fixed   —— 窗的起点对齐自然周期（周一 00:00 / 每月 1 号 00:00，本地时区）

⚠️ 滚动窗的 elapsed 恒为 1.0 ⇒ **不参与 quota pacing**（pacing 只对定窗有意义，
否则 debt 恒为正、所有 plan 看起来都「欠用」）。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from ..types import WindowSpec


def window_bounds(spec: WindowSpec, now: float) -> tuple[float, float]:
    """返回 (start, reset_at)。

    滚动窗返回 (now - seconds, now)：end 就是此刻，归零点须由账本推出。
    """
    if spec.mode == "rolling":
        return now - spec.seconds, now
    return _fixed_bounds(spec, now)


def _fixed_bounds(spec: WindowSpec, now: float) -> tuple[float, float]:
    dt = datetime.fromtimestamp(now)
    if spec.seconds <= 86400:
        # 日内定窗：按 seconds 从当日 00:00 起切
        day = dt.replace(hour=0, minute=0, second=0, microsecond=0)
        idx = int((dt - day).total_seconds() // spec.seconds)
        start = day + timedelta(seconds=idx * spec.seconds)
    elif spec.seconds <= 7 * 86400 + 1:
        # 周窗：周一起
        day = dt.replace(hour=0, minute=0, second=0, microsecond=0)
        start = day - timedelta(days=day.weekday())
    else:
        # 月窗：每月 1 号起
        start = dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start.timestamp(), (start + timedelta(seconds=spec.seconds)).timestamp()


def elapsed_fraction(spec: WindowSpec, now: float) -> float:
    """窗口已经流逝的比例。**只有 fixed 窗有定义**，滚动窗恒返回 1.0。"""
    if spec.mode == "rolling":
        return 1.0
    start, reset = _fixed_bounds(spec, now)
    span = reset - start
    if span <= 0:
        return 1.0
    return max(0.0, min(1.0, (now - start) / span))
