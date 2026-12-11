"""端到端：真起假上游进程，走完整 HTTP 链路。

覆盖的是那些「只有真打网络才会暴露」的地方：
  · 429（两种）的识别与切换
  · 首包之前可切换、之后锁定
  · 流式 usage 的结算
  · 冻结额度有没有全部结清
"""
from __future__ import annotations

import asyncio
import json
import ssl
import time
from pathlib import Path

import httpx
import pytest

from orchestra.app import create_app
from orchestra.config import GatewayConfig
from orchestra.router.affinity import scope_key


# --------------------------------------------------------------------------- 夹具

def write_config(
    tmp_path: Path,
    ports: dict[str, int],
    *,
    plan_limit: float = 1000.0,
    gpt_headers: str = "",
    third_plan_port_key: str | None = None,
    plan_a_expires_at: float | None = None,
    control_block: str = "",
    plan_a_live_readout: bool = False,
    plan_b_live_readout: bool = False,
    plan_a_supports_inline_tool_additions: bool = True,
    paid_backup_thinking_echo: bool = False,
    plan_a_tier: int = 99,
    plan_b_tier: int = 99,
    third_plan_tier: int = 99,
) -> Path:
    """`third_plan_port_key` 给定时多挂一条 plan_c，并把它插进 `smart` 别名。

    默认 None ⇒ 配置与本参数存在之前**逐字节相同**：既有测试的行为不受影响，
    「4 条腿」那一组用例才需要第三条 plan。

    另两个参数同理由：`plan_a_expires_at` / `control_block` 缺省时**一个字都不写**，
    生命周期那一组用例要用它们把「到期」和阈值摆到特定值。
    """
    """协议必须一致：V1 是**同协议直通**，把 anthropic 格式的请求丢给 openai
    渠道会被路由阶段直接挡掉（跨协议转换是 LiteLLM 的活）。"""

    def plan(pid: str, port_key: str, domain: str, *, expires_at: float | None = None,
             tier: int = 99, live_readout: bool = False) -> str:
        expires_line = f"\n    expires_at: {expires_at}" if expires_at is not None else ""
        # 声明了 `usage:` 的腿改成**只由官方读数**决定这一窗的准入（见
        # quota/manager._snapshot）：E2E 用它是为了走通「上游说耗尽、读数说还有」这条
        # 削峰判据，`window_map` 把 quota 读到的 percent 映到 5h 窗上。
        usage_block = ""
        windows_block = (
            "    windows:\n"
            f"      - {{name: 5h, seconds: 18000, limit: {plan_limit}, mode: rolling}}\n"
            f"      - {{name: 7d, seconds: 604800, limit: {plan_limit * 10}, mode: fixed}}\n"
        )
        if live_readout:
            usage_block = (
                "    usage:\n"
                "      path: /account-limits\n"
                "      format: antigravity_limits\n"
                "      auth: webui-password\n"
                "      auth_env: MOCK_WEBUI_PASSWORD\n"
                "      live_readout: true\n"
                "      window_map: {quota: 5h}\n"
            )
        inline_tools_line = (
            "    supports_inline_tool_additions: false\n"
            if pid == "plan_a" and not plan_a_supports_inline_tool_additions else ""
        )
        return f"""
  {pid}:
    adapter: anthropic
    base_url: http://127.0.0.1:{ports[port_key]}
    api_key_env: MOCK_KEY_{pid.upper()}
    cache_domain: {domain}
    billing: plan
    tier: {tier}
    priority: 100{expires_line}
{windows_block}{usage_block}{inline_tools_line}    models:
      claude-opus-4-6:
        capabilities: [tool_calling, vision, reasoning]
        context: 200000
"""

    extra_plan = (
        plan("plan_c", third_plan_port_key, "dom_c", tier=third_plan_tier)
        if third_plan_port_key else ""
    )
    smart_extra = (
        "    - plan_c/claude-opus-4-6\n" if third_plan_port_key else ""
    )
    gemini_alias = (
        "  gemini_test:\n"
        "    - plan_a/claude-opus-4-6\n"
        "    - plan_b/claude-opus-4-6\n"
        "    - plan_c/claude-opus-4-6\n"
        if third_plan_port_key else ""
    )

    paid_backup_echo = (
        "    thinking_echo_required: true\n" if paid_backup_thinking_echo else ""
    )

    cfg = f"""providers:
{plan("plan_a", "plan_a", "dom_a", expires_at=plan_a_expires_at,
      tier=plan_a_tier, live_readout=plan_a_live_readout)}
{plan("plan_b", "plan_b", "dom_b", tier=plan_b_tier,
      live_readout=plan_b_live_readout)}
{extra_plan}
  paid_backup:
    adapter: anthropic
    base_url: http://127.0.0.1:{ports["payg"]}
    api_key_env: MOCK_KEY_PAYG
    cache_domain: dom_payg
    billing: payg
{paid_backup_echo}    priority: -1000
    models:
      claude-opus-4-6:
        capabilities: [tool_calling, vision, reasoning]
        context: 200000
  gpt_plan:
    adapter: openai_compatible
    base_url: http://127.0.0.1:{ports["payg"]}
    api_key_env: MOCK_KEY_PAYG
    cache_domain: dom_gpt
    billing: plan
    priority: 100
{gpt_headers}    models:
      gpt-5-6:
        capabilities: [tool_calling, vision, structured_output]
        context: 400000

model_aliases:
  smart:
    - plan_a/claude-opus-4-6
    - plan_b/claude-opus-4-6
{smart_extra}    - paid_backup/claude-opus-4-6
    - gpt_plan/gpt-5-6
  gpt:
    - gpt_plan/gpt-5-6
  # 显式点名兜底腿的别名（现场对应 `cc` → deepseek_anthropic）：候选里**一条
  # plan 都没有** ⇒ 落到它不算「兜底」。只被否定判据那条用例引用。
  payg_only:
    - paid_backup/claude-opus-4-6
  # Gemini 优先、OpenCode Go Plan 兜底的 alias（只在第三条 plan 夹具启用）。
{gemini_alias}  plan_a_only:
    - plan_a/claude-opus-4-6
{control_block}"""
    p = tmp_path / "providers.yaml"
    p.write_text(cfg, encoding="utf-8")
    return p


def anthropic_body(marker: str, *, stream: bool = False, max_tokens: int = 16) -> dict:
    return {
        "model": "smart",
        "max_tokens": max_tokens,
        "stream": stream,
        "system": f"you are a helpful agent. session-marker={marker}",
        "messages": [{"role": "user", "content": f"hello {marker}"}],
    }


class Harness:
    """每个测试一套全新账本 + 全新 app，避免互相污染。"""

    def __init__(self, tmp_path: Path, ports: dict[str, int], **kw) -> None:
        self.cfg_path = write_config(tmp_path, ports, **kw)
        self.cfg = GatewayConfig.load(self.cfg_path)
        self.app = create_app(self.cfg, tmp_path / "ledger.db")
        self.gw = self.app.state.gateway
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://gateway",
            timeout=30.0,
        )

    async def post(self, body: dict, headers: dict | None = None):
        return await self.client.post("/v1/messages", json=body, headers=headers or {})

    async def aclose(self) -> None:
        await self.client.aclose()
        await self.gw.aclose()


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- 测试

def test_sticky_session_and_headers(tmp_path, farm):
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }
    for m in farm.mocks.values():
        m.reset()

    async def body():
        h = Harness(tmp_path, ports)
        try:
            r1 = await h.post(anthropic_body("S1"))
            r2 = await h.post(anthropic_body("S1"))
            r3 = await h.post(anthropic_body("S2"))
            assert r1.status_code == 200, r1.text
            assert r1.headers["x-gateway-provider"] == "plan_a"
            # 客户端发的是别名 "smart"，头部必须给出**真实模型名** ——
            # 空字符串会让排障时完全看不出打到了哪个模型（曾经就是空的）
            assert r1.headers["x-gateway-model"] == "claude-opus-4-6"
            assert r2.headers["x-gateway-provider"] == "plan_a", "同一 session 不该换人"
            assert "sticky" in r2.headers["x-gateway-reason"]
            # 新 session 走的是 plan-select，**不是** sticky ——
            # 它可能被分到更空的 plan_b，这正是「只分流新会话、不搬老会话」
            assert r3.headers["x-gateway-reason"].startswith("plan-select"), (
                r3.headers["x-gateway-reason"]
            )
            assert r3.headers["x-gateway-provider"] in ("plan_a", "plan_b")
            return r2.headers["x-gateway-provider"], r2.headers["x-gateway-reason"]
        finally:
            await h.aclose()

    providers, reason = run(body())
    assert providers == "plan_a"
    assert reason.startswith("sticky")


