"""Pure-memory regression for request-local failover rounds."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from orchestra import engine as engine_module
from orchestra.config import GatewayConfig
from orchestra.engine import EngineResult, Gateway, GatewayError, _Retryable
from orchestra.router.router import NoProviderAvailable
from orchestra.types import Decision


class _Control:
    def note_request(self, *args, **kwargs):
        return None

    def note_auth_failure(self, *args, **kwargs):
        return None


class _Router:
    def __init__(self, cfg, calls):
        self.cfg = cfg
        self.calls = calls
        self.errors = []

    def select(self, req):
        for spec, model in self.cfg.candidates(req.model_alias):
            if spec.id not in req.exclude:
                return Decision(spec, model.name, f"fake:{spec.id}")
        raise NoProviderAvailable(["fake: all candidates excluded"])

    def on_error(self, spec, error_class, retry_after_s=None):
        self.errors.append((spec.id, error_class))

    def transient_cooldowns(self, alias):
        return set()


def _gateway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider_ids=("p0", "p1", "p2"),
    *,
    max_attempts: int = 3,
):
    lines = ["providers:"]
    for pid in provider_ids:
        lines.extend(
            [
                f"  {pid}:",
                "    adapter: anthropic",
                "    base_url: http://unused",
                f"    api_key_env: TEST_KEY_{pid}",
                f"    cache_domain: test-{pid}",
                "    billing: plan",
                "    models:",
                "      test-model:",
                "        capabilities: []",
            ]
        )
    lines.extend(["model_aliases:", "  test:"])
    lines.extend(f"    - {pid}/test-model" for pid in provider_ids)
    path = tmp_path / "providers.yaml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    for pid in provider_ids:
        monkeypatch.setenv(f"TEST_KEY_{pid}", "test-key")
    cfg = GatewayConfig.load(path)
    gateway = Gateway(
        cfg, tmp_path / "ledger.db", max_attempts=max_attempts, retry_backoff_s=0
    )
    calls = []
    gateway.router = _Router(cfg, calls)
    gateway.control = _Control()
    return gateway, calls


def _body():
    return {
        "model": "test",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "hello"}],
    }


def _transient(pid: str) -> _Retryable:
    return _Retryable("temporary", engine_module.SERVER_ERROR, None, f"{pid} down", status=502)


def test_three_legs_each_fail_once_then_first_leg_recovers(tmp_path, monkeypatch):
    gateway, calls = _gateway(tmp_path, monkeypatch)
    outcomes = {"p0": [_transient("p0"), "ok"], "p1": [_transient("p1")], "p2": [_transient("p2")]}

    async def invoke(decision, protocol, body, req):
        calls.append(decision.provider.id)
        outcome = outcomes[decision.provider.id].pop(0)
        if outcome != "ok":
            raise outcome
        return EngineResult(status=200, body={"ok": True})

    gateway._invoke = invoke
    result = asyncio.run(gateway.handle("anthropic", _body()))

    assert result.status == 200
    assert calls == ["p0", "p1", "p2", "p0"]


def test_more_than_eight_legs_reaches_healthy_tail_without_restarting_prefix(tmp_path, monkeypatch):
    ids = tuple(f"p{i}" for i in range(9))
    gateway, calls = _gateway(tmp_path, monkeypatch, ids)
    gateway.retry_backoff_s = 0.2
    delays = []

    async def sleep(delay):
        delays.append(delay)

    async def invoke(decision, protocol, body, req):
        calls.append(decision.provider.id)
        if decision.provider.id != ids[-1]:
            raise _transient(decision.provider.id)
        return EngineResult(status=200, body={"ok": True})

    monkeypatch.setattr(engine_module.asyncio, "sleep", sleep)
    gateway._invoke = invoke
    result = asyncio.run(gateway.handle("anthropic", _body()))

    assert result.status == 200
    assert calls == list(ids)
    assert delays and max(delays) <= 1.6


def test_single_leg_transient_failure_gets_one_new_round(tmp_path, monkeypatch):
    gateway, calls = _gateway(tmp_path, monkeypatch, ("only",))
    outcomes = [_transient("only"), "ok"]

    async def invoke(decision, protocol, body, req):
        calls.append(decision.provider.id)
        outcome = outcomes.pop(0)
        if outcome != "ok":
            raise outcome
        return EngineResult(status=200, body={"ok": True})

    gateway._invoke = invoke
    result = asyncio.run(gateway.handle("anthropic", _body()))

    assert result.status == 200
    assert calls == ["only", "only"]


def test_explicit_single_attempt_budget_disables_rescue(tmp_path, monkeypatch):
    gateway, calls = _gateway(tmp_path, monkeypatch, ("only",), max_attempts=1)

    async def invoke(decision, protocol, body, req):
        calls.append(decision.provider.id)
        raise _transient(decision.provider.id)

    gateway._invoke = invoke
    with pytest.raises(GatewayError):
        asyncio.run(gateway.handle("anthropic", _body()))

    assert calls == ["only"]


@pytest.mark.parametrize("error_class,status", [
    (engine_module.AUTH, 401),
    (engine_module.QUOTA_EXHAUSTED, 429),
    (engine_module.CAPACITY_SHED, 429),
])
def test_permanent_failure_is_not_retried_in_later_round(tmp_path, monkeypatch, error_class, status):
    gateway, calls = _gateway(tmp_path, monkeypatch, ("blocked", "healthy"))
    outcomes = {
        "blocked": [_Retryable("not-this-request", error_class, None, "unavailable", status=status)],
        "healthy": [_transient("healthy"), "ok"],
    }

    async def invoke(decision, protocol, body, req):
        calls.append(decision.provider.id)
        outcome = outcomes[decision.provider.id].pop(0)
        if outcome != "ok":
            raise outcome
        return EngineResult(status=200, body={"ok": True})

    gateway._invoke = invoke
    result = asyncio.run(gateway.handle("anthropic", _body()))

    assert result.status == 200
    assert calls == ["blocked", "healthy", "healthy"]


def test_all_transient_failures_are_bounded(tmp_path, monkeypatch):
    gateway, calls = _gateway(tmp_path, monkeypatch, ("p0", "p1"))

    async def invoke(decision, protocol, body, req):
        calls.append(decision.provider.id)
        raise _transient(decision.provider.id)

    gateway._invoke = invoke
    started = time.monotonic()
    with pytest.raises(GatewayError) as caught:
        asyncio.run(gateway.handle("anthropic", _body()))
    elapsed = time.monotonic() - started

    assert caught.value.status == 502
    # One attempt per leg per round; initial round plus at most RESCUE_RETRIES rescue rounds.
    assert calls == ["p0", "p1"] * (engine_module.RESCUE_RETRIES + 1)
    # Exponential rescue backoff, 0.5s + 1.0s, rather than busy-loop collisions.
    expected_backoff = engine_module.RESCUE_BACKOFF_S * (2 ** engine_module.RESCUE_RETRIES - 1)
    assert elapsed >= expected_backoff * 0.8
