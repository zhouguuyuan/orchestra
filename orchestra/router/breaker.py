"""按 provider 的熔断器。

只有**该切的错**才算失败：
  400 请求本身错   → 不计数（切了也一样错）
  PLAN 额度耗尽    → 不计数（由 QuotaManager 管，这里再算会双重惩罚）
  401/403 凭据坏   → 计数且冷却更长
  429 限流 / 5xx / 超时 → 计数

⭐ **半开探针号是一张一次性的票，只有「确定要用这条腿」的人才能取**：

  `allow()` 会**取号**（半开只放一个探针）；`can_probe()` **只看不取**。

  两者必须分开用。考察一个候选（"它现在能不能用？"）要用 `can_probe()`；
  把候选**真的选给这次请求**时才用 `allow()` 取号。混用会永久冻死这条腿：

  实测（2026-10-15）—— `_admissible` 曾在考察路径上调 `allow()`，而路由一轮会把
  **每个**候选都考察一遍、最终只用其中一个。于是一轮 select 就给三条 go 腿各取了号，
  只有一条被选中；另外两条的号**没有任何人归还**，此后 `allow()` 恒返回 False
  ⇒ 它们被永远判成「熔断 half_open」，不随时间恢复、看板上的 `state` 也读不出异常
  （那是 `half_open` 而不是 `open`）。代价是每次请求都掉进 PAYG 兜底烧现金 +
  偶发 503 `no_provider_available`。

  票的归还：`record_success` / `record_failure`（**任何**错误类别，包括不计数的）
  / `probe_ttl_s` 超时。三道都留着 —— 漏一道就是一条腿的永久停摆。
"""
from __future__ import annotations

import time
from collections import deque

from ..quota.collectors import (
    AUTH,
    NO_COUNT,
    REGION_BLOCKED,
    RETRYABLE,
)

CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"
# 熔断只对「换一个 provider 可能就好了」的错计数
RETRY_CLASSES = RETRYABLE