def test_plan_exhausted_switches_to_next_plan(tmp_path, farm):
    """plan_a 第 3 个请求开始返 429 额度耗尽 ⇒ 必须切到 plan_b，且不再回头。"""
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", exhaust_after=2).port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            seen = []
            for i in range(4):
                r = await h.post(anthropic_body("S1"))
                assert r.status_code == 200, r.text
                seen.append(r.headers["x-gateway-provider"])
            dash = h.gw.quota.dashboard()
            return seen, dash
        finally:
            await h.aclose()

    seen, dash = run(body())
    assert seen[0] == "plan_a"
    assert seen[1] == "plan_a"
    assert seen[2] == "plan_b", f"额度耗尽后必须切换，实得 {seen}"
    assert seen[3] == "plan_b", "已经确认耗尽的 plan 不该被反复重试"
    assert dash["plan_a"]["windows"][0]["source"] == "error_inference", (
        "429 反推出来的额度状态必须标明来源，不能冒充官方精值"
    )


def test_all_plans_temporarily_down_does_not_fall_back_to_payg(tmp_path, farm):
    """Plan 上游暂时故障不是额度耗尽，不得自动烧 PAYG 现金。"""
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="500").port,
        "plan_b": farm.start("plan_b", fail_mode="401").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            seen = []
            for i in range(3):
                r = await h.post(anthropic_body(f"S{i}"))
                seen.append((r.status_code, r.headers.get("x-gateway-provider")))
            return seen
        finally:
            await h.aclose()

    seen = run(body())
    assert all(prov is None for _, prov in seen), (
        f"Plan 上游故障时不应自动切到 PAYG，实得 {seen}"
    )
    assert farm.mocks["payg"].stats()["count"] == 0, "Plan 故障时不能消耗 PAYG"


def test_upstream_quota_exhaustion_allows_payg_fallback(tmp_path, farm):
    """Plan 上游明确返回额度耗尽，且其余 Plan 也耗尽时才允许 PAYG。"""
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="429_quota").port,
        "plan_b": farm.start("plan_b", fail_mode="429_quota").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            r = await h.post(anthropic_body("quota-exhausted"))
            return r.status_code, r.headers.get("x-gateway-provider"), r.text
        finally:
            await h.aclose()

    status, provider, text = run(body())
    assert (status, provider) == (200, "paid_backup"), (status, provider, text)
    assert farm.mocks["payg"].stats()["count"] == 1


def test_quota_exhausted_wrapped_in_400_still_fails_over(tmp_path, farm):
    """额度耗尽裹在 **400** 里的上游（Google/Antigravity 的实测形状）必须照常下沉。

    实测（2026-10-24）：真实体是
        400 {"error":{"type":"invalid_request_error",
             "message":"400 RESOURCE_EXHAUSTED: You have exhausted your capacity on
                        gemini-3. Quota will reset after 1h59m59s."}}
    被判成 invalid_request 时它是**不可重试**的 ⇒ 客户端拿到 400，后面的候选一次都没被调用。
    这条用例的否定判据就是那个 400：只要分类回退，状态码立刻变红。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="400_resource_exhausted").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            r = await h.post(anthropic_body("wrapped-quota"))
            return r.status_code, r.headers.get("x-gateway-provider"), r.text
        finally:
            await h.aclose()

    status, provider, text = run(body())
    assert status == 200, f"额度耗尽被当成客户端错误直接回给了客户端：{status} {text}"
    assert provider == "plan_b", (provider, text)
    assert farm.mocks["plan_a"].stats()["count"] == 1, "首选渠道必须真的被试过一次"
    assert farm.mocks["payg"].stats()["count"] == 0, "还有可用 Plan 时不该动 PAYG"


@pytest.mark.parametrize("stream", [False, True])
def test_capacity_shed_is_returned_as_429_not_400(tmp_path, farm, stream):
    """「读数说还有余量、上游却说额度耗尽」=削峰 ⇒ 客户端拿 **429**（按退避策略稍后重试）。

    上游把它包成 400，但这不是请求写错；同一用户请求里不应马上重撞同一模型，
    否则只会把瞬时容量抖动扩大成三次失败。它应在 1s 让路后由**新请求**重新验证。
    """
    import os

    os.environ.setdefault("MOCK_WEBUI_PASSWORD", "mock")
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="400_resource_exhausted").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports, plan_a_live_readout=True)
        try:
            # 让实时读数就位（现场由后台 refresh 循环做，测试里显式调一次）
            await h.gw.refresh_official_quota()
            r = await h.client.post(
                "/v1/messages", json={**anthropic_body("shed", stream=stream), "model": "plan_a_only"}
            )
            return (r.status_code, r.text, h.gw.router.breaker.health(),
                    r.headers.get("retry-after"))
        finally:
            await h.aclose()

    status, text, health, retry_after = run(body())
    assert status == 429, f"削峰必须回 429（客户端会重试），实际 {status}: {text[:300]}"
    assert retry_after == "5", f"削峰必须带可见的 Retry-After，避免 Claude Code 立刻重试：{retry_after!r}"
    assert farm.mocks["plan_a"].stats()["count"] == 1, "同一请求中不应重撞已被削峰的模型"
    # ⛔ 不是「封住这条腿」：让路是秒级的，几秒后同一个上游就能再被选中
    st = health["plan_a"]
    assert st["state"] in ("open", "closed")
    if st["state"] == "open":
        assert st["reopen_in_s"] <= 5.5, st


def test_capacity_shed_without_readout_is_not_retried(tmp_path, farm):
    """负控：没有实时读数的渠道，额度耗尽**当场定案**（上游只被调一次）。

    与上一条的差别就在这个调用次数：有读数 ⇒ 判成削峰、可救援重试；没有读数 ⇒
    按额度耗尽处理，重试只是白等（`_RESCUE_CLASSES` 里没有 `quota_exhausted`）。
    两条都比状态码，但真正的判据是**上游被调了几次** —— 状态码现在两边都是 429
    （上游把 429 译成 400 的翻译层必须被纠正，见 `Engine._client_status`）。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="400_resource_exhausted").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)          # ⛔ 没有 live_readout
        try:
            r = await h.client.post(
                "/v1/messages", json={**anthropic_body("shed2"), "model": "plan_a_only"}
            )
            return r.status_code, farm.mocks["plan_a"].stats()["count"]
        finally:
            await h.aclose()

    status, calls = run(body())
    assert status == 429, "额度耗尽对客户端也是 429（上游的 400 翻译必须被纠正）"
    assert calls == 1, f"额度耗尽不该被救援重试（实测调了 {calls} 次）"


def test_transient_capacity_cooldown_is_rescued_not_reported_as_503(tmp_path, farm):
    """下一次请求在 1s 削峰让路期间到达 ⇒ 应等候后重试，而不是误报 503。

    复现用户现场的架构缺口：前一个并发请求刚将两条 Gemini 腿置于 `cooldown`，
    下一条请求 `tried` 还是空集；旧逻辑只从本请求的失败记录寻找救援目标 ⇒ 没有
    transient，直接 503。soft cooldown 必须可跨请求识别，但不能污染永久 breaker 失败计数。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            h.gw.router.breaker.open_for_transient("plan_a", 1.0)
            r = await h.client.post(
                "/v1/messages", json={**anthropic_body("soft-cooldown"), "model": "plan_a_only"}
            )
            return r.status_code, r.headers.get("x-gateway-provider"), r.text
        finally:
            await h.aclose()

    status, provider, text = run(body())
    assert status == 200, f"短冷却到期后应救回请求，不能错误 503：{status} {text[:300]}"
    assert provider == "plan_a"


def test_plain_400_from_one_provider_fails_over_to_the_next(tmp_path, farm):
    """某一家回 400 不等于**客户端的请求**坏了：换一家可能就过。

    现场（2026-10-24）：Claude Code 的请求被 DeepSeek 官方回 400，而同一请求走
    Google 是 200。旧策略把 400 判成致命 ⇒ 客户端拿到 400，健康腿一次都没被调用。
    否定判据就是那个状态码：策略一退回，这里立刻变 400。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="400_invalid_request").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            r = await h.post(anthropic_body("plain-400"))
            return r.status_code, r.headers.get("x-gateway-provider"), r.text
        finally:
            await h.aclose()

    status, provider, text = run(body())
    assert status == 200, f"400 被当成客户端错误直接回给了客户端：{status} {text}"
    assert provider == "plan_b", (provider, text)
    assert farm.mocks["plan_a"].stats()["count"] == 1
    assert farm.mocks["plan_b"].stats()["count"] == 1


