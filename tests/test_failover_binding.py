"""失败绑定不享有健康腿的驻留保护；全灭后自动重新择路。"""
from dataclasses import replace

import pytest

from orchestra.router.affinity import scope_key
from orchestra.router.router import NoProviderAvailable
from test_model_pools import provider, request
from test_recovery_schedule import ALIAS, START, build_schedule_router


@pytest.mark.parametrize("error_class", ["server_error", "timeout", "rate_limit", "auth", "quota_exhausted"])
def test_failed_tail_does_not_keep_dwell_after_full_outage(tmp_path, error_class):
    providers = [provider(pid) for pid in ("first", "second", "third")]
    _, router, ledger = build_schedule_router(
        tmp_path, providers, {ALIAS: [(p.id, "m") for p in providers]},
    )
    # 逐级失败至末腿；禁用只模拟全灭后的准入，错误才应使绑定失效。
    for index, spec in enumerate(providers):
        assert router.select(request(ALIAS), now=START + index).provider.id == spec.id
        router.on_error(spec, error_class, now=START + index)
        ledger.set_provider_disabled(spec.id, True)
    with pytest.raises(NoProviderAvailable):
        router.select(request(ALIAS), now=START + 3)

    # 前级与末级同时恢复；末级冷却也已结束，但远未满足两小时驻留。
    ledger.set_provider_disabled("first", False)
    ledger.set_provider_disabled("third", False)
    if error_class == "quota_exhausted":
        # 模拟官方额度/窗口恢复，而不是让路由越过真实额度封禁。
        now = START + 3603
    else:
        now = START + 601
    decision = router.select(request(ALIAS), now=now)
    assert decision.provider.id == "first"
    assert not decision.stuck_to_session
    assert "rebind-from:third" in decision.reason


def test_inflight_failure_invalidates_other_sessions_on_same_provider_only(tmp_path):
    first, second = provider("first"), provider("second")
    _, router, ledger = build_schedule_router(
        tmp_path, [first, second], {ALIAS: [("first", "m"), ("second", "m")]},
    )
    ledger.set_provider_disabled("first", True)
    router.select(request(ALIAS, "s1"), now=START)
    router.select(request(ALIAS, "s2"), now=START)
    ledger.set_provider_disabled("first", False)
    router.select(request(ALIAS, "healthy"), now=START)

    router.on_error(second, "server_error", now=START + 1)
    for session in ("s1", "s2"):
        decision = router.select(request(ALIAS, session), now=START + 2)
        assert decision.provider.id == "first"
        assert not decision.stuck_to_session
    assert router.select(request(ALIAS, "healthy"), now=START + 2).stuck_to_session


def test_repeated_request_exclusion_does_not_renew_failed_binding(tmp_path):
    first, second = provider("first"), provider("second")
    _, router, ledger = build_schedule_router(
        tmp_path, [first, second], {ALIAS: [("first", "m"), ("second", "m")]},
    )
    ledger.set_provider_disabled("first", True)
    router.select(request(ALIAS), now=START)
    router.on_error(second, "server_error", now=START + 1)
    # 其它请求在同腿成功不能把旧会话的失效绑定变回健康粘滞。
    router.on_success(second, 0.1)
    with pytest.raises(NoProviderAvailable):
        router.select(replace(request(ALIAS), exclude=frozenset({"second"})), now=START + 2)
    ledger.set_provider_disabled("first", False)
    decision = router.select(request(ALIAS), now=START + 3)
    assert decision.provider.id == "first"
    snapshot = router.affinity.snapshot(now=START + 3)
    assert snapshot[0]["routing_state"] == "preferred"


def test_failed_binding_is_visible_and_can_reuse_only_recovered_tail(tmp_path):
    first, second = provider("first"), provider("second")
    _, router, ledger = build_schedule_router(
        tmp_path, [first, second], {ALIAS: [("first", "m"), ("second", "m")]},
    )
    ledger.set_provider_disabled("first", True)
    router.select(request(ALIAS), now=START)
    router.on_error(second, "server_error", now=START + 1)
    assert router.affinity.snapshot(now=START + 2)[0]["routing_state"] == "reselect"
    decision = router.select(request(ALIAS), now=START + 2)
    assert decision.provider.id == "second"
    assert not decision.stuck_to_session
    binding = router.affinity.get(scope_key("s1", ALIAS), now=START + 2)
    assert binding.routing_state == "degraded"
    assert binding.bound_at == START + 2
    # 重新选择可用末腿之后，后续请求重新享有正常驻留。
    ledger.set_provider_disabled("first", False)
    assert router.select(request(ALIAS), now=START + 3).stuck_to_session


@pytest.mark.parametrize("error_class", ["invalid_request", "empty_text"])
def test_request_local_errors_preserve_other_sessions_sticky(tmp_path, error_class):
    first, second = provider("first"), provider("second")
    _, router, ledger = build_schedule_router(
        tmp_path, [first, second], {ALIAS: [("first", "m"), ("second", "m")]},
    )
    ledger.set_provider_disabled("first", True)
    router.select(request(ALIAS, "other"), now=START)
    router.on_error(second, error_class, now=START + 1)
    ledger.set_provider_disabled("first", False)
    decision = router.select(request(ALIAS, "other"), now=START + 2)
    assert decision.provider.id == "second"
    assert decision.stuck_to_session


@pytest.mark.parametrize("block", ["none", "disabled", "quota", "breaker"])
def test_failed_existing_session_can_retry_draining_tail_without_new_admission(tmp_path, block):
    first, second = provider("first"), provider("second")
    _, router, ledger = build_schedule_router(
        tmp_path, [first, second], {ALIAS: [("first", "m"), ("second", "m")]},
    )
    ledger.set_provider_disabled("first", True)
    router.select(request(ALIAS), now=START)
    ledger.record("second", 950, now=START)
    router.on_error(second, "server_error", now=START + 1)
    if block == "disabled":
        ledger.set_provider_disabled("second", True)
    elif block == "quota":
        ledger.record("second", 51, now=START + 1)
    elif block == "breaker":
        router.breaker.open_for("second", 600, now=START + 1)
    # 低于 10% 不接新会话，但原会话尚有额度；重选仍须遵守所有真实硬闸。
    if block == "none":
        decision = router.select(request(ALIAS), now=START + 2)
        assert decision.provider.id == "second"
        assert not decision.stuck_to_session
    else:
        with pytest.raises(NoProviderAvailable):
            router.select(request(ALIAS), now=START + 2)
    with pytest.raises(NoProviderAvailable):
        router.select(request(ALIAS, "new-session"), now=START + 2)


def test_non_ordered_tier_pool_also_restarts_after_tail_failure(tmp_path):
    first, second = provider("first", tier=1), provider("second", tier=2)
    alias = "tiered"
    _, router, ledger = build_schedule_router(
        tmp_path, [first, second], {alias: [("first", "m"), ("second", "m")]},
    )
    ledger.set_provider_disabled("first", True)
    assert router.select(request(alias), now=START).provider.id == "second"
    router.on_error(second, "server_error", now=START + 1)
    ledger.set_provider_disabled("first", False)
    decision = router.select(request(alias), now=START + 2)
    assert decision.provider.id == "first"
    assert not decision.stuck_to_session
