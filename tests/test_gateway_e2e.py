"""End-to-end: fake upstream processes through the complete real HTTP path.

Cover behavior exposed only by actual network requests:
  * Recognize/switch on both forms of 429.
  * Switch before first output; lock afterward.
  * Settle streaming usage.
  * Fully close quota reservations.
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


# --------------------------------------------------------------------------- Fixtures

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
    """`third_plan_port_key` Optionally add plan_c and insert it into the `smart` alias.

    Default None preserves configuration byte-for-byte from before this parameter, leaving existing tests unchanged;
    only the four-leg cases need a third plan.

    Two other parameters follow the same rule: `plan_a_expires_at` / `control_block` write nothing when omitted,
    while lifecycle cases set expiry/thresholds explicitly.
    """
    """Protocols must match: V1 is same-protocol passthrough; sending Anthropic input to an OpenAI
    channel is rejected by routing. Cross-protocol translation belongs to the explicit translation path."""

    def plan(pid: str, port_key: str, domain: str, *, expires_at: float | None = None,
             tier: int = 99, live_readout: bool = False) -> str:
        expires_line = f"\n    expires_at: {expires_at}" if expires_at is not None else ""
        # Legs declaring `usage:` use only official readings for that window’s admission; see
        # quota/manager._snapshot. E2E exercises upstream exhaustion while readings still report remaining quota,
        # the capacity-shedding criterion; `window_map` maps the observed percent to the 5h window.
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
  # Alias explicitly naming the backup leg, historically `cc` -> deepseek_anthropic: there is no
  # plan candidate, so selecting it is not fallback. Used only by the negative criterion case.
  payg_only:
    - paid_backup/claude-opus-4-6
  # Gemini-first / OpenCode Go Plan backup alias, only with the third-plan fixture.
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
    """Fresh ledger and app per test avoid cross-contamination."""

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


# --------------------------------------------------------------------------- Tests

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
            # Client sends an alias "smart"but headers must identify the actual model;
            # Empty names would hide which model was called during diagnosis, as a former regression did.
            assert r1.headers["x-gateway-model"] == "claude-opus-4-6"
            assert r2.headers["x-gateway-provider"] == "plan_a", "The same session must not switch providers"
            assert "sticky" in r2.headers["x-gateway-reason"]
            # A new session uses plan-select, not sticky;
            # it may choose less-loaded plan_b: distribute new sessions without moving old ones.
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
    """plan_a returns quota-exhausted 429 from its third request; switch to plan_b without returning."""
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
    assert seen[2] == "plan_b", f"Must switch after quota exhaustion; observed {seen}"
    assert seen[3] == "plan_b", "Confirmed exhausted plans must not be repeatedly retried"
    assert dash["plan_a"]["windows"][0]["source"] == "error_inference", (
        "429-derived quota state must identify its source, not impersonate precise official data"
    )


def test_all_plans_temporarily_down_does_not_fall_back_to_payg(tmp_path, farm):
    """Temporary plan upstream failure is not quota exhaustion and must not automatically spend PAYG cash."""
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
        f"Plan failure must not automatically switch to PAYG; observed {seen}"
    )
    assert farm.mocks["payg"].stats()["count"] == 0, "Plan failures must not consume PAYG"


def test_upstream_quota_exhaustion_allows_payg_fallback(tmp_path, farm):
    """PAYG is allowed only after explicit upstream exhaustion and every other plan is exhausted."""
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
    """Quota exhaustion wrapped in HTTP 400, as observed with Google/Antigravity, must still descend normally.

    Historical 2026-10-24 actual response body:
        400 {"error":{"type":"invalid_request_error",
             "message":"400 RESOURCE_EXHAUSTED: You have exhausted your capacity on
                        gemini-3. Quota will reset after 1h59m59s."}}
    Misclassifying it as nonretryable invalid_request returns 400 without trying later candidates.
    That HTTP 400 is the negative criterion: classification regression immediately fails this assertion.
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
    assert status == 200, f"Quota exhaustion was returned as a client error: {status} {text}"
    assert provider == "plan_b", (provider, text)
    assert farm.mocks["plan_a"].stats()["count"] == 1, "Preferred channel must actually be attempted once"
    assert farm.mocks["payg"].stats()["count"] == 0, "Do not use PAYG while a usable plan remains"


@pytest.mark.parametrize("stream", [False, True])
def test_capacity_shed_is_returned_as_429_not_400(tmp_path, farm, stream):
    """Remaining official quota plus upstream exhaustion means capacity shedding and client HTTP 429 for later retry.

    An upstream HTTP 400 wrapper does not mean malformed input; avoid immediate same-model collisions within one request,
    which would amplify transient capacity jitter into three failures. A new request retries after a one-second yield.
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
            # Explicitly refresh official readings here; production uses its background refresh loop.
            await h.gw.refresh_official_quota()
            r = await h.client.post(
                "/v1/messages", json={**anthropic_body("shed", stream=stream), "model": "plan_a_only"}
            )
            return (r.status_code, r.text, h.gw.router.breaker.health(),
                    r.headers.get("retry-after"))
        finally:
            await h.aclose()

    status, text, health, retry_after = run(body())
    assert status == 429, f"Capacity shedding must return retryable HTTP 429; observed {status}: {text[:300]}"
    assert retry_after == "5", f"Capacity shedding needs visible Retry-After to prevent immediate client retries: {retry_after!r}"
    assert farm.mocks["plan_a"].stats()["count"] == 1, "Do not retry a capacity-shed model within the same request"
    # This is not a lasting ban: yielding lasts seconds, then the same upstream becomes selectable again.
    st = health["plan_a"]
    assert st["state"] in ("open", "closed")
    if st["state"] == "open":
        assert st["reopen_in_s"] <= 5.5, st


def test_capacity_shed_without_readout_is_not_retried(tmp_path, farm):
    """Negative control: without live readings, upstream exhaustion is final and called only once.

    The distinction is call count: readings permit capacity-shedding/rescue classification; absent readings
    mean exhaustion, where retries only waste time (`_RESCUE_CLASSES` does not contain `quota_exhausted`).
    Both assert status, but the decisive criterion is upstream call count; both currently return 429
    (the layer incorrectly translating upstream 429 into 400 must be corrected; see `Engine._client_status`).
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a", fail_mode="400_resource_exhausted").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        h = Harness(tmp_path, ports)          # No live_readout.
        try:
            r = await h.client.post(
                "/v1/messages", json={**anthropic_body("shed2"), "model": "plan_a_only"}
            )
            return r.status_code, farm.mocks["plan_a"].stats()["count"]
        finally:
            await h.aclose()

    status, calls = run(body())
    assert status == 429, "Exhaustion must also return client HTTP 429; correct the upstream HTTP 400 wrapper"
    assert calls == 1, f"Do not rescue-retry quota exhaustion; actual calls: {calls} times)"


def test_transient_capacity_cooldown_is_rescued_not_reported_as_503(tmp_path, farm):
    """A new request arriving during the one-second capacity yield must wait/retry rather than falsely return 503.

    Reproduce the cross-request gap: a previous concurrent request just put both Gemini legs into `cooldown`,
    while the next request’s `tried` is empty; old logic searched only this request’s failures and found no
    transient target, returning 503. Recognize soft cooldown across requests without increasing permanent breaker failures.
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
    assert status == 200, f"Recover after short cooldown rather than incorrectly returning 503: {status} {text[:300]}"
    assert provider == "plan_a"


def test_plain_400_from_one_provider_fails_over_to_the_next(tmp_path, farm):
    """One provider returning 400 does not prove invalid client input; another provider may succeed.

    Historical 2026-10-24: the same client request returned DeepSeek 400 and
    Google 200. Old fatal-400 policy returned immediately without trying a healthy leg.
    The negative criterion is status: reverting policy immediately returns 400 here.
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
    assert status == 200, f"Provider 400 was incorrectly returned as client error: {status} {text}"
    assert provider == "plan_b", (provider, text)
    assert farm.mocks["plan_a"].stats()["count"] == 1
    assert farm.mocks["plan_b"].stats()["count"] == 1


def test_transient_total_outage_is_rescued_instead_of_503(tmp_path, farm):
    """A transient total-chain outage must receive bounded in-request rescue rather than immediate client 503.

    `NoProviderAvailable` This is the only path directly returning client 503; other paths have
    another fallback. Previously it raised immediately even when all legs merely fluctuated together. The client has only
    this Gateway base_url, so one 503 stalls its session.

    Status is the negative criterion: removing rescue returns 5xx. Also require plan_a twice and
    plan_b once: switching legs successfully is ordinary fallback, not rescue.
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
    assert status == 200, f"Transient failure incorrectly became 503: {status} {text}"
    # Rescue reselects through normal policy rather than blindly returning; any leg may recover.
    # Require that leg twice and the other once; switching once alone is not rescue.
    assert provider in ("plan_a", "plan_b"), (provider, text)
    other = "plan_b" if provider == "plan_a" else "plan_a"
    assert farm.mocks[provider].stats()["count"] == 2, (provider, text)
    assert farm.mocks[other].stats()["count"] == 1, (provider, text)


def test_rescue_is_bounded_when_the_whole_chain_is_really_down(tmp_path, farm):
    """Rescue must remain bounded: persistent total failure still fails rather than hanging on endless retries.

    Negative control for rescue success: proving recovery without its finite bound could create
    an endless loop harder to diagnose than HTTP 503.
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
    # Complete both rescue rounds rather than sharing a total-call budget that cuts the second round short.
    # Two legs times initial plus two rescue rounds = six calls: complete traversal with exact termination.
    assert calls == 6, f"Total failure must converge after three rounds; actual upstream calls: {calls} times"
    assert farm.mocks["payg"].stats()["count"] == 0


def test_thinking_only_answer_is_retried_on_the_same_provider(tmp_path, farm):
    """Small max_tokens yielding thinking only must retry with more budget on the same channel, not switch legs.

    Historical 2026-10-24: small client requests made every leg return thinking-only;
    each was incorrectly marked failed, cooling all four legs and producing sticky-session 503. `status=cooldown`.
    Negative criterion: the other healthy candidate leg must receive no calls; switching means the fix failed.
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
    assert farm.mocks["plan_a"].stats()["count"] == 2, "Did not retry with a larger budget on the same channel"
    assert farm.mocks["plan_b"].stats()["count"] == 0, "Calling another healthy leg means switching, not retrying"

    # Negative control: a normal channel receives only one call, proving retry is conditional.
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
    """Temporary HTTP 500 on all plan legs must not spend cash even with PAYG last in the chain."""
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
        f"Temporary plan failure must not reach PAYG: {status} {prov} {text}"
    )
    assert farm.mocks["payg"].stats()["count"] == 0, "PAYG must not be called"


def test_local_quota_blocks_admission_and_falls_to_payg(tmp_path, farm):
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }

    async def body():
        # Window limit 1 cannot accommodate any request estimate.
        h = Harness(tmp_path, ports, plan_limit=1.0)
        try:
            r = await h.post(anthropic_body("S1"))
            return r.status_code, r.headers.get("x-gateway-provider"), r.text
        finally:
            await h.aclose()

    status, prov, text = run(body())
    assert status == 200, text
    assert prov == "paid_backup", "Local ledger insufficiency should select the existing backup"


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
    assert ledger["charges"] >= 3, "Every successful call must leave a settlement"
    assert ledger["open_reservations"] == 0, "Successful paths must leave no reservations"
    # Three different sessions all use plan-select and may distribute toward the less-loaded plan.
    # Aggregate across plan providers rather than pinning one: only new sessions are distributed.
    per = {k: v for k, v in stats["by_provider"].items() if k in ("plan_a", "plan_b")}
    assert sum(v["requests"] for v in per.values()) == 3, f"All three calls must remain in the plan pool; observed {per}"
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
    assert ledger["open_reservations"] == 0, "Stream completion must settle reservations too"
    assert stats["by_provider"]["plan_a"]["requests"] == 1
    assert stats["by_provider"]["plan_a"]["output_tokens"] == 12, (
        "SSE usage must be parsed; otherwise streaming would go unaccounted"
    )


def test_stream_error_before_first_byte_retries_other_provider(tmp_path, farm):
    """Upstream 500 before first output must switch providers and retry rather than return the error immediately."""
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
    assert prov == "plan_b", f"Pre-first-output failure must allow switching; observed {prov}"


def test_openai_protocol_route_passthrough(tmp_path, farm):
    """/v1/chat/completions uses OpenAI-family adapters and settles usage correctly."""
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
    """Declared outbound headers must actually reach upstream; session ID must vary by session.

    Read headers received by the fake upstream, not Gateway-internal fields, which prove only
    calculation rather than transmission. OpenCode Go uses the header for session routing/cache;
    missing it causes upstream HTTP 400 despite passing internal checks.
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
            # Fake inbound Authorization must never reach upstream.
            await h.client.post("/v1/chat/completions", json=chat("turn-one"),
                                headers={"authorization": "Bearer agent-local-fake"})
            first = payg.stats()["last_headers"]
            # Second turn with unchanged first message retains session ID for upstream routing/cache.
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
        f"Session header must actually reach upstream; observed {first.get('x-opencode-session')!r}"
    )
    assert second["x-opencode-session"] == first["x-opencode-session"], (
        "Turns in one session require the same ID or every turn becomes a cache-missing new session"
    )
    assert other["x-opencode-session"] != first["x-opencode-session"], (
        "Different sessions need different IDs or upstream merges them all"
    )
    assert first["user-agent"].startswith("orchestra/"), (
        f"Static headers must reach upstream too; observed {first.get('user-agent')!r}"
    )
    assert first["authorization"] == "Bearer " + __import__("os").environ["MOCK_KEY_PAYG"], (
        "Upstream must receive Gateway credentials, never the client’s fake local key"
    )


def test_query_string_reaches_the_upstream(tmp_path, farm):
    """Inbound query strings must reach upstream unchanged; the client sends `?beta=true`.

    This suffix was formerly dropped silently: the adapter assembled only `base_url + path` and nothing read
    `request.url.query`. The symptom was missing beta capability rather than an explicit error.

    Assert the query received upstream, not Gateway intent.
    Check both presence and absence; presence alone would allow a hard-coded constant
    query to pass.
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        "plan_a": farm.start("plan_a").port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }
    names = ("plan_a", "plan_b", "payg")

    # Locate the actual recipient each time: equivalent plan_a/plan_b may alternate,
    # and reading plan_a.last_query after a request to plan_b mistakes old state
    # for a current reading. That previously printed `'beta=true'` as an apparent query-free request where
    # beta=true still reached upstream; actually that request never reached plan_a.
    def snapshot() -> dict[str, int]:
        return {n: farm.mocks[n].stats()["paths"]["anthropic"] for n in names}

    def landed(before: dict[str, int]) -> dict:
        hits = [(n, farm.mocks[n].stats()) for n in names
                if farm.mocks[n].stats()["paths"]["anthropic"] > before[n]]
        assert len(hits) == 1, f"Exactly one upstream must receive this request; observed {[n for n, _ in hits]}"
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
        f"Query did not reach upstream; observed {with_query['last_query']!r}"
    )
    assert without["last_query"] == "", (
        f"Without a query, upstream must receive an empty query; observed {without['last_query']!r}"
        "(hard-coded values or a bare '?' both fail here)"
    )


def test_anthropic_request_never_lands_on_openai_provider(tmp_path, farm):
    """Reject protocol mismatches during routing, not only at invocation.

    The smart alias includes an OpenAI plan channel gpt_plan without windows,
    so it stays quota-eligible. Excluding plan_a/plan_b makes a missing protocol filter observable.
    Assert per-protocol upstream hit counts, not response bodies;
    a wrong-protocol call can coincidentally return HTTP 200.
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
        "Anthropic input must never hit an OpenAI endpoint; that would mean broken protocol filtering"
    )
    assert stats["paths"]["anthropic"] == 0, "Temporary plan failures must not trigger PAYG"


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
    """`/v1/models` List aliases only: clients and local model discovery consume this list.

    Check both alias presence and upstream-name absence. Merely finding aliases
    would also pass if unusable upstream names leaked into the catalog, causing clients to request them and receive
    an error. `400 unknown model alias` A seemingly more complete but unusable list is worse than no list.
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
    assert ids == sorted(admin["aliases"]), ids      # Same catalog as /admin/models.
    upstream = {c["model"] for v in admin["aliases"].values() for c in v}
    assert upstream, "Fixture must contain upstream names or their absence assertion is vacuous"
    assert not (upstream & set(ids)), upstream & set(ids)


def test_antigravity_token_refresh_401_is_transient_not_auth_circuit_break(tmp_path, farm):
    """One Google OAuth token-refresh 401 must not open a 900s Gemini breaker.

    Historical 2026-10-28 proxy intermittently returned `Authentication failed. Make sure Antigravity is
    running with a valid token. `while later actual requests to the same model `/v1/messages` returned 200.
    Treating it as static API_KEY failure causes long AUTH cooldown and blocks a healthy backup behind sticky 503.
    Match that exact proxy error as SERVER_ERROR with at most 120s cooldown, then fail over to plan_b; ordinary
    `invalid api key` remains AUTH in the negative control below.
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
            h.gw.router._active_plan = "plan_a"  # Deterministically feed transient 401 to the target leg.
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
    """Two Gemini models may share one OAuth account and be capacity-shed simultaneously.

    Repeated client errors `capacity_shed | capacity_shed | ... | PAYG disabled` formerly failed because the
    `gemini-cc` alias lacked another healthy plan route. After both tier-2 legs are shed,
    descend to tier-3 OpenCode Go Plan and return 200 without PAYG.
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
    assert status == 200, f"When both Gemini models are shed, select Go Plan rather than return 429: {text[:300]}"
    assert provider == "plan_c"
    assert farm.mocks["plan_a"].stats()["count"] == 1
    assert farm.mocks["plan_b"].stats()["count"] == 1
    assert farm.mocks["plan_c"].stats()["count"] == 1
    assert farm.mocks["payg"].stats()["count"] == 0, "Never call PAYG while Go Plan is usable"


def test_deepseek_compatible_path_lowers_inline_tool_definition(tmp_path, farm):
    """DeepSeek 422 `unknown variant tool_definition, expected tool_reference` E2E repair.

    New inline-tools beta puts complete definitions in messages[].content
    `tool_addition.tool_definition`. The DeepSeek Anthropic-compatible parser accepts only
    `tool_reference` so lift representable custom definitions to top-level tools for that provider,
    replacing them with references at the same historical positions without losing schemas or leaking 422.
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
    """Missing credentials must skip to the next leg, not turn the aggregate chain into HTTP 500.

    Historical 2026-11-02 proxy.env `API_KEY` was written as `cdAPI_KEY` and after restart
    smart-cc raised on antigravity_gemini every time: `RuntimeError`, returning ASGI 500,
    without trying Opus/DeepSeek backups despite available quota.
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
        # Give plan_a tier 1 while other legs default to 99, ensuring it is actually first;
        # otherwise the test might never exercise it.
        h = Harness(tmp_path, ports, plan_a_tier=1)
        try:
            r = await h.post(anthropic_body("missing-key"))
            return r.status_code, r.headers.get("x-gateway-provider")
        finally:
            await h.aclose()

    status, provider = run(body())
    assert status == 200, "Skip missing-credential legs rather than returning 500"
    assert provider == "plan_b"
    assert farm.mocks["plan_a"].stats()["count"] == 0, "A missing-credential leg must send no requests"


def test_attempt_chain_is_visible_in_admin_health(tmp_path, farm):
    """Headers show only the final decision; /admin/health must expose the entire attempt chain.

    Otherwise runtime diagnosis of a 429-driven switch sees only
    the final provider, not earlier failed attempts.

    # Since 2026-10-25, authentication outranks transient errors: rescue can put plan_a HTTP 500
    # last, but selecting the last attempt would hide plan_b HTTP 401,
    # whose actual remedy is replacing credentials. The previous version failed this exact criterion.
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
    assert ("plan_a", "server_error") in chain, f"Failed attempts must remain observable; observed {chain}"
    assert ("plan_b", "auth") in chain, f"observed {chain}"
    assert all(provider != "paid_backup" for provider, _ in chain), (
        f"Temporary plan upstream errors must not call PAYG; observed {chain}"
    )