def test_transient_total_outage_is_rescued_instead_of_503(tmp_path, farm):
    """整条链刚全灭、但故障只是瞬时 ⇒ 必须在同一个请求里救回来，⛔ 不能把 503 交给客户端。

    `NoProviderAvailable` 是**唯一**能把 503 直接甩到客户端手上的路径（其余各条都有
    下一级兜底），而它原来的处理是立刻抛 —— 哪怕几条腿只是同时抖了一下。客户端只有
    本网关一个 base_url ⇒ 一次 503 就是整个会话卡死。

    否定判据是状态码：救援一退回，这里立刻变 5xx。另断言 plan_a 被打了**两次**、
    plan_b **一次** —— 换个腿成功不是救援，是普通兜底。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="500_once").port,
        "plan_b": farm.start("plan_b", fail_mode="500_once").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            r = await h.post(anthropic_body("blip"))
            return r.status_code, r.headers.get("x-gateway-provider"), r.text
        finally:
            await h.aclose()

    status, provider, text = run(body())
    assert status == 200, f"一次瞬时抖动被当成了 503：{status} {text}"
    # 救援之后重选走的是正常策略（不是「原路返回」），所以救回来的可能是任意一条腿；
    # 判据是**它被打了两次**而另一条只有一次 —— 只换腿成功不是救援。
    assert provider in ("plan_a", "plan_b"), (provider, text)
    other = "plan_b" if provider == "plan_a" else "plan_a"
    assert farm.mocks[provider].stats()["count"] == 2, (provider, text)
    assert farm.mocks[other].stats()["count"] == 1, (provider, text)


def test_rescue_is_bounded_when_the_whole_chain_is_really_down(tmp_path, farm):
    """救援必须是有限的：真·全灭时照常失败，⛔ 不能变成无限重试把请求挂死。

    这条是上一条的否定控制：只证明「能救」，不证明「只救有限次」，救援就可能变成
    一个永不返回的循环 —— 那比 503 更难排查。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="500").port,
        "plan_b": farm.start("plan_b", fail_mode="500").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            r = await h.post(anthropic_body("down"))
            return r.status_code, r.text
        finally:
            await h.aclose()

    status, text = run(body())
    assert status >= 500, (status, text)
    calls = sum(farm.mocks[k].stats()["count"] for k in ("plan_a", "plan_b"))
    # 完整绕回两圈救援，而不是共享总调用预算后在第二圈中途退出。
    # 两条腿 ×（初始一圈 + 两圈救援）= 6；既要完整遍历，也必须精确收敛。
    assert calls == 6, f"全灭必须在三圈后收敛，上游实际被打了 {calls} 次"
    assert farm.mocks["payg"].stats()["count"] == 0


def test_thinking_only_answer_is_retried_on_the_same_provider(tmp_path, farm):
    """小 max_tokens ⇒ 只出 thinking：必须**在本渠道加大预算重试**，不是换腿。

    现场（2026-10-24）：Claude Code 的小请求让每条腿都返回 thinking-only，
    当时每次都被记成渠道失败 ⇒ 四条腿全部冷却 ⇒ 粘滞会话 503 `status=cooldown`。
    否定判据：候选链上另一条健康腿**一次都不该被调用**（换腿就说明修法没生效）。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="thinking_only_small").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            r = await h.post(anthropic_body("tiny-budget", max_tokens=64))
            return r.status_code, r.headers.get("x-gateway-provider"), r.text
        finally:
            await h.aclose()

    status, provider, text = run(body())
    assert status == 200, (status, text)
    assert provider == "plan_a", (provider, text)
    assert farm.mocks["plan_a"].stats()["count"] == 2, "没有在本渠道加大预算重试"
    assert farm.mocks["plan_b"].stats()["count"] == 0, "把健康腿也拖进来 = 换腿了，不是重试"

    # 反向：正常的渠道下同样的请求只该调用一次（证明重试不是无条件的）
    for m in farm.mocks.values():
        m.reset()
    healthy = {"plan_a": farm.start("plan_a").port,
               "plan_b": farm.start("plan_b").port,
               "payg": farm.start("payg").port}

    healthy_dir = tmp_path / "healthy"
    healthy_dir.mkdir()

    async def body2():
        h = Harness(healthy_dir, healthy)
        try:
            r = await h.post(anthropic_body("tiny-budget", max_tokens=64))
            return r.status_code
        finally:
            await h.aclose()

    assert run(body2()) == 200
    assert farm.mocks["plan_a"].stats()["count"] == 1


def test_temporary_plan_failures_do_not_reach_payg_tail(tmp_path, farm):
    """Plan 腿都暂时 500 时，即使 PAYG 在候选链末端也不得花现金。"""
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="500").port,
        "plan_b": farm.start("plan_b", fail_mode="500").port,
        "plan_c": farm.start("plan_c", fail_mode="500").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports, third_plan_port_key="plan_c")
        try:
            r = await h.post(anthropic_body("S1"))
            return r.status_code, r.headers.get("x-gateway-provider"), r.text
        finally:
            await h.aclose()

    status, prov, text = run(body())
    assert status == 500 and prov is None, (
        f"Plan 暂时故障不应落到 PAYG：{status} {prov} {text}"
    )
    assert farm.mocks["payg"].stats()["count"] == 0, "PAYG 不应被调用"


def test_local_quota_blocks_admission_and_falls_to_payg(tmp_path, farm):
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        # 窗口限额设成 1 ⇒ 任何一次请求的预估量都放不进去
        h = Harness(tmp_path, ports, plan_limit=1.0)
        try:
            r = await h.post(anthropic_body("S1"))
            return r.status_code, r.headers.get("x-gateway-provider"), r.text
        finally:
            await h.aclose()

    status, prov, text = run(body())
    assert status == 200, text
    assert prov == "paid_backup", "本地账本判定额度不足时，就该直接走兜底"


def test_reserve_is_fully_settled_no_leak(tmp_path, farm):
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            for i in range(3):
                r = await h.post(anthropic_body(f"S{i}"))
                assert r.status_code == 200, r.text
            return h.gw.ledger.stats(), h.gw.stats()
        finally:
            await h.aclose()

    ledger, stats = run(body())
    assert ledger["charges"] >= 3, "每次成功调用都应留下一笔结算"
    assert ledger["open_reservations"] == 0, "成功路径上不该有冻结残留"
    # 三个**不同** session ⇒ 每个都走 plan-select，会被分流到更空的那个 plan。
    # 那正是设计行为（只分流新会话），所以按 plan 池合计，别钉死某一个 provider。
    per = {k: v for k, v in stats["by_provider"].items() if k in ("plan_a", "plan_b")}
    assert sum(v["requests"] for v in per.values()) == 3, f"三次调用应全落在 plan 池，实得 {per}"
    assert sum(v["cache_read_tokens"] for v in per.values()) > 0


def test_streaming_settles_usage_and_locks_provider(tmp_path, farm):
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            chunks = []
            async with h.client.stream(
                "POST", "/v1/messages", json=anthropic_body("S1", stream=True)
            ) as resp:
                assert resp.status_code == 200
                prov = resp.headers["x-gateway-provider"]
                async for c in resp.aiter_bytes():
                    chunks.append(c)
            await asyncio.sleep(0.05)
            return prov, b"".join(chunks).decode("utf-8"), h.gw.ledger.stats(), h.gw.stats()
        finally:
            await h.aclose()

    prov, text, ledger, stats = run(body())
    assert prov == "plan_a"
    assert "hello" in text and "data:" in text
    assert ledger["open_reservations"] == 0, "流式结束后也要把冻结结清"
    assert stats["by_provider"]["plan_a"]["requests"] == 1
    assert stats["by_provider"]["plan_a"]["output_tokens"] == 12, (
        "SSE 里的 usage 必须被解析出来，否则流式请求等于白送"
    )


def test_stream_error_before_first_byte_retries_other_provider(tmp_path, farm):
    """首包之前上游就 500 ⇒ 应该换 provider 重试，而不是把错误抛给 Agent。"""
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="500").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            chunks = []
            async with h.client.stream(
                "POST", "/v1/messages", json=anthropic_body("S1", stream=True)
            ) as resp:
                prov = resp.headers["x-gateway-provider"]
                async for c in resp.aiter_bytes():
                    chunks.append(c)
            return resp.status_code, prov, b"".join(chunks).decode("utf-8")
        finally:
            await h.aclose()

    status, prov, text = run(body())
    assert status == 200, text
    assert prov == "plan_b", f"首包前失败必须能切换，实得 {prov}"


def test_openai_protocol_route_passthrough(tmp_path, farm):
    """/v1/chat/completions 走 openai 系适配器，且 usage 能正确结算。"""
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            r = await h.client.post("/v1/chat/completions", json={
                "model": "gpt",
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 16,
            })
            await asyncio.sleep(0.05)
            return r, h.gw.stats()
        finally:
            await h.aclose()

    r, stats = run(body())
    assert r.status_code == 200, r.text
    assert r.headers["x-gateway-provider"] == "gpt_plan"
    assert r.json()["choices"][0]["message"]["content"].startswith("hello")
    assert stats["by_provider"]["gpt_plan"]["requests"] == 1
    assert stats["by_provider"]["gpt_plan"]["cache_read_tokens"] > 0


GO_HEADERS = """    headers:
      x-opencode-session: "{session_id}"
      User-Agent: orchestra/0.1 (test)
