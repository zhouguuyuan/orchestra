"""会话粘滞：一个 agent session 尽量一直落在同一个 cache domain。

为什么不是 request-level 负载均衡：
一个长 session 的 prefix 可能有 100k token 已在缓存里，切一次账号就是一次
cache miss。因此健康的首选绑定保持粘滞；有序池的降级绑定允许在首选恢复后回切。
"""
from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass(slots=True)
class Binding:
    session_id: str
    provider_id: str
    cache_domain: str
    model: str
    bound_at: float
    # 绑定时落在有序池非首位；恢复后可回切。不因重排修改已有绑定的标记。
    degraded: bool = False
    # 降级链的开始时刻（epoch 秒）；恢复成非降级时清空。降级链继续降级时沿用，
    # 留作链审计；本级驻留时钟已改用 bound_at。
    degraded_since: float | None = None
    # 上次执行 recovery 检查的时刻（epoch 秒）。首次满 dwell 立即允许检查（None）；
    # 检查失败后按 recovery_check_interval_s 节流。
    last_recovery_check_at: float | None = None
    # 真实调用失败后不再享有粘滞/驻留；保留原绑定以追踪换腿，而非删除审计链。
    failed: bool = False

    @property
    def routing_state(self) -> str:
        if self.failed:
            return "reselect"
        return "degraded" if self.degraded else "preferred"


_SEP = "\x00"


def scope_key(session_id: str, alias: str | None = None) -> str:
    """按会话 × 入口别名隔离绑定，防止相同 session 的不同池互相覆盖。

    不假定 Super/Sub 必然共用 session；不传 alias 时保留旧的裸键调用。
    """
    if not alias:
        return session_id
    return f"{alias}{_SEP}{session_id}"


def _display(key: str) -> str:
    return key.rsplit(_SEP, 1)[-1] if _SEP in key else key


class AffinityStore:
    def __init__(self, ttl_s: float = 6 * 3600.0) -> None:
        self.ttl_s = ttl_s
        self._binds: dict[str, Binding] = {}
        self._next_sweep: float | None = None

    def get(self, session_id: str, now: float | None = None) -> Binding | None:
        now = time.time() if now is None else now
        b = self._binds.get(session_id)
        if b is None:
            return None
        if now - b.bound_at > self.ttl_s:
            self._binds.pop(session_id, None)
            return None
        return b

    def bind(self, session_id: str, provider_id: str, cache_domain: str,
             model: str, now: float | None = None,
             *, degraded: bool = False,
             degraded_since: float | None = None,
             last_recovery_check_at: float | None = None) -> Binding:
        """落绑。`degraded_since` 由路由按降级链计算；非降级绑定应传 None。"""
        now = time.time() if now is None else now
        # 只产生新会话且无人查看仪表盘时，也要回收过期键。不延长绑定或重置驻留时钟。
        if self._next_sweep is None or now >= self._next_sweep:
            self._purge_expired(now)
            self._next_sweep = now + min(self.ttl_s, 300.0)
        b = Binding(
            session_id=session_id,
            provider_id=provider_id,
            cache_domain=cache_domain,
            model=model,
            bound_at=now,
            degraded=degraded,
            degraded_since=degraded_since if degraded else None,
            last_recovery_check_at=last_recovery_check_at,
        )
        self._binds[session_id] = b
        return b

    def rebind(self, session_id: str, provider_id: str, cache_domain: str,
               model: str, now: float | None = None) -> Binding:
        """切换 provider —— 这是一次「付 cache miss 的代价」，要点名记录下来。"""
        return self.bind(session_id, provider_id, cache_domain, model, now)

    def invalidate_provider(self, provider_id: str) -> None:
        """与 provider 级故障作用域一致：所有相关绑定转入重新择路状态。"""
        for binding in self._binds.values():
            if binding.provider_id == provider_id:
                binding.failed = True

    def _purge_expired(self, now: float) -> None:
        # 复用择路查询的 TTL 判定；观测不续期，也不丢弃尚未过期的失败链。
        for key in list(self._binds):
            self.get(key, now)

    def active_domains(self, now: float | None = None) -> dict[str, int]:
        now = time.time() if now is None else now
        self._purge_expired(now)
        out: dict[str, int] = {}
        for b in self._binds.values():
            out[b.cache_domain] = out.get(b.cache_domain, 0) + 1
        return out

    def snapshot(self, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        self._purge_expired(now)
        return [
            {
                # 键里带着入口别名（`<alias>\x00<session>`）；对外的 session_id
                # 仍只报会话本身，别名单独一列，⛔ 不把内部键当成会话 id 暴露。
                "session_id": _display(b.session_id),
                "alias": (
                    b.session_id.rsplit(_SEP, 1)[0]
                    if _SEP in b.session_id else None
                ),
                "provider": b.provider_id,
                "cache_domain": b.cache_domain,
                "model": b.model,
                "age_s": round(now - b.bound_at, 1),
                "dwell_age_s": round(now - b.bound_at, 1),
                "degraded": b.degraded,
                "routing_state": b.routing_state,
                "last_recovery_check_at": b.last_recovery_check_at,
                "last_recovery_check_age_s": (
                    round(now - b.last_recovery_check_at, 1)
                    if b.last_recovery_check_at is not None
                    else None
                ),
            }
            for b in self._binds.values()
        ]