# --------------------------------------------------------------------------- Lifecycle

def drain(h: Harness, pid: str, *, used: float = 1000.0) -> None:
    """Set a plan’s 5h usage through the public official-precision injection point.

    Only 5h is needed: headroom is the minimum across windows, so 1000/1000
    makes channel headroom zero without changing 7d.
    """
    h.gw.quota.note_official(
        pid, "5h", limit=1000.0, used=used, reset_at=time.time() + 3600.0
    )


def test_draining_plan_takes_no_new_session_but_keeps_the_running_one(tmp_path, farm):
    """End-to-end dual admission: tight plans reject new sessions but retain running sessions.

    Quota -> lifecycle -> router must connect correctly; a missing link
    still admits new sessions to plan_a and loses cache;
    inverted wiring expels existing sessions.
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
            # Pin plan_a through the public affinity injection point, not coincidental initial selection.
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
    # Positive control: before tightening, this session really reaches plan_a via sticky.
    assert (p1, why1.startswith("sticky")) == ("plan_a", True), (p1, why1)
    assert s2 == 200 and p2 == "plan_a", f"Tight plan expelled an existing session: {p2}"
    assert s3 == 200 and p3 != "plan_a", f"Tight plan still accepted a new session: {p3}"
    assert plan_b_hits == 1, "New session must actually reach plan_b’s fake upstream"


def test_entering_payg_emits_a_critical_event(tmp_path, farm):
    """When all plans are exhausted, fallback selection must emit a CRITICAL event.

    PAYG does not block admission, so an alert must report actual cash fallback.
    History insertion is synchronous even when delivery is asynchronous; read it immediately after the request.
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
    assert len(payg) == 1, f"Entering fallback must emit exactly one event: {events}"
    assert payg[0]["level"] == "critical"
    # usable_plans=1, not 0: pool counts billing eligibility before protocol filtering.
    # The usable gpt_plan speaks OpenAI and cannot serve this request.
    # This proves pool capacity is not the same as the request-reachable set.
    d = payg[0]["detail"]
    assert (d["usable_plans"], d["total_plans"]) == (1, 3), d
    # Pool totals alone are insufficient: `usable_plans` is a pool reading, compatible with no plan
    # being reachable for this request: 1/3 may still fall back. Report every rejected leg’s reason,
    # rather than showing apparently available quota alongside unexplained paid usage.
    assert d["plan_rejections"], d
    assert any("plan_a" in s for s in d["plan_rejections"]), d["plan_rejections"]
    assert any("plan_b" in s for s in d["plan_rejections"]), d["plan_rejections"]