"""


def test_channel_headers_reach_the_upstream_with_the_session_id(tmp_path, farm):
    """按渠道声明的出站头必须**真的发到上游**，且会话 id 要随会话变。

    判据取假上游收到的请求头，不取网关自己的字段 —— 后者只能证明
    「我算对了」，证不了「我发出去了」。OpenCode Go 就是靠这个头区分会话的，
    头没到 = 上游 400，而网关这边一切自检都是绿的。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }
    payg = farm.mocks["payg"]

    def chat(text: str) -> dict:
        return {"model": "gpt", "messages": [{"role": "user", "content": text}],
                "max_tokens": 16}

    async def body():
        h = Harness(tmp_path, ports, gpt_headers=GO_HEADERS)
        try:
            # 客户端塞一个假 Authorization：它绝不能出现在上游请求里
            await h.client.post("/v1/chat/completions", json=chat("turn-one"),
                                headers={"authorization": "Bearer agent-local-fake"})
            first = payg.stats()["last_headers"]
            # 同一会话的第二轮：首条消息不变 ⇒ 会话 id 必须不变（Go 靠它做路由与缓存）
            await h.client.post("/v1/chat/completions", json={
                "model": "gpt", "max_tokens": 16,
                "messages": [{"role": "user", "content": "turn-one"},
                             {"role": "assistant", "content": "ok"},
                             {"role": "user", "content": "turn-two"}],
            })
            second = payg.stats()["last_headers"]
            await h.client.post("/v1/chat/completions", json=chat("a-different-conversation"))
            other = payg.stats()["last_headers"]
            return first, second, other
        finally:
            await h.aclose()

    first, second, other = run(body())

    assert first["x-opencode-session"].startswith("sess-"), (
        f"会话头必须真的到上游，实得 {first.get('x-opencode-session')!r}"
    )
    assert second["x-opencode-session"] == first["x-opencode-session"], (
        "同一会话的多轮必须发同一个 id，否则上游每轮都当新会话，缓存全废"
    )
    assert other["x-opencode-session"] != first["x-opencode-session"], (
        "不同会话必须发不同 id，否则所有会话被上游粘成一个"
    )
    assert first["user-agent"].startswith("orchestra/"), (
        f"静态头也要发出去，实得 {first.get('user-agent')!r}"
    )
    assert first["authorization"] == "Bearer " + __import__("os").environ["MOCK_KEY_PAYG"], (
        "上游收到的必须是网关自己的凭据 —— Agent 的本地假 key 漏上去就是凭据泄漏"
    )


def test_query_string_reaches_the_upstream(tmp_path, farm):
    """入站 query string 必须原样到上游 —— Claude Code 发的就是 `?beta=true`。

    这一截曾经被**静默**吃掉：适配器只拼 `base_url + path`，全仓没有一处读
    `request.url.query`。症状不是报错，是「上游的 beta 能力悄悄不生效」。

    判据取**假上游收到的 query**，不取网关自己的字段 —— 后者只证明「我打算发它」。
    两向都要测：「带 query 时到达」+「不带 query 时上游收到空」；只测前者的话，
    一个把 query 写死成常量的实现也会通过。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }
    names = ("plan_a", "plan_b", "payg")

    # 落点必须**现找**，不能假定还是 plan_a：同一别名下 plan_a/plan_b 等价，
    # 第二轮换手到 plan_b 时，「读 plan_a 的 last_query」会把上一轮的残留
    # 当成这一轮的读数 —— 实测就是这样把 `'beta=true'` 印成了「不带 query 时
    # 上游仍收到 beta=true」的假象（真因是那条请求根本没到 plan_a）。
    def snapshot() -> dict[str, int]:
        return {n: farm.mocks[n].stats()["paths"]["anthropic"] for n in names}

    def landed(before: dict[str, int]) -> dict:
        hits = [(n, farm.mocks[n].stats()) for n in names
                if farm.mocks[n].stats()["paths"]["anthropic"] > before[n]]
        assert len(hits) == 1, f"预期恰好一个上游收到这次请求，实得 {[n for n, _ in hits]}"
        return hits[0][1]

    async def body():
        h = Harness(tmp_path, ports)
        try:
            b0 = snapshot()
            r = await h.client.post("/v1/messages?beta=true", json=anthropic_body("Q1"))
            assert r.status_code == 200, r.text
            with_query = landed(b0)

            b1 = snapshot()
            r = await h.client.post("/v1/messages", json=anthropic_body("Q2"))
            assert r.status_code == 200, r.text
            without = landed(b1)
            return with_query, without
        finally:
            await h.aclose()

    with_query, without = run(body())

    assert with_query["last_query"] == "beta=true", (
        f"query 没到上游，实得 {with_query['last_query']!r}"
    )
    assert without["last_query"] == "", (
        f"不带 query 的请求，上游必须收到空 —— 实得 {without['last_query']!r}"
        "（写死成常量 / 留一个光秃秃的 '?' 都会在这里显形）"
    )


def test_anthropic_request_never_lands_on_openai_provider(tmp_path, farm):
    """协议不匹配要在**路由阶段**挡掉，不能等到调用时才失败。

    smart 别名里**真的**放着一个 openai 系渠道（gpt_plan，billing=plan 且无窗口
    ⇒ 额度上永远可用），所以这条判据是可证伪的：过滤一旦失效，plan_a/plan_b
    都被排除后它就会被选中。判据取假上游**按协议分**的命中数，不看响应体 ——
    协议错了也可能碰巧回 200，从响应反推证不了。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="500").port,
        "plan_b": farm.start("plan_b", fail_mode="500").port,
        "payg": farm.start("payg").port,
    }
    paid = farm.mocks["payg"]

    async def body():
        h = Harness(tmp_path, ports)
        try:
            r = await h.post(anthropic_body("S1"))
            return r.status_code, r.headers.get("x-gateway-provider"), r.text
        finally:
            await h.aclose()

    status, prov, text = run(body())
    assert status == 500 and prov is None, text
    stats = paid.stats()
    assert stats["paths"]["openai"] == 0, (
        "anthropic 请求一次都不该打到 openai 端点 —— 打到了就是协议过滤失效"
    )
    assert stats["paths"]["anthropic"] == 0, "临时 Plan 故障不能触发 PAYG"


def test_admin_endpoints_render(tmp_path, farm):
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            await h.post(anthropic_body("S1"))
            q = await h.client.get("/admin/quota")
            hh = await h.client.get("/admin/health")
            mm = await h.client.get("/admin/models")
            return q.json(), hh.json(), mm.json()
        finally:
            await h.aclose()

    quota, health, models = run(body())
    assert quota["providers"]["plan_a"]["windows"]
    assert quota["providers"]["plan_a"]["windows"][0]["source"] in (
        "local_ledger", "official_api", "error_inference"
    )
    assert models["aliases"]["smart"][0]["provider"] == "plan_a"
    assert "breakers" in health and "sessions" in health


