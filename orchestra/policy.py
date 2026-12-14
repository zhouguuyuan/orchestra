"""Quantized Sticky Failover: decide whether a switch is worth its cache cost.

Remaining quota and worthwhile activation differ. A Go account with 30% weekly but 8% five-hour
headroom can serve only 8% before another switch, so one cache cold start
buys only that short span, making`C_switch / H` unreasonably large.

View quota as blocks:

    H = min_w(share_w × headroom_w)     Continuous capacity available now
    Q = activation_quantum             Size of one block
    full_blocks = floor(H / Q)          Complete blocks remaining

Activation requires more headroom than continuation: never reevaluate a still-usable sticky channel (router.py).
Only when it becomes unusable choose another with at least one full block. Keep fragments,
using an emergency tier when no full block remains; fragments must reach `fragment_floor` blocks to justify
another cold cache start, otherwise use PAYG.

Normalize every unit to largest-window full capacity = 1.0.`share_w = w.limit / max_limit`,
Then `share_w × headroom_w = window remaining / largest-window full capacity`and H is min(five-hour remaining,
weekly remaining, monthly remaining) divided by monthly capacity. A 0.20 quantum is one fifth
regardless of dollar or token meters.

Separate time scales: short windows determine worthwhile activation now; long windows determine
how long a chosen candidate lasts. Eight-percent short-window headroom still limits H despite abundant longer windows.
Among activatable candidates, compare long-window block counts (`future_blocks`), not raw remaining quota.

No provider-specific constants such as 20/50/100 belong here.
Router asks only which upstream is worth activating; rules are provider configuration
`activation_quantum` so adding GPT/Claude Plans requires no Router change.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .types import ProviderSpec, QuotaSnapshot

# Long/short boundary: weeks=604800s, months=2592000s; one day is the smallest next-day horizon.
# Shorter windows, including Claude/Go five-hour windows, constrain current activation only.
LONG_WINDOW_S = 86400.0

# Float tolerance: IEEE754 0.6/0.2 is 2.9999999999999996; floor would report two instead of three.
# Apply relative tolerance to the quotient, not quota, accepting differences of 1e-9 block
# as physically equivalent complete blocks.
EPS = 1e-9


def blocks_in(capacity: float, quantum: float) -> int:
    """Count complete blocks in capacity. Quantum <= 0 yields 0, opting the channel out of quantization."""
    if quantum <= 0:
        return 0
    return max(0, int(math.floor(capacity / quantum + EPS)))


@dataclass(frozen=True)
class Allocation:
    """A Plan channel’s current block account; recompute readings without caching."""

    provider: str
    quantum: float
    # H: continuous capacity now, normalized so largest-window full quota is 1.0.
    capacity: float
    full_blocks: int
    # Fragment capacity must use `H - blocks*Q`, not `H % Q`:
    # They differ under EPS: H=0.6000000001/Q=0.2 gives three blocks and 1e-10 fragment;
    # the other expression can report a false near-negative-zero fragment.
    fragment: float
    # Long-window blocks determine how long activation can last.
    future_blocks: int
    # Emergency threshold is a block fraction (9594 §11: normal 1.0 / emergency 0.5).
    floor_fraction: float

    @property
    def activatable(self) -> bool:
        return self.full_blocks >= 1

    @property
    def min_fragment(self) -> float:
        """Minimum absolute fragment worth an emergency cache cold start."""
        return self.floor_fraction * self.quantum

    @property
    def emergency_ok(self) -> bool:
        return self.capacity >= self.min_fragment

    @property
    def key(self) -> tuple[bool, int, float]:
        """Lexicographic sort key, never weighted floating scores.

        (full block available, future blocks, absolute remaining)

        Lead with bool/int instead of weighted sums so quota jitter cannot reorder priorities
        and failure diagnosis can explain the selected candidate directly.
        """
        return (self.activatable, self.future_blocks, self.capacity)


class ActivationPolicy:
    """Convert per-channel readings to block accounts.

    Global defaults come from `control:` ; same-name provider fields may override them
    (Go uses 0.20; other subscriptions may differ). Quantum <= 0 opts out of quantization
    and retains the prior pure-score selection behavior.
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
        """Compute one channel’s blocks; None opts out and retains score selection."""
        quantum = self.quantum_of(spec)
        if quantum <= 0 or not spec.windows:
            return None
        # Match window names, never list positions:`snapshots()` ordering happens to equal `spec.windows`
        # ordering today, but that is an implementation detail; mismatch silently assigns readings
        # to the wrong windows and selects the wrong candidate.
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
            # Without long windows, use current capacity rather than inventing a future-zero penalty
            # that pushes short-window-only channels to the end.
            future_blocks=min(
                (blocks_in(c, quantum) for c in long_caps), default=full
            ),
            floor_fraction=self.floor_of(spec),
        )