def _break_urls(monkeypatch, prefixes: list[str]) -> None:
    """Make matching `prefixes` outbound POSTs raise a raw SSL exception outside httpx.HTTPError."""
    real_post = httpx.AsyncClient.post

    async def fake_post(self, url, **kw):
        target = str(url)
        if any(target.startswith(p) for p in prefixes):
            raise ssl.SSLError(1, "[SSL: SSLV3_ALERT_BAD_RECORD_MAC] bad record mac")
        return await real_post(self, url, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)


def test_raw_transport_error_fails_over_instead_of_a_bare_500(tmp_path, farm, monkeypatch):
    """Upstream transport exceptions outside the httpx.HTTPError family must not become raw Gateway 500.

    Historical 2026-10-16 traceback: `ssl.SSLError: [SSL: SSLV3_ALERT_BAD_RECORD_MAC]`
    propagated from anyio TLS directly outside `client.post()` . `except httpx.HTTPError` Failing to catch
    it lets it cross `handle()` and reach FastAPI, returning a raw framework 500 with
    `Internal Server Error` rather than JSON, misreporting upstream failure as Gateway failure,
    while the client sees only a bodyless 5xx.

    Check both outcomes: healthy alternate returns 200; all-failed negative control returns JSON error.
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
        f"Failed leg must be replaced; observed {r.headers.get('x-gateway-provider')}"
    )


def test_every_transport_error_still_yields_a_json_error_body(tmp_path, farm, monkeypatch):
    """Negative control: raw SSL errors on every leg must return a JSON error body.

    Only the number of failed legs differs; without it, successful fallback and never reaching
    exception handling could look identical.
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
    payload = r.json()                      # Raw framework 500 fails here.
    assert payload["type"] == "error", payload
    assert payload["error"]["message"], "Error body must include a reason, not just a status code"