def test_models_endpoint_lists_aliases_not_upstream_names(tmp_path, farm):
    """`/v1/models` 只列**别名** —— 客户端和本机方案管理器的「检测模型」都读它。

    ⛔ 判据必须**两向**：既要有别名，也要**没有上游真名**。「别名在里面」这一条
    在「把真名一起列上去」的实现下也会通过，而那一版会让客户端照着发真名、
    拿到 `400 未知 model alias` —— 一个看起来更全、实际不能用的清单比没有更坏。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            m = await h.client.get("/v1/models")
            a = await h.client.get("/admin/models")
            return m.json(), a.json()
        finally:
            await h.aclose()

    models, admin = run(body())
    ids = [x["id"] for x in models["data"]]
    assert models["object"] == "list"
    assert ids == sorted(admin["aliases"]), ids      # 与 /admin/models 是同一份清单
    upstream = {c["model"] for v in admin["aliases"].values() for c in v}
    assert upstream, "夹具本身得先有上游真名，否则下面那条断言是空转"
    assert not (upstream & set(ids)), upstream & set(ids)


def test_antigravity_token_refresh_401_is_transient_not_auth_circuit_break(tmp_path, farm):
    """单次 Google OAuth token refresh 401 不能把 Gemini 腿熔断 900s。

    实测（2026-10-28）：代理偶发返回 `Authentication failed. Make sure Antigravity is
    running with a valid token.`，之后对同一模型的真实 `/v1/messages` 又返回 200。
    把它按静态 API_KEY 错误处理会进长 AUTH 冷却，健康备份腿就被 sticky 503 擋住。
    精确匹配这句代理错误 ⇒ SERVER_ERROR（≤120s），同时 failover 到 plan_b；普通
    `invalid api key` 仍由下面的负控按 AUTH 处理。
    """
    import os

    os.environ.setdefault("MOCK_WEBUI_PASSWORD", "mock")
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="401_antigravity_token").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports, plan_a_live_readout=True)
        try:
            h.gw.router._active_plan = "plan_a"  # 确定性地把瞬时 401 喂给目标腿
            await h.gw.refresh_official_quota()
            r = await h.post(anthropic_body("oauth-refresh-401"))
            return r.status_code, r.headers.get("x-gateway-provider"), h.gw.router.breaker.health()
        finally:
            await h.aclose()

    status, provider, health = run(body())
    assert status == 200 and provider == "plan_b"
    assert health["plan_a"]["state"] == "closed"
    assert farm.mocks["plan_a"].stats()["count"] == 1


def test_gemini_capacity_sheds_fall_back_to_go_plan(tmp_path, farm):
    """Gemini 两个模型同属一个 OAuth 账号、可能同一时刻都被 Google 削峰。

    用户连续收到 `capacity_shed | capacity_shed | ... | PAYG 未启用` 时，曾因
    `gemini-cc` alias 没有健康 Plan 出口而失败。目标行为是：tier 2 两腿被削峰后，
    直接下沉到 tier 3 OpenCode Go Plan，200 返回；不进 PAYG。
    """
    import os

    os.environ.setdefault("MOCK_WEBUI_PASSWORD", "mock")
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="400_resource_exhausted").port,
        "plan_b": farm.start("plan_b", fail_mode="400_resource_exhausted").port,
        "plan_c": farm.start("plan_c").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(
            tmp_path, ports, third_plan_port_key="plan_c",
            plan_a_tier=2, plan_b_tier=2, third_plan_tier=3,
            plan_a_live_readout=True, plan_b_live_readout=True,
        )
        try:
            await h.gw.refresh_official_quota()
            r = await h.client.post(
                "/v1/messages", json={**anthropic_body("gemini-go-failover"), "model": "gemini_test"}
            )
            return r.status_code, r.headers.get("x-gateway-provider"), r.text
        finally:
            await h.aclose()

    status, provider, text = run(body())
    assert status == 200, f"两个 Gemini 模型都被削峰时应落到 Go Plan，而不是 429：{text[:300]}"
    assert provider == "plan_c"
    assert farm.mocks["plan_a"].stats()["count"] == 1
    assert farm.mocks["plan_b"].stats()["count"] == 1
    assert farm.mocks["plan_c"].stats()["count"] == 1
    assert farm.mocks["payg"].stats()["count"] == 0, "有可用 Go Plan 时绝不调用 PAYG"


def test_deepseek_compatible_path_lowers_inline_tool_definition(tmp_path, farm):
    """DeepSeek 422 `unknown variant tool_definition, expected tool_reference` 的 E2E 修复。

    Claude Code 新版 inline-tools beta 会把完整定义放进 messages[].content 的
    `tool_addition.tool_definition`。DeepSeek Anthropic-compatible parser 只收
    `tool_reference` ⇒ 对这个 provider 将可表示的 custom definition 提升到顶层 tools，
    同一历史位置改成 reference；既不丢工具 schema，也不把 422 泄漏给客户端。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="reject_inline_tool_definition").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports, plan_a_supports_inline_tool_additions=False)
        request = anthropic_body("inline-tool")
        request["messages"] = [
            {"role": "user", "content": "First turn"},
            {"role": "system", "content": [{
                "type": "tool_addition",
                "tool": {"type": "tool_definition", "definition": {
                    "name": "mcp__repo__lookup",
                    "description": "Look up a repository file",
                    "input_schema": {"type": "object", "properties": {
                        "path": {"type": "string"}}, "required": ["path"]},
                }},
            }]},
            {"role": "user", "content": "Use the lookup tool"},
        ]
        try:
            r = await h.post(request)
            received = farm.mocks["plan_a"].stats()["last_body"]
            return r.status_code, r.headers.get("x-gateway-provider"), received
        finally:
            await h.aclose()

    status, provider, received = run(body())
    assert status == 200 and provider == "plan_a"
    assert received["tools"] == [{
        "name": "mcp__repo__lookup",
        "description": "Look up a repository file",
        "input_schema": {"type": "object", "properties": {
            "path": {"type": "string"}}, "required": ["path"]},
    }]
    assert received["messages"][1]["content"][0]["tool"] == {
        "type": "tool_reference", "name": "mcp__repo__lookup",
    }


def test_missing_provider_key_is_a_retryable_failure_not_a_500(tmp_path, farm, monkeypatch):
    """凭据缺失必须换下一条腿，而不是把整条聚合链变成 500。

    实测（2026-11-02）：proxy.env 的 `API_KEY` 被写成 `cdAPI_KEY`，网关重启后
    smart-cc 每次都在 antigravity_gemini 上抛 `RuntimeError`，ASGI 直接回 500，
    后面的 Opus / DeepSeek 兜底一次都没走到 —— 客户端看到「还有额度却一直 500」。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }
    monkeypatch.delenv("MOCK_KEY_PLAN_A", raising=False)

    async def body():
        # plan_a 的 tier 压到 1（其余腿默认 99），保证它排在最前面：
        # 否则这条用例可能根本没碰到它。
        h = Harness(tmp_path, ports, plan_a_tier=1)
        try:
            r = await h.post(anthropic_body("missing-key"))
            return r.status_code, r.headers.get("x-gateway-provider")
        finally:
            await h.aclose()

    status, provider = run(body())
    assert status == 200, "缺凭据的腿应被跳过，而不是 500"
    assert provider == "plan_b"
    assert farm.mocks["plan_a"].stats()["count"] == 0, "凭据缺失的腿不该发出任何请求"


def test_attempt_chain_is_visible_in_admin_health(tmp_path, farm):
    """响应头只带得下最终决策，整条尝试链必须能从 /admin/health 读到。

    否则「为什么这次切了」在运行时无解 —— 一次 429 的切换，客户端只看到
    最后那个 provider，看不出前面撞过谁。

    ⚠️ 2026-10-25 起这条同时钉住「鉴权压过瞬时失败」：救援重试会把 plan_a 的 500
    排到最后，若按「最后一次尝试」取状态码，客户端读到 500 而真因是 plan_b 的 401
    （换 key 才是处置）—— 那一版实测就是这样红的。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="500").port,
        "plan_b": farm.start("plan_b", fail_mode="401").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            r = await h.post(anthropic_body("S1"))
            hh = await h.client.get("/admin/health")
            return r.status_code, r.headers.get("x-gateway-provider"), hh.json()
        finally:
            await h.aclose()

    status, prov, health = run(body())
    assert status == 401 and prov is None
    chain = [(e["provider"], e["error_class"]) for e in health["stats"]["recent"]]
    assert ("plan_a", "server_error") in chain, f"失败的尝试必须留痕，实得 {chain}"
    assert ("plan_b", "auth") in chain, f"实得 {chain}"
    assert all(provider != "paid_backup" for provider, _ in chain), (
        f"Plan 上游暂时错误时不应调用 PAYG，实得 {chain}"
    )


