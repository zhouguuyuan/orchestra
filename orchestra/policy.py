"""额度块调度（Quantized Sticky Failover）—— 回答「切过去值不值」。

问题的形状：「剩得多」和「值得切过去」不是一回事。周额度还剩 30%、5h 额度
只剩 8% 的 Go，账面上还有 30%，但切过去只能用 8% 就得再切一次 —— 一次缓存
冷启动只换来 8% 的使用区间，`C_switch / H` 大得离谱。

所以把额度**切块**看：

    H = min_w(share_w × headroom_w)     现在能连续跑多少
    Q = 激活量子（activation_quantum）   一管多大
    full_blocks = ⌊H / Q⌋                还剩几管完整块

激活门槛比继续使用的门槛高：当前这条还能用就绝不重算（见 router.py），
只有它真的不能用了才走这里，而这时只挑「至少还有一管」的。碎片不删，
降级到应急档 —— 连一管都凑不齐时，碎片至少要有 `fragment_floor` 管才值得
为它冷启动一次缓存，再往下就直接去 PAYG。

⚠️ 单位：一切**归一化到「最大窗口满额 = 1.0」**。`share_w = w.limit / max_limit`，
于是 `share_w × headroom_w = 该窗还剩多少 / 最大窗满额`，H 就是「min(5h 剩余,
周剩余, 月剩余) ÷ 月满额」。量子写成 0.20 就是「月满额的五分之一」，
与窗口配的是美元还是 token 无关。

⚠️ 时间尺度分两层：**短窗决定「现在值不值得切进去」，长窗决定「切过去能撑
多久」**。5h 只剩 8% 而周/月充足时 H 仍然只有 8% —— 不该切；而两个都能切的
候选之间，比的是长窗上还有几管（`future_blocks`），不是绝对剩余额度。

⛔ 这里**没有**任何 provider 专有规则（20/50/100 这种常数一个都不出现）。
Router 只问「谁值得成为下一个 upstream」，规则以数据形式写在渠道的
`activation_quantum` 上 —— 以后加 GPT/Claude 的 Plan 不需要动 Router。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .types import ProviderSpec, QuotaSnapshot

# 长窗/短窗的分界：一周是 604800、月是 2592000，一天是能判「明天还有没有」
# 的最小粒度。短于一天的窗口（Claude 的 5h、Go 的 5h）只判当下。
LONG_WINDOW_S = 86400.0

# 浮点护栏：0.6 / 0.2 在 IEEE754 下是 2.9999999999999996，直接 floor 会印成
# 「2 管」而真值是 3 —— 差一整管。判据是**相对**容差（加在商上，不是加在额度上），
# 代价是把「离整块只差 1e-9 管」也算成完整块，那在物理上就是同一件事。
EPS = 1e-9


def blocks_in(capacity: float, quantum: float) -> int:
    """capacity 里能装下几个完整块。量子 <= 0 ⇒ 0（该渠道不参与量化）。"""
    if quantum <= 0:
        return 0
    return max(0, int(math.floor(capacity / quantum + EPS)))


@dataclass(frozen=True)
class Allocation:
    """一个 Plan 渠道此刻的**块账**。全是现算的读数，不缓存。"""

    provider: str
    quantum: float
    # H：现在能连续跑多少（归一化单位，1.0 = 最大窗口满额）
    capacity: float
    full_blocks: int
    # 装不下整块的那部分。⛔ 算的是 `H - blocks*Q`，不是 `H % Q`：
    # 两者在 EPS 生效时不同（H=0.6000000001、Q=0.2 ⇒ blocks=3、fragment=1e-10），
    # 取后者会印出一个负零附近的假碎片。
    fragment: float
    # 长窗上还能跑几管 —— 决定「切过去能撑多久」
    future_blocks: int
    # 应急门槛以**块的比例**给出（9594 §11：normal 1.0 / emergency 0.5）
    floor_fraction: float

    @property
    def activatable(self) -> bool:
        return self.full_blocks >= 1

    @property
    def min_fragment(self) -> float:
        """应急档下「值得为它冷启动」的最小碎片量（绝对单位）。"""
        return self.floor_fraction * self.quantum

    @property
    def emergency_ok(self) -> bool:
        return self.capacity >= self.min_fragment

    @property
    def key(self) -> tuple[bool, int, float]:
        """排序键：**字典序，不是浮点权重分**。

        (能不能完整跑一管, 之后还能跑几管, 绝对剩余)

        用 bool/int 打头而不是加权求和：额度抖动不该让整体排序跟着漂，
        而且出故障时要能一眼解释「为什么选了它而不是它」。
        """
        return (self.activatable, self.future_blocks, self.capacity)


class ActivationPolicy:
    """按渠道把读数折成块账。

    全局默认值来自 `control:` 段；单个渠道可以用同名的 provider 级字段覆盖
    （Go 是 0.20、别的订阅可能是别的形状）。**量子 <= 0 ⇒ 该渠道不参与量化**
    ⇒ 退回纯 score 选人，与加这个模块之前逐位相同。
    """

    def __init__(self, default_quantum: float = 0.0, fragment_floor: float = 0.5) -> None:
        self.default_quantum = float(default_quantum)
        self.fragment_floor = float(fragment_floor)

    def quantum_of(self, spec: ProviderSpec) -> float:
        q = spec.activation_quantum
        return self.default_quantum if q is None else float(q)

    def floor_of(self, spec: ProviderSpec) -> float:
        f = spec.fragment_floor
        return self.fragment_floor if f is None else float(f)

    def evaluate(
        self, spec: ProviderSpec, snaps: list[QuotaSnapshot]
    ) -> Allocation | None:
        """算这个渠道的块账。None = **不参与量化**（回去走 score）。"""
        quantum = self.quantum_of(spec)
        if quantum <= 0 or not spec.windows:
            return None
        # 按**窗口名**取，不按下标取：`snapshots()` 的顺序恰好等于 `spec.windows`
        # 的顺序，但那是实现细节，错位会让某个窗口的读数被安到另一个窗口上，
        # 而且不会报错 —— 只会挑错人。
        by_name = {s.window: s for s in snaps}
        max_limit = max(w.limit for w in spec.windows)
        caps: list[float] = []
        long_caps: list[float] = []
        for w in spec.windows:
            snap = by_name.get(w.name)
            if snap is None:
                continue
            c = (w.limit / max_limit) * snap.headroom
            caps.append(c)
            if w.seconds >= LONG_WINDOW_S:
                long_caps.append(c)
        if not caps:
            return None
        capacity = min(caps)
        full = blocks_in(capacity, quantum)
        return Allocation(
            provider=spec.id,
            quantum=quantum,
            capacity=capacity,
            full_blocks=full,
            fragment=max(0.0, capacity - full * quantum),
            # 一个长窗都没配（只有 5h 这种短窗）⇒ 没有长期证据，就用当下这个数，
            # ⛔ 不凭空造一个「未来为 0」的惩罚把人家排到最后。
            future_blocks=min(
                (blocks_in(c, quantum) for c in long_caps), default=full
            ),
            floor_fraction=self.floor_of(spec),
        )