def test_payg_only_alias_does_not_report_a_fallback(tmp_path, farm):
    """Negative control: an alias with no plan candidates reaching payg must not report entering fallback.

    Historically this corresponds to the `cc` alias (`~/.claude/settings.json` the haiku role target), containing only
    `deepseek_anthropic` one leg that is also the router’s sole fallback tier, `reason` so the decision is still
    `payg-fallback`. Inferring fallback from reason alone generated a CRITICAL on every background call despite
    available plans 9/9, with 523 such events over 11 hours. Check whether this alias
    originally had any plan candidates.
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
    assert payg == [], f"An explicit payg alias is not fallback and must not emit CRITICAL: {payg}"
    # Positive control test_entering_payg_emits_a_critical_event uses the same payg leg with
    # plan candidates all exhausted, requiring exactly one event. Both controls establish the criterion;
    # the negative alone would pass even if note_request were deleted.


def test_payg_bound_session_goes_back_to_a_plan_once_it_recovers(tmp_path, farm):
    """PAYG fallback must not stick: move the same session back when plans recover.

    Historical 2026-10-16 local`/admin/health` readings showed a session reaching `deepseek_anthropic`
    and remaining there even after `cliproxy_codex_anthropic` recovered with headroom 0.83 and
    accepts_new_session=true while all new sessions selected CPA. Every existing-session request stayed PAYG;
    the sticky layer (`_pick` first layer) treated payg like plan with a six-hour TTL.
    Every remaining turn therefore incurred token-based cash charges.

    Assert the same session changes provider after recovery, not merely that new sessions reselect,
    and explicitly attribute that move (`rebind-from:` prefix records its cache-miss cost).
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
            # 1. Exhaust plan quota genuinely enough to permit one PAYG fallback.
            drain(h, "plan_a")
            drain(h, "plan_b")
            r1 = await h.post(anthropic_body("S1"))
            rebinds_after_r1 = h.gw.router.rebinds
            # 2. Recover plan quota; the same session’s next request must leave PAYG.
            for pid in ("plan_a", "plan_b"):
                h.gw.quota.note_official(
                    pid, "5h", limit=1000.0, used=0.0,
                    reset_at=time.time() + 3600.0,
                )
            # 3. Request again using that same session.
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
        f"Plan recovered; the fallback-bound session must return to plan; observed "
        f"{r2.headers['x-gateway-provider']}(reason={r2.headers['x-gateway-reason']})"
    )
    # Name the move explicitly: a full cache miss, not a free switch.
    assert r2.headers["x-gateway-reason"].startswith("rebind-from:paid_backup"), (
        r2.headers["x-gateway-reason"]
    )
    # Returning to plan is exactly one switch; r3 is sticky and must not count again.
    assert rebinds_after_r3 - rebinds_after_r1 == 1, (
        f"Returning to plan must count as one channel switch; observed {rebinds_after_r3 - rebinds_after_r1}"
    )
    # 4. Stay sticky after returning; nonsticky fallback does not mean affinity disappears.
    assert r3.headers["x-gateway-provider"] == r2.headers["x-gateway-provider"], (
        r3.headers["x-gateway-provider"], r2.headers["x-gateway-provider"],
    )
    assert r3.headers["x-gateway-reason"].startswith("sticky:"), (
        r3.headers["x-gateway-reason"]
    )