# --------------------------------------------------------------------------- 生命周期

def drain(h: Harness, pid: str, *, used: float = 1000.0) -> None:
    """把某条 Plan 的 5h 窗口摆到指定已用值（官方精值的公开注入口）。

    ⚠️ 只覆盖 5h 这一档：headroom 是各窗口的**最小**值 ⇒ 5h 摆到 1000/1000
    就等于整条渠道 0 余量，不必再去动 7d。
    """
    h.gw.quota.note_official(
        pid, "5h", limit=1000.0, used=used, reset_at=time.time() + 3600.0
    )


def test_draining_plan_takes_no_new_session_but_keeps_the_running_one(tmp_path, farm):
    """端到端验「两个准入谓词」：吃紧的 Plan 对新会话关门，对在跑的会话**不关门**。

    这条链是 quota → lifecycle → router 三段拼起来的，任何一段没接上，
    下面两个断言里必有一个翻面：接不上 ⇒ 新会话还会落到 plan_a（缓存全废）；
    接反了 ⇒ 在跑的会话被赶走。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            # 把会话钉在 plan_a 上：粘滞表是公开注入点，不靠「第一跳碰巧选中」
            h.gw.affinity.bind(scope_key("sid-old", "smart"), "plan_a", "dom_a", "claude-opus-4-6")
            r1 = await h.post(anthropic_body("m"), headers={"x-session-id": "sid-old"})

            drain(h, "plan_a", used=950.0)          # headroom 5% < drain 10%
            st = h.gw.lifecycle.state(h.cfg.providers["plan_a"], time.time())

            r2 = await h.post(anthropic_body("m"), headers={"x-session-id": "sid-old"})
            r3 = await h.post(anthropic_body("n"), headers={"x-session-id": "sid-new"})
            return (st.status, st.headroom,
                    r1.headers.get("x-gateway-provider"), r1.headers.get("x-gateway-reason"),
                    r2.status_code, r2.headers.get("x-gateway-provider"),
                    r3.status_code, r3.headers.get("x-gateway-provider"),
                    farm.mocks["plan_b"].stats()["count"])
        finally:
            await h.aclose()

    (status, headroom, p1, why1, s2, p2, s3, p3, plan_b_hits) = run(body())
    assert status == "draining" and headroom == pytest.approx(0.05, abs=1e-6), (status, headroom)
    # 未吃紧时的正控：这条会话本来**确实**能落在 plan_a（且走的是粘滞）
    assert (p1, why1.startswith("sticky")) == ("plan_a", True), (p1, why1)
    assert s2 == 200 and p2 == "plan_a", f"在跑的会话被吃紧的 Plan 赶走了：{p2}"
    assert s3 == 200 and p3 != "plan_a", f"吃紧的 Plan 还在接新会话：{p3}"
    assert plan_b_hits == 1, "新会话应当真的打到 plan_b 的假上游上"


def test_entering_payg_emits_a_critical_event(tmp_path, farm):
    """Plan 全打满 ⇒ 请求落到兜底档，同时**必须**产生一条 CRITICAL 事件。

    兜底是按量付费：它不拦请求，所以「已经在花现金」这件事只能靠告警传达。
    事件能进 history 是同步的（投递才是异步的）⇒ 请求返回后立刻读得到。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            drain(h, "plan_a")
            drain(h, "plan_b")
            r = await h.post(anthropic_body("S1"))
            return (r.status_code, r.headers.get("x-gateway-provider"),
                    h.gw.events.recent(50))
        finally:
            await h.aclose()

    status, prov, events = run(body())
    assert (status, prov) == (200, "paid_backup"), (status, prov)
    payg = [e for e in events if e["kind"] == "payg_entered"]
    assert len(payg) == 1, f"首次进入兜底必须且只能报一次：{events}"
    assert payg[0]["level"] == "critical"
    # ⚠️ usable_plans=1 而不是 0：池容量按 billing 数，不按协议过滤 ——
    # 那一条「可用」的是 gpt_plan（openai 协议，本请求根本用不上）。
    # 这正是它落到兜底的原因，也是「池读数 ≠ 本请求的可达集」的现场。
    d = payg[0]["detail"]
    assert (d["usable_plans"], d["total_plans"]) == (1, 3), d
    # ⭐ 光印池读数是不够的：`usable_plans` 是**池子**的读数，与「本请求一条 plan
    #   都够不着」并不矛盾（这里就是 1/3 却落到兜底）⇒ 告警必须逐条给出落选原因，
    #   否则读的人只能看到「还有一堆额度却在烧兜底」，查不出是谁挡的。
    assert d["plan_rejections"], d
    assert any("plan_a" in s for s in d["plan_rejections"]), d["plan_rejections"]
    assert any("plan_b" in s for s in d["plan_rejections"]), d["plan_rejections"]


def _break_urls(monkeypatch, prefixes: list[str]) -> None:
    """让匹配 `prefixes` 的出站 POST 抛**裸 SSL 异常**（不是 httpx.HTTPError）。"""
    real_post = httpx.AsyncClient.post

    async def fake_post(self, url, **kw):
        target = str(url)
        if any(target.startswith(p) for p in prefixes):
            raise ssl.SSLError(1, "[SSL: SSLV3_ALERT_BAD_RECORD_MAC] bad record mac")
        return await real_post(self, url, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)


def test_raw_transport_error_fails_over_instead_of_a_bare_500(tmp_path, farm, monkeypatch):
    """上游的传输层异常**不是** httpx.HTTPError 一族时，不许变成网关的裸 500。

    现场（2026-10-16，有完整 traceback）：`ssl.SSLError: [SSL: SSLV3_ALERT_BAD_RECORD_MAC]`
    从 anyio 的 TLS 流里直接冒到 `client.post()` 外面。`except httpx.HTTPError` 漏掉
    它 ⇒ 它穿过 `handle()` 抛到 FastAPI，客户端拿到的是框架的裸 500（body 是
    `Internal Server Error` 而不是 JSON）—— 一次**上游坏了**被报成了**网关坏了**，
    而客户端只能读出「5xx status code (no body)」。

    判据取两侧：① 还有健康腿时换腿并 200；② 负控见下一条（全挂时必须是 JSON 错误体）。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }
    _break_urls(monkeypatch, [f"http://127.0.0.1:{ports['plan_a']}"])

    async def body():
        h = Harness(tmp_path, ports)
        try:
            return await h.post(anthropic_body("S1"))
        finally:
            await h.aclose()

    r = run(body())
    assert r.status_code == 200, r.text
    assert r.headers["x-gateway-provider"] == "plan_b", (
        f"坏腿必须被换掉，实得 {r.headers.get('x-gateway-provider')}"
    )


def test_every_transport_error_still_yields_a_json_error_body(tmp_path, farm, monkeypatch):
    """负控：所有腿都抛裸 SSL 异常时，客户端拿到的必须是**有 body 的 JSON 错误**。

    与上一条只差「有几条腿坏」这一个变量：少了它，「换腿成功」与「根本没走到异常
    处理」会印出同一个读数。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }
    _break_urls(monkeypatch, [
        f"http://127.0.0.1:{ports['plan_a']}",
        f"http://127.0.0.1:{ports['plan_b']}",
        f"http://127.0.0.1:{ports['payg']}",
    ])

    async def body():
        h = Harness(tmp_path, ports)
        try:
            return await h.post(anthropic_body("S1"))
        finally:
            await h.aclose()

    r = run(body())
    assert r.status_code in (502, 503), (r.status_code, r.text[:200])
    payload = r.json()                      # ⛔ 框架的裸 500 在这一行就会炸
    assert payload["type"] == "error", payload
    assert payload["error"]["message"], "错误体必须带原因，不能只有一个状态码"