class Breaker:
    def __init__(
        self,
        failure_threshold: int = 3,
        cooldown_s: float = 30.0,
        window_s: float = 120.0,
        max_cooldown_s: float = 900.0,
        probe_ttl_s: float = 300.0,
    ) -> None:
        self.failure_threshold = failure_threshold
        self.cooldown_s = cooldown_s
        self.window_s = window_s
        self.max_cooldown_s = max_cooldown_s
        # 半开探针号的**兜底**存活期：正常路径由 record_success/record_failure 归还，
        # 这里只接住"取了号、但那笔调用既没成功也没失败"的漏网路径（例如上游超时后
        # 走了不计数的错误类别）。⛔ 不能省：没有它，漏一次号就是永久停摆。
        # 取值 ≥ 上游 timeout 的量级，避免把还在飞的探针误判成死在半路。
        self.probe_ttl_s = probe_ttl_s
        self._st: dict[str, dict] = {}

    def _state(self, pid: str) -> dict:
        return self._st.setdefault(
            pid,
            {
                "state": CLOSED,
                "consecutive": 0,
                "opened_until": 0.0,
                "cooldown": self.cooldown_s,
                "transient_until": 0.0,
                "half_open_inflight": False,
                "probe_taken_at": 0.0,   # 号是什么时候取的（见 probe_ttl_s）
                "events": deque(),   # (ts, ok, latency)
            },
        )

    # ------------------------------------------------------------------ 查询

    def allow(self, pid: str, now: float | None = None, *, owner: object | None = None) -> bool:
        """**取号**：这条腿现在放不放这次尝试（半开时只放一个）。有副作用。"""
        now = time.time() if now is None else now
        s = self._state(pid)
        if s["state"] == OPEN:
            if now >= s["opened_until"]:
                s["state"] = HALF_OPEN
                self._release_probe(s)
            else:
                return False
        if s["state"] == HALF_OPEN:
            if self._probe_held(s, now):
                return False          # 半开只放一个探针（号过期除外）
            s["half_open_inflight"] = True
            s["probe_taken_at"] = now
            s["probe_owner"] = owner
        return True

    def release_owned_probe(self, pid: str, owner: object) -> None:
        """取消不代表渠道失败；过期请求也不能释放后来的探针。"""
        s = self._state(pid)
        if owner is not None and s.get("probe_owner") is owner:
            self._release_probe(s)

    def can_probe(self, pid: str, now: float | None = None) -> bool:
        """**只看不取**：这条腿现在值不值得选它。

        ⛔ 考察候选一律用这个，不要用 `allow()` —— 取号是有代价的（半开只放一个），
        考察时取走又不归还 = 把这条腿冻死在 half_open（见模块 docstring 的实测）。
        """
        now = time.time() if now is None else now
        s = self._state(pid)
        if s["state"] == OPEN:
            return now >= s["opened_until"]
        if s["state"] == HALF_OPEN:
            return not self._probe_held(s, now)
        return True

    def _probe_held(self, s: dict, now: float) -> bool:
        """号被占着且还没过期 ⇒ 别人正在探这条腿。"""
        if not s["half_open_inflight"]:
            return False
        if now - s["probe_taken_at"] >= self.probe_ttl_s:
            self._release_probe(s)     # 兜底：号过期即作废，别让漏网路径永久占着
            return False
        return True

    @staticmethod
    def _release_probe(s: dict) -> None:
        s["half_open_inflight"] = False
        s["probe_taken_at"] = 0.0
        s.pop("probe_owner", None)

    def probe_held(self, pid: str, now: float | None = None) -> bool:
        """诊断用：这条腿的半开号是不是正被占着。

        专门给"这条腿为什么一直被判熔断"这类排障留的读数 —— 号被占着时
        `state()` 读出来是 `half_open`，只看状态词会把"正有一个探针在飞"和
        "号被漏网路径永久占住"看成同一个东西。
        """
        now = time.time() if now is None else now
        return self._probe_held(self._state(pid), now)

    def error_rate(self, pid: str, now: float | None = None) -> float:
        now = time.time() if now is None else now
        s = self._state(pid)
        self._trim(s, now)
        if not s["events"]:
            return 0.0
        bad = sum(1 for ts, ok, _ in s["events"] if not ok)
        return bad / len(s["events"])

    def latency_penalty(self, pid: str, now: float | None = None) -> float:
        """归一化到 [0,1]：>5s p50 视为满罚。"""
        now = time.time() if now is None else now
        s = self._state(pid)
        self._trim(s, now)
        lat = sorted(l for _, ok, l in s["events"] if ok)
        if not lat:
            return 0.0
        p50 = lat[len(lat) // 2]
        return max(0.0, min(1.0, p50 / 5.0))

    def state(self, pid: str, now: float | None = None) -> str:
        now = time.time() if now is None else now
        s = self._state(pid)
        if s["state"] == OPEN and now >= s["opened_until"]:
            return HALF_OPEN
        return s["state"]

    def probe_due(self, pid: str, now: float | None = None,
                  *, every_s: float = 60.0) -> bool:
        """半开的腿**是不是该再探一次**了（距冷却到期已过 `every_s`）。

        为什么需要它：路由层现在「优先用健康的腿、半开的腿不接新会话」，而熔断器
        **只在探针成功时才闭合**（见 record_success）⇒ 如果半开的腿再也拿不到请求，
        上游恢复了它也永远回不来，Plus/GPT 那一格就此静默失效。
        所以「不接新会话」必须配一个**有节奏的探针**：到期放它进池一次。

        ⚠️ 读数取 `opened_until`（冷却到期时刻）而不是「上次探针时刻」：半开态下
        它就是「这条腿在多长时间以前就该被探了」，而这正是要限速的那个量。
        """
        now = time.time() if now is None else now
        s = self._state(pid)
        if s["state"] == CLOSED:
            return False
        if s["state"] == OPEN and now < s["opened_until"]:
            return False          # 冷却还没过：连探针号都发不出去（见 allow）
        # ⚠️ 这里必须与 `state()` 逐字同义：内部状态只有 `allow()` 被调到才会从
        # OPEN 翻成 HALF_OPEN，而 `state()` 是**只读**视图，冷却一过就报 half_open。
        # 拿内部状态当判据 ⇒ 没人探过的那条腿被判成「不是半开」⇒ 永远等不到探针。
        return (now - s["opened_until"]) >= every_s

    # ------------------------------------------------------------------ 记录

    def _trim(self, s: dict, now: float) -> None:
        while s["events"] and now - s["events"][0][0] > self.window_s:
            s["events"].popleft()

    def record_success(self, pid: str, latency_s: float, now: float | None = None) -> None:
        now = time.time() if now is None else now
        s = self._state(pid)
        s["events"].append((now, True, latency_s))
        s["consecutive"] = 0
        s["state"] = CLOSED
        s["cooldown"] = self.cooldown_s
        s["transient_until"] = 0.0
        self._release_probe(s)
        self._trim(s, now)

    # 上游给的 Retry-After 是「什么时候恢复」的直接读数，可信；只挡病态值。
    # 8 天覆盖 Codex 实测的 5h 与 7d 两个窗，并留一天余量。
    MAX_RETRY_AFTER_S = 8 * 24 * 3600.0

    def open_for_transient(
        self, pid: str, seconds: float, now: float | None = None
    ) -> None:
        """短暂让路但不记失败（如有余量的实时渠道遇到容量削峰）。

        `transient_until` 与普通 breaker open 明确区分：Engine 在全候选都短暂让路时
        可等待后救援重试，而不是把「一秒冷却」误报成终态 503。成功/真正失败/普通
        `open_for` 都会清除此标记。
        """
        now = time.time() if now is None else now
        secs = max(0.05, float(seconds))
        s = self._state(pid)
        s["state"] = OPEN
        s["opened_until"] = now + secs
        s["transient_until"] = s["opened_until"]
        self._release_probe(s)

    def transiently_open(self, pid: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        s = self._state(pid)
        return s.get("transient_until", 0.0) > now

    def open_for(self, pid: str, seconds: float, now: float | None = None) -> None:
        """按权威恢复时刻（Retry-After 或官方 reset-at）**精确**开闸，⛔ 不参与指数退避。

        ⛔ 它不是 `record_failure` 的替代品，两者语义不同：`record_failure` 是
        「出错了，我猜要等多久」（猜错就靠退避补救），`open_for` 是「上游明确说了
        什么时候恢复」。拿后者的读数去喂前者，等于把一个已知时刻降级成一个待猜值。

        实例（2026-10-15，codex）：额度是 **5h 滚动窗**，窗口耗尽时 429 自带
        `Retry-After: 3189`（= 距窗口重置的秒数）。这条腿没有窗口，没有额度封禁点，
        只能封在熔断器上 ⇒ 按 Retry-After 封到点，到点那一次探针正好落在重置之后，
        **首次调用随即启动新的 5h 计时**。用退避去猜（最长 900s）则会在窗口还开着的
        时候反复白撞 429，把上游的读数浪费掉。
        """
        now = time.time() if now is None else now
        secs = max(1.0, min(float(seconds), self.MAX_RETRY_AFTER_S))
        s = self._state(pid)
        s["state"] = OPEN
        s["opened_until"] = now + secs
        s["transient_until"] = 0.0
        # ⛔ 不动 `s["cooldown"]`：那是**故障退避**的基数，别把上游给的恢复时刻
        # 混进去（混了之后半开失败会以它为基数翻倍，得到没有意义的时长）。
        self._release_probe(s)

    def record_failure(self, pid: str, error_class: str,
                       now: float | None = None, cap_s: float | None = None) -> None:
        """记一次失败。

        `cap_s`：本次封禁的**上限**（秒）。只有「有实时额度读数」的渠道才该传它 ——
        那种渠道的真闸门是下一轮读数，熔断器只负责别贴脸重试（2026-10-28：Google
        的 5 分钟窗口让熔断器爬到 900s，把一条余量 100% 的腿停了 15 分钟）。
        ⛔ 凭据坏 / 地区封锁不受 `cap_s` 约束：那两种错不会自己好，长冷却是对的。
        """
        now = time.time() if now is None else now
        s = self._state(pid)
        # ⭐ 归还探针号**必须在计数判定的前面**：一次真实调用已经回来了，无论它算不算
        # 熔断失败（400 / 额度耗尽都走 NO_COUNT 的早退），那个半开号都已经用掉了。
        # 放在后面 ⇒ 这几类错误会把号永久留在手上，这条腿从此只报 "熔断 half_open"。
        self._release_probe(s)
        s["transient_until"] = 0.0
        if error_class in NO_COUNT:
            return          # 请求本身错 / 额度耗尽 —— 不归熔断器管
        if error_class not in RETRY_CLASSES:
            return
        state_before = s["state"]
        s["events"].append((now, False, 0.0))
        s["consecutive"] += 1
        self._trim(s, now)

        if state_before == HALF_OPEN:
            # 探针又失败 ⇒ 退避翻倍，而不是回到基准
            s["cooldown"] = min(s["cooldown"] * 2, self.max_cooldown_s)
            cooldown = s["cooldown"]
        elif s["consecutive"] >= self.failure_threshold:
            s["cooldown"] = self.cooldown_s
            cooldown = self.cooldown_s
        else:
            return

        if error_class == REGION_BLOCKED:
            # 地区封锁**不会自己好**，只有换出口节点才会变；冷却上限优先。
            cooldown = self.max_cooldown_s
            s["cooldown"] = cooldown
        elif error_class == AUTH:
            # 普通渠道的坏凭据用长冷却，避免重复白撞；实时读数渠道有独立凭据刷新/推理
            # 验证路径，单次 token 401 不能把整条腿扣死 15 分钟。
            cooldown = min(self.max_cooldown_s, cap_s) if cap_s is not None else self.max_cooldown_s
            s["cooldown"] = cooldown
        elif cap_s is not None:
            cooldown = min(cooldown, cap_s)
            # 累计的退避也一起压回去：否则下一次翻倍会从 900 起步，cap 形同虚设
            s["cooldown"] = min(s["cooldown"], cap_s)

        s["state"] = OPEN
        s["opened_until"] = now + cooldown

    def health(self, now: float | None = None) -> dict[str, dict]:
        now = time.time() if now is None else now
        out = {}
        for pid in self._st:
            out[pid] = {
                "state": self.state(pid, now),
                "error_rate": round(self.error_rate(pid, now), 4),
                "latency_penalty": round(self.latency_penalty(pid, now), 4),
                "reopen_in_s": round(
                    max(0.0, self._st[pid]["opened_until"] - now), 1
                ),
            }
        return out