def test_ordered_plan_session_recovers_to_preferred_over_http(tmp_path, farm):
    """Same-session actual fake-upstream path: preferred failure -> plan backup -> preferred recovery; no production quota changes."""
    for mock in farm.mocks.values():
        mock.reset()
    ports = {pid: farm.start(pid).port for pid in ("plan_a", "plan_b", "payg")}

    async def body():
        from orchestra.config import AliasSpec

        # Set both recovery timers to zero to isolate HTTP failure/recovery/failback behavior.
        # Fake-clock dwell/check-interval boundaries belong to test_recovery_schedule.py.
        h = Harness(tmp_path, ports, control_block=DWELL_OFF + "  recovery_check_interval_s: 0\n")
        h.cfg.aliases["agentos-superior"] = AliasSpec(
            "agentos-superior",
            (("plan_a", "claude-opus-4-6"), ("plan_b", "claude-opus-4-6")),
        )
        payload = dict(anthropic_body("ordered-recovery"), model="agentos-superior")
        try:
            # First actual 5xx reaches the lower tier; second remains disabled without repeated rebinding.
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
    """Expiry during an in-flight request must not cancel it; reject only new sessions.

    Expiry is admission, not cancellation. A background state transition must not
    cut an already-sent request into random 5xx. Check both:
    1. Admitted sticky request returns 200 from the same plan, which was valid at admission.
    2. At response time it is EXPIRED and rejects new sessions, proving the gate actually evaluated.
    """
    for m in farm.mocks.values():
        m.reset()
    ports = {
        # Fake upstream delays 2.5s; advance routing time only after arrival, independent of fixture-build duration.
        "plan_a": farm.start("plan_a", delay=2.5).port,
        "plan_b": farm.start("plan_b").port,
        "payg": farm.start("payg").port,
    }
    from types import SimpleNamespace
    from orchestra.router import router as router_module

    expires_at = time.time() + 60
    clock = [expires_at - 1]
    # Control only routing time, not HTTP processes/timeouts or other modules’ actual clocks.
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
            assert not request.done(), "Expiry must occur while the request is in flight"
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
    assert reason.startswith("sticky"), f"Valid at admission, so it must use sticky: {reason}"
    assert finished > expires_at, "Not expired at response time; the intended boundary was not exercised"
    assert (s2, p2) == (200, "plan_b"), f"Expired plan still accepted a new session: {p2}"
    assert hits == 1, f"In-flight requests must not retry; plan_a fake upstream called {hits} times)"