def test_payg_only_alias_does_not_report_a_fallback(tmp_path, farm):
    """负控：别名里**一条 plan 都没有**时落到 payg，⛔ 不许报「已进入兜底档」。

    现场对应 `cc` 别名（`~/.claude/settings.json` 里 haiku 角色的落点）：它只有
    `deepseek_anthropic` 一条腿，而 router 的兜底层恰好就是唯一层 ⇒ `reason` 照样是
    `payg-fallback`。凭 reason 判兜底 ⇒ 每一次后台调用都印一条 CRITICAL，而同一行
    自己写着「当前可用 Plan 9/9」（实测 11 小时里 523 条）。判据必须是「这个别名
    本来有没有 plan 可走」。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            r = await h.post({**anthropic_body("P"), "model": "payg_only"})
            return (r.status_code, r.headers.get("x-gateway-provider"),
                    r.headers.get("x-gateway-reason"),
                    [e for e in h.gw.events.recent(50) if e["kind"] == "payg_entered"])
        finally:
            await h.aclose()

    status, prov, why, payg = run(body())
    assert (status, prov) == (200, "paid_backup"), (status, prov, why)
    assert payg == [], f"显式 payg 别名不是兜底，不该报 CRITICAL：{payg}"
    # ⚠️ 正控是 test_entering_payg_emits_a_critical_event：同一个 payg 腿、别名里
    # **有** plan 且全打满 ⇒ 必须报，且只报一次。两条用例合起来才钉住这个判据 ——
    # 只留负控的话，把 note_request 整条删掉也能绿。


def test_payg_bound_session_goes_back_to_a_plan_once_it_recovers(tmp_path, farm):
    """⚠️ 兜底档**不许粘**：plan 恢复后，粘在 payg 上的会话必须搬回 plan。

    现场（2026-10-16 本机，`/admin/health` 读数）：一个会话落到 `deepseek_anthropic`
    之后，即便 `cliproxy_codex_anthropic` 早已恢复（headroom 0.83、
    accepts_new_session=true、新会话全部落回 CPA），它**每一次**请求都还在 PAYG 上 ——
    粘滞层（`_pick` 第一层）对 payg 腿和对 plan 腿一视同仁，而 TTL 是 6 小时。
    代价是真金白银：那条会话剩下的每一轮都在按 token 计费。

    判据不是「它会重选」（新会话本来就会重选），而是**同一条会话**在 plan 恢复后
    必须换人，且换人这件事要被点名（`rebind-from:` 前缀 = 一次 cache miss 的代价）。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)
        try:
            # ① 只把 Plan 额度摆成确实耗尽 ⇒ 允许一次 PAYG 兜底
            drain(h, "plan_a")
            drain(h, "plan_b")
            r1 = await h.post(anthropic_body("S1"))
            rebinds_after_r1 = h.gw.router.rebinds
            # ② Plan 额度恢复（同一会话后续请求必须从 PAYG 搬回 Plan）
            for pid in ("plan_a", "plan_b"):
                h.gw.quota.note_official(
                    pid, "5h", limit=1000.0, used=0.0,
                    reset_at=time.time() + 3600.0,
                )
            # ③ 同一条会话再发一发
            r2 = await h.post(anthropic_body("S1"))
            r3 = await h.post(anthropic_body("S1"))
            return (r1, r2, r3, rebinds_after_r1, h.gw.router.rebinds)
        finally:
            await h.aclose()

    r1, r2, r3, rebinds_after_r1, rebinds_after_r3 = run(body())
    assert (r1.status_code, r1.headers["x-gateway-provider"]) == (200, "paid_backup"), (
        r1.status_code, r1.headers.get("x-gateway-provider"), r1.text[:300],
    )
    assert r2.status_code == 200, r2.text
    assert r2.headers["x-gateway-provider"] in ("plan_a", "plan_b"), (
        f"plan 已恢复，粘在兜底上的会话必须搬回 plan，实得 "
        f"{r2.headers['x-gateway-provider']}（reason={r2.headers['x-gateway-reason']}）"
    )
    # 搬回来这件事要被点名：它是一次**全额 cache miss**，不是免费的换人
    assert r2.headers["x-gateway-reason"].startswith("rebind-from:paid_backup"), (
        r2.headers["x-gateway-reason"]
    )
    # 搬回 plan **恰好**是一次换人：r3 是 sticky，不该再计入
    assert rebinds_after_r3 - rebinds_after_r1 == 1, (
        f"搬回 plan 必须被数成一次换渠道，实得 {rebinds_after_r3 - rebinds_after_r1}"
    )
    # ④ 搬回来之后就该**粘住**（别在 plan 之间来回跳）—— 兜底不粘 ≠ 粘滞没了
    assert r3.headers["x-gateway-provider"] == r2.headers["x-gateway-provider"], (
        r3.headers["x-gateway-provider"], r2.headers["x-gateway-provider"],
    )
    assert r3.headers["x-gateway-reason"].startswith("sticky:"), (
        r3.headers["x-gateway-reason"]
    )


def test_ordered_plan_session_recovers_to_preferred_over_http(tmp_path, farm):
    """同一会话经真实假上游：首选故障→Plan 兜底→首选恢复；不改生产额度。"""
    for mock in farm.mocks.values():
        mock.reset()
    ports = {pid: farm.start(pid).port for pid in ("plan_a", "plan_b", "payg")}

    async def body():
        from orchestra.config import AliasSpec

        # 两个恢复时间旋钮均设 0：这里只验证 HTTP 故障→恢复→回切链路。
        # 驻留与检查间隔的假时钟边界由 test_recovery_schedule.py 覆盖。
        h = Harness(tmp_path, ports, control_block=DWELL_OFF + "  recovery_check_interval_s: 0\n")
        h.cfg.aliases["agentos-superior"] = AliasSpec(
            "agentos-superior",
            (("plan_a", "claude-opus-4-6"), ("plan_b", "claude-opus-4-6")),
        )
        payload = dict(anthropic_body("ordered-recovery"), model="agentos-superior")
        try:
            # 首次真实 5xx 走低档；第二次仍停用，不能反复换绑。
            farm.mocks["plan_a"].set_fail_mode("500")
            r1 = await h.post(payload)
            h.gw.quota.ledger.set_provider_disabled("plan_a", True)
            r2 = await h.post(payload)
            farm.mocks["plan_a"].set_fail_mode("none")
            h.gw.quota.ledger.set_provider_disabled("plan_a", False)
            h.gw.breaker.record_success("plan_a", 0.01)
            r3 = await h.post(payload)
            r4 = await h.post(payload)
            return r1, r2, r3, r4
        finally:
            await h.aclose()

    responses = run(body())
    assert [r.status_code for r in responses] == [200, 200, 200, 200]
    assert [r.headers.get("x-gateway-provider") for r in responses] == [
        "plan_b", "plan_b", "plan_a", "plan_a",
    ]
    assert responses[1].headers["x-gateway-reason"].startswith("sticky:")
    assert responses[2].headers["x-gateway-reason"].startswith("rebind-from:plan_b")
    assert responses[3].headers["x-gateway-reason"].startswith("sticky:")
    assert farm.mocks["payg"].stats()["count"] == 0


