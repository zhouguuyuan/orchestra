"""Isolated checks for the staged smart-cc routing configuration."""
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from orchestra.config import GatewayConfig
from orchestra.providers.anthropic import AnthropicAdapter
from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import QuotaManager
from orchestra.router.affinity import AffinityStore
from orchestra.router.breaker import Breaker
from orchestra.router.router import Router
from orchestra.types import GatewayRequest


CANDIDATE = Path(__file__).resolve().parents[1] / "staging/providers.candidate.yaml"
TARGETS = [
    ("cliproxy_codex_anthropic", "gpt-6.1-sol"),
    ("antigravity_gemini", "gemini-3.8-flash-high"),
    ("antigravity_opus", "claude-opus-4-6-thinking"),
    ("deepseek_anthropic", "deepseek-flash"),
]


@pytest.fixture
def candidate(tmp_path):
    raw = yaml.safe_load(CANDIDATE.read_text())
    raw["settings"] = {}
    raw.pop("pool", None)
    path = tmp_path / "candidate.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False))
    return GatewayConfig.load(path)


def test_candidate_targets_and_independent_quota(candidate):
    candidates = candidate.candidates("smart-cc")
    assert [(p.id, m.name) for p, m in candidates] == TARGETS
    assert [p.tier for p, _ in candidates] == [1, 2, 3, 4]
    gemini = candidate.providers["antigravity_gemini"]
    opus = candidate.providers["antigravity_opus"]
    assert opus.cache_domain != gemini.cache_domain
    assert gemini.headers["x-gateway-session"] == "{session_id}"
    assert opus.headers["x-gateway-session"] == "{session_id}"
    assert list(opus.models) == ["claude-opus-4-6-thinking"]
    assert opus.usage.format == "cpa_antigravity"
    assert opus.usage.live_readout
    assert opus.billing == "plan"
    assert [(p.id, m.name) for p, m in candidate.candidates("opus-cc")] == [TARGETS[2]]
    assert candidates[-1][0].billing == "payg"
    assert candidates[-1][0].last_resort


@pytest.mark.parametrize("provider", ["antigravity_gemini", "antigravity_opus"])
@pytest.mark.parametrize("stream", [False, True])
def test_antigravity_session_header_is_sent(candidate, provider, stream):
    adapter = AnthropicAdapter(candidate.providers[provider], "test-key")
    call = adapter.prepare({"messages": []}, "model", stream, session_id="session-42")
    assert call.headers["x-gateway-session"] == "session-42"


@pytest.mark.parametrize("unavailable", range(4))
def test_routing_falls_through_each_tier(candidate, tmp_path, unavailable):
    # Replace external quota windows with deterministic local state; the real
    # candidate configuration is asserted separately above.
    candidate.providers = {
        pid: replace(spec, windows=(), usage=None)
        for pid, spec in candidate.providers.items()
    }
    ledger = Ledger(tmp_path / "ledger.db")
    quota = QuotaManager(ledger)
    for spec in candidate.providers.values():
        quota.register(spec)
    breaker = Breaker()
    for pid, _ in TARGETS[:unavailable]:
        breaker.open_for(pid, 60, now=1000)
    router = Router(candidate, quota, AffinityStore(), breaker)
    request = GatewayRequest(model_alias="smart-cc", session_id="new", protocol="anthropic")
    decision = router.select(request, now=1001)
    assert (decision.provider.id, decision.model) == TARGETS[unavailable]