# --------------------------------------------------------------------------- Quota-block scheduling

# Quantum 0.1 = 5h full quota / largest full window, 1000/10000; one complete block equals a 5h quota.
# Same shape as Go’s 5h20% / week50% / month100%, using the 5h block as the unit.
# Quantized scheduling defaults off, control.activation_quantum=0, so every case outside this section
# still uses unchanged score-based selection.
QBLOCK = "\ncontrol:\n  activation_quantum: 0.1\n  fragment_floor: 0.5\n"
#: Disable minimum degraded dwell to test failback within one case; production default is 300s.
DWELL_OFF = "\ncontrol:\n  recovery_min_dwell_s: 0\n"


def test_quantized_sticky_failover_raises_the_bar_for_switching(tmp_path, farm):
    """Quantized Sticky Failover E2E: keep a runnable provider; switches require a whole quota block.

    All three phases are required, or this only tests arbitrary selection:
      1. Cold selection chooses plan_a with block accounting in its reason.
      2. plan_a has half a block left but remains runnable; new sessions still select it and plan_b receives no requests.
         This is stickiness > rather than load balancing, and the point where old behavior differs.
      3. Switch to plan_b only after plan_a becomes unusable, and require a full block there.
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
            drain(h, "plan_a", used=500.0)          # Half the 5h quota remains: no whole blocks, but still runnable.
            r2 = await h.post(anthropic_body("S2"))  # New session.
            b_hits_while_a_alive = farm.mocks["plan_b"].stats()["count"]
            drain(h, "plan_a", used=1000.0)         # 5h quota exhausted.
            r3 = await h.post(anthropic_body("S3"))
            return (r1.headers.get("x-gateway-provider"), r1.headers.get("x-gateway-reason"),
                    r2.headers.get("x-gateway-provider"), r2.headers.get("x-gateway-reason"),
                    b_hits_while_a_alive,
                    r3.status_code, r3.headers.get("x-gateway-provider"),
                    r3.headers.get("x-gateway-reason"))
        finally:
            await h.aclose()

    p1, why1, p2, why2, b_hits, s3, p3, why3 = run(body())
    # 1. Cold path: one 5h block equals 0.1 normalized units; weekly capacity permits ten blocks.
    assert (p1, why1) == ("plan_a", "plan-activate blocks=1 future=10 cap=0.1000"), (p1, why1)
    # 2. Half-block state: pointer hit instead of block-accounting selection; plan_b receives no calls.
    assert (p2, why2) == ("plan_a", "plan-sticky-active"), (p2, why2)
    assert b_hits == 0, "Moved a new session away despite the current upstream accepting it"
    # 3. Switch only now.
    assert s3 == 200 and p3 == "plan_b", (s3, p3)
    assert why3.startswith("plan-activate"), why3


def test_a_fragment_that_can_fill_half_a_block_is_still_used(tmp_path, farm):
    """When no whole block remains, use half-block fragments in emergency mode rather than jumping to paid."""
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
            drain(h, "plan_a", used=500.0)          # cap 0.05 equals threshold 0.5*0.1.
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
    """Fragments too small for a cold cache are not exhausted quota and must not authorize PAYG."""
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
    assert plan_hits == 0, "All fragments are below threshold, yet plan_a was called"
    assert payg_hits == 0, "Below quantum threshold does not mean plan exhaustion and must not call PAYG"


# ------------------------------------------------------------------- Thinking replay

ECHO_HISTORY = [
    {"role": "user", "content": "what is the weather?"},
    # This turn did not come from the backup leg after a mid-session switch: content has only tool_use,
    # without thinking. DeepSeek’s `/anthropic` endpoint returns HTTP 400 directly.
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
    """Historical 2026-10-29 journal: switching to DeepSeek backup left the preceding thinking block
    on another leg, causing 400 invalid_request. Enabling the option restores the block before outbound transmission,
    returning 200; the second section disables it and proves the fake upstream actually rejects the request."""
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
            # Capture immediately: `last_body` belongs to the latest request and will be overwritten by the control below.
            sent = farm.mocks["payg"].stats()["last_body"]["messages"][1]["content"]
            verbatim = await off.post(_echo_body())
            return repaired, verbatim, sent
        finally:
            await on.aclose()
            await off.aclose()

    repaired, verbatim, sent = run(body())
    assert repaired.status_code == 200, repaired.text
    assert repaired.headers["x-gateway-provider"] == "paid_backup"
    assert sent[0]["type"] == "thinking", f"Missing outbound replay block: {sent}"
    assert sent[0]["thinking"] == "", "Placeholder must not fabricate reasoning text"
    # Control: same fake upstream/request without the option actually returns 400;
    # otherwise the preceding 200 proves nothing.
    assert verbatim.status_code == 400, verbatim.text
    # Preserve the original cause to the client; reporting only `paid_backup: invalid_request` means
    # diagnosis requires journal access, as in the original incident.
    assert "passed back" in verbatim.text, verbatim.text