def test_expiry_does_not_kill_an_in_flight_request(tmp_path, farm, monkeypatch):
    """到期时刻落在**飞行途中**：请求必须照常返回，只有**新**会话被挡住。

    「到期」是准入条件，不是取消条件 —— 已经发出去的请求若因为某个后台巡检
    翻了状态而被掐掉，用户看到的是随机 5xx。判据取两侧：
    ① 送达的这一次 200，且 provider 仍是那条计划（走的是粘滞 = 入场时它还没到期）；
    ② 同一时刻它已 EXPIRED ⇒ 新会话不再落上去（否则①可能是「闸门根本没在判」）。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        # 假上游慢2.5s，观测到送达后推进路由时钟过期，不依赖测试实例构建耗时。
        "plan_a": farm.start("plan_a", delay=2.5).port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }
    from types import SimpleNamespace
    from orchestra.router import router as router_module

    expires_at = time.time() + 60
    clock = [expires_at - 1]
    # 仅控制路由时钟，不修改HTTP进程、超时机制或其它模块的真实时间。
    monkeypatch.setattr(router_module, "time", SimpleNamespace(time=lambda: clock[0]))

    async def body():
        h = Harness(tmp_path, ports, plan_a_expires_at=expires_at)
        request = None
        try:
            h.gw.affinity.bind(scope_key("sid-old", "smart"), "plan_a", "dom_a", "claude-opus-4-6")
            request = asyncio.create_task(h.post(anthropic_body("slow"), headers={"x-session-id": "sid-old"}))
            async with asyncio.timeout(10):
                while not (await asyncio.to_thread(farm.mocks["plan_a"].stats))["paths"]["anthropic"]:
                    await asyncio.sleep(0.01)
            assert not request.done(), "必须在请求飞行途中触发到期"
            clock[0] = expires_at + 1
            r = await request
            finished = clock[0]
            r2 = await h.post(anthropic_body("after"), headers={"x-session-id": "sid-new"})
            return (r.status_code, r.headers.get("x-gateway-provider"),
                    r.headers.get("x-gateway-reason"), finished,
                    r2.status_code, r2.headers.get("x-gateway-provider"),
                    farm.mocks["plan_a"].stats()["count"])
        finally:
            if request is not None and not request.done():
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
            await h.aclose()

    status, prov, reason, finished, s2, p2, hits = run(body())
    assert (status, prov) == (200, "plan_a"), (status, prov)
    assert reason.startswith("sticky"), f"入场时它还没到期，应当走粘滞：{reason}"
    assert finished > expires_at, "响应回来时还没到期 ⇒ 这条用例没测到要测的东西"
    assert (s2, p2) == (200, "plan_b"), f"已到期的 Plan 还在接新会话：{p2}"
    assert hits == 1, f"在途请求不该被重试（plan_a 假上游被调了 {hits} 次）"


# --------------------------------------------------------------------------- 额度块调度

# 量子取 0.1 = 5h 窗满额 / 最大窗满额（1000 / 10000）⇒ **一整管正好是一根 5h 管**。
# 与 OpenCode Go 的 5h 20% / 周 50% / 月 100% 同形，只是这里把 5h 那根管当成了单位。
# ⛔ 量化调度默认是**关**的（control.activation_quantum = 0）⇒ 这一段之外的所有
# 既有用例仍然走 score 选人，一个字都没变。
QBLOCK = "\ncontrol:\n  activation_quantum: 0.1\n  fragment_floor: 0.5\n"
#: 关掉「降级后最小粘滞时长」，让回切链路在单次用例里可测（默认 300s）。
DWELL_OFF = "\ncontrol:\n  recovery_min_dwell_s: 0\n"


def test_quantized_sticky_failover_raises_the_bar_for_switching(tmp_path, farm):
    """Quantized Sticky Failover 的端到端读数：**能跑就不换，换就要换一根整管**。

    三段，缺一段这条用例就退化成「随便挑一个」：
      ① 冷路径挑出 plan_a，理由里带着块账；
      ② plan_a 只剩半管（还能跑）⇒ **新会话仍然落 plan_a**（plan_b 一发都没收到），
         这是「Stickiness > Load Balancing」，也是老行为会翻面的那一格；
      ③ plan_a 真的用不动了 ⇒ 才切 plan_b，而且必须是**有整管**的那条。
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports, control_block=QBLOCK)
        try:
            r1 = await h.post(anthropic_body("S1"))
            drain(h, "plan_a", used=500.0)          # 5h 剩半 ⇒ 0 个完整块，但还能跑
            r2 = await h.post(anthropic_body("S2"))  # 新会话
            b_hits_while_a_alive = farm.mocks["plan_b"].stats()["count"]
            drain(h, "plan_a", used=1000.0)         # 5h 用光
            r3 = await h.post(anthropic_body("S3"))
            return (r1.headers.get("x-gateway-provider"), r1.headers.get("x-gateway-reason"),
                    r2.headers.get("x-gateway-provider"), r2.headers.get("x-gateway-reason"),
                    b_hits_while_a_alive,
                    r3.status_code, r3.headers.get("x-gateway-provider"),
                    r3.headers.get("x-gateway-reason"))
        finally:
            await h.aclose()

    p1, why1, p2, why2, b_hits, s3, p3, why3 = run(body())
    # ① 冷路径：5h 一管 = 0.1 归一化单位，周窗还能跑 10 管
    assert (p1, why1) == ("plan_a", "plan-activate blocks=1 future=10 cap=0.1000"), (p1, why1)
    # ② 半管状态：指针命中，理由不再是块账；plan_b 一次都没被打到
    assert (p2, why2) == ("plan_a", "plan-sticky-active"), (p2, why2)
    assert b_hits == 0, "当前 upstream 还能接新会话，就把新会话赶去了别人家"
    # ③ 才轮到切换
    assert s3 == 200 and p3 == "plan_b", (s3, p3)
    assert why3.startswith("plan-activate"), why3


def test_a_fragment_that_can_fill_half_a_block_is_still_used(tmp_path, farm):
    """连一整管都凑不齐时，够半管的碎片仍然要用（应急档），⛔ 不直接跳到付费。"""
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports, control_block=QBLOCK)
        try:
            drain(h, "plan_a", used=500.0)          # cap 0.05 = 门槛 0.5×0.1
            drain(h, "plan_b", used=500.0)
            r = await h.post(anthropic_body("S1"))
            return (r.status_code, r.headers.get("x-gateway-provider"),
                    r.headers.get("x-gateway-reason"))
        finally:
            await h.aclose()

    status, prov, why = run(body())
    assert (status, prov) == (200, "plan_a"), (status, prov)
    assert why == "plan-fragment cap=0.0500 floor=0.0500", why


def test_below_floor_fragments_do_not_fall_back_to_payg(tmp_path, farm):
    """碎片小到不值得冷启动缓存，但这不等于额度用尽，不得因此烧 PAYG。"""
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports, control_block=QBLOCK)
        try:
            drain(h, "plan_a", used=600.0)          # cap 0.04 < 0.05
            drain(h, "plan_b", used=600.0)
            r = await h.post(anthropic_body("S1"))
            return (r.status_code, r.headers.get("x-gateway-provider"),
                    r.headers.get("x-gateway-reason"),
                    farm.mocks["plan_a"].stats()["count"],
                    farm.mocks["payg"].stats()["count"])
        finally:
            await h.aclose()

    status, prov, why, plan_hits, payg_hits = run(body())
    assert status == 503 and prov is None, (status, prov, why)
    assert plan_hits == 0, "碎片都在门槛以下，还是打到了 plan_a"
    assert payg_hits == 0, "低于量化门槛不代表套餐额度用尽，不应调用 PAYG"


# ------------------------------------------------------------------- thinking 回传

ECHO_HISTORY = [
    {"role": "user", "content": "what is the weather?"},
    # 这一轮**不是**兜底腿答的（会话中途换过渠道）：content 里只有 tool_use，
    # 没有 thinking 块。DeepSeek 的 `/anthropic` 端点直接 400。
    {"role": "assistant", "content": [
        {"type": "tool_use", "id": "toolu_1", "name": "weather", "input": {"city": "Paris"}},
    ]},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "sunny"},
    ]},
]


def _echo_body() -> dict:
    return {
        "model": "payg_only",
        "max_tokens": 64,
        "thinking": {"type": "enabled", "budget_tokens": 1024},
        "messages": ECHO_HISTORY,
    }


def test_thinking_echo_is_repaired_before_the_leg_rejects_it(tmp_path, farm):
    """现场（2026-10-29 journal）：切到 DeepSeek 兜底腿时，上一轮的 thinking 块
    不在这条腿上 ⇒ 400 invalid_request，整条链白跑。开了开关后网关出站前补齐，
    请求 200 —— 且证明**假上游真的会拒**（下面第二段关掉开关就是 400）。"""
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg", fail_mode="400_thinking_echo").port,
    }

    async def body():
        (tmp_path / "control").mkdir(exist_ok=True)
        on = Harness(tmp_path, ports, paid_backup_thinking_echo=True)
        off = Harness(tmp_path / "control", ports)
        try:
            repaired = await on.post(_echo_body())
            # 必须**当场**取：`last_body` 是最后一次请求的，下面控制组会覆盖它。
            sent = farm.mocks["payg"].stats()["last_body"]["messages"][1]["content"]
            verbatim = await off.post(_echo_body())
            return repaired, verbatim, sent
        finally:
            await on.aclose()
            await off.aclose()

    repaired, verbatim, sent = run(body())
    assert repaired.status_code == 200, repaired.text
    assert repaired.headers["x-gateway-provider"] == "paid_backup"
    assert sent[0]["type"] == "thinking", f"出站没补回传块：{sent}"
    assert sent[0]["thinking"] == "", "占位块不该伪造推理内容"
    # 对照：同一个假上游、同一条请求，没开开关时确实是 400 ——
    # 否则上面那段 200 证明不了任何事。
    assert verbatim.status_code == 400, verbatim.text
    # 且病因必须**原样**到客户端：只报 `paid_backup: invalid_request` 时，
    # 排障只能去翻 journal（本事故就是这样）。
    assert "passed back" in verbatim.text, verbatim.text
