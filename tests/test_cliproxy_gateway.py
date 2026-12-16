"""CPA cliproxy consumer-path tests.

Consume only previously verified modules:
  · `quota.cliproxy.fetch_antigravity_usage` actual HTTP shapes, including auth_index/project;
  · `CpaAccountAffinity` account selection, short cooldown and long-cache reprobe semantics;
  * Existing `Gateway` / `GatewayConfig`without duplicating the Gateway.

Use only `httpx.MockTransport` with fake management keys/credential filenames and temporary ledgers,
never production/candidate YAML or real services.
"""
from __future__ import annotations

import asyncio
import json
import time
from collections import deque

import httpx
import pytest
import yaml

import orchestra.cliproxy_affinity as cliproxy_affinity
import orchestra.engine as engine
from orchestra.cliproxy_affinity import AccountState, CpaAccountAffinity
from orchestra.config import GatewayConfig
from orchestra.engine import Gateway
from orchestra.providers.anthropic import AnthropicAdapter
from orchestra.quota.cliproxy import API_CALL_PATH, CREDENTIALS_PATH
from orchestra.router.affinity import scope_key

MANAGEMENT_KEY = "fake-management-token"
INFERENCE_KEY = "fake-inference-key"


# --------------------------------------------------------------------------- Configuration fixtures

def _provider(pid: str, model: str, accounts: dict[str, str], **overrides) -> dict:
    spec = {
        "adapter": "anthropic",
        "base_url": "http://cpa.test",
        "api_key_env": "FAKE_INFERENCE_KEY",
        "cache_domain": f"cpa-{pid}",
        "billing": "plan",
        "tier": 1,
        "windows": [
            {"name": "5h", "seconds": 18000, "limit": 100.0, "mode": "rolling"},
        ],
        "usage": {
            "format": "cpa_antigravity",
            "auth_env": "FAKE_MANAGEMENT_KEY",
            "window_map": {"quota": "5h"},
        },
        "cliproxy": {"group": "google", "accounts": dict(accounts)},
        "models": {model: {}},
    }
    spec.update(overrides)
    return spec


def _load_cfg(tmp_path, providers: dict, aliases: dict) -> GatewayConfig:
    path = tmp_path / "providers.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "providers": providers,
                "model_aliases": aliases,
                "settings": {"trust_env": False},
            }
        ),
        encoding="utf-8",
    )
    return GatewayConfig.load(path)


def _accounts() -> dict[str, str]:
    return {"alpha": "alpha.json", "beta": "beta.json"}


def _single(tmp_path, model: str = "gemini-3", accounts=None, **overrides):
    accounts = accounts or _accounts()
    providers = {"cpa": _provider("cpa", model, accounts, **overrides)}
    cfg = _load_cfg(tmp_path, providers, {"smart": [f"cpa/{model}"]})
    return cfg, accounts


# --------------------------------------------------------------------------- Fake CPA

def _sse_body() -> bytes:
    return (
        b'event: message_start\n'
        b'data: {"type":"message_start","message":{"usage":{"input_tokens":2}}}\n\n'
        b'event: content_block_delta\n'
        b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"hi"}}\n\n'
        b'event: message_delta\n'
        b'data: {"type":"message_delta","usage":{"output_tokens":1}}\n\n'
        b'event: message_stop\n'
        b'data: {"type":"message_stop"}\n\n'
    )


class _FailAfterFirstByte(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield (
            b'event: message_start\n'
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":2}}}\n\n'
        )
        raise httpx.ReadError("mid-stream broken")


class FakeCpa:
    """In-process fake CPA: management credentials, api-call and inference endpoints."""

    def __init__(
        self,
        accounts: dict[str, str],
        model_fractions: dict[str, dict[str, float]],
        *,
        credentials: dict[str, dict] | None = None,
    ) -> None:
        self.accounts = accounts
        self.model_fractions = model_fractions
        self.credentials = credentials or {
            prefix: {"auth_index": 10 + i, "project_id": f"proj-{prefix}"}
            for i, prefix in enumerate(accounts)
        }
        self.credential_requests: list[str | None] = []
        self.api_calls: list[dict] = []
        self.inference_calls: list[dict] = []
        self.behaviors: dict[str, deque] = {p: deque() for p in accounts}
        # Legacy providers without cliproxy have no account prefix in wire models;
        # queue their actions separately rather than borrowing alpha/beta model queues.
        self.legacy_actions: deque = deque()

    def push(self, prefix: str, *actions) -> None:
        self.behaviors[prefix].extend(actions)

    def push_legacy(self, *actions) -> None:
        self.legacy_actions.extend(actions)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == CREDENTIALS_PATH:
            self.credential_requests.append(request.headers.get("authorization"))
            files = []
            for prefix, filename in self.accounts.items():
                meta = self.credentials[prefix]
                entry = {
                    "name": filename,
                    "id": filename,
                    "provider": "antigravity",
                    "auth_index": meta["auth_index"],
                    "project_id": meta["project_id"],
                }
                if meta.get("disabled"):
                    entry["disabled"] = True
                files.append(entry)
            return httpx.Response(200, json={"files": files})

        if request.method == "POST" and path == API_CALL_PATH:
            payload = json.loads(request.content.decode("utf-8"))
            data = json.loads(payload.get("data") or "{}")
            self.api_calls.append(
                {
                    "auth_index": payload.get("auth_index"),
                    "project": data.get("project"),
                }
            )
            models = {
                model: {
                    "quotaInfo": {
                        "remainingFraction": max(fractions.values()),
                        "resetTime": "2026-11-06T12:00:00Z",
                    }
                }
                for model, fractions in self.model_fractions.items()
            }
            return httpx.Response(
                200, json={"status_code": 200, "body": {"models": models}}
            )

        if request.method == "POST" and path == "/v1/messages":
            body = json.loads(request.content.decode("utf-8"))
            wire_model = str(body.get("model") or "")
            if "/" in wire_model:
                # Prefixed CPA paths remain strict: prefix must identify a declared account,
                # otherwise KeyError detects a wire model missing its actual account prefix.
                prefix: str | None = wire_model.split("/", 1)[0]
                queue = self.behaviors[prefix]
                action = queue.popleft() if queue else "ok"
            else:
                # Legacy wire models are public names without prefixes and have no attributable account.
                prefix = None
                action = self.legacy_actions.popleft() if self.legacy_actions else "ok"
            self.inference_calls.append(
                {"prefix": prefix, "model": wire_model, "stream": body.get("stream")}
            )
            return self._act(action)

        return httpx.Response(404, text=f"unexpected {request.method} {path}")

    def _act(self, action) -> httpx.Response:
        if isinstance(action, httpx.Response):
            return action
        if action == "ok":
            return httpx.Response(
                200,
                json={
                    "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 3, "output_tokens": 2},
                },
            )
        if action == "sse":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse_body(),
            )
        if action == "sse_midfail":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_FailAfterFirstByte(),
            )
        kind, status, headers = action
        assert kind == "status"
        if status == 429:
            body = {"error": {"type": "rate_limit_error", "message": "slow down"}}
        elif status in (401, 403):
            body = {"error": {"type": "authentication_error", "message": "bad auth"}}
        else:
            body = {"error": {"type": "server_error", "message": "boom"}}
        return httpx.Response(status, headers=headers, json=body)


def _gateway(cfg: GatewayConfig, tmp_path, handler, **kwargs):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Gateway(cfg, tmp_path / "ledger.db", client=client, **kwargs), client


def _body(session: str = "s1", stream: bool = False) -> dict:
    return {
        "model": "smart",
        "max_tokens": 16,
        "stream": stream,
        "messages": [{"role": "user", "content": "hello"}],
    }


# --------------------------------------------------------------------------- Collection/config consumption

def test_cpa_collector_consumes_auth_index_project_and_notes_per_model(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)

    accounts = _accounts()
    fake = FakeCpa(
        accounts,
        {
            "gemini-3": {"alpha": 0.8, "beta": 0.2},
            "claude-opus": {"alpha": 0.4, "beta": 0.9},
        },
        credentials={
            "alpha": {"auth_index": 11, "project_id": "proj-a"},
            "beta": {"auth_index": 22, "project_id": "proj-b"},
        },
    )
    providers = {
        "gem": _provider("gem", "gemini-3", accounts),
        "opus": _provider("opus", "claude-opus", accounts),
    }
    cfg = _load_cfg(
        tmp_path,
        providers,
        {"smart": ["gem/gemini-3", "opus/claude-opus"]},
    )
    now = 1_800_000_000.0

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake)
        try:
            out = await gw.refresh_official_quota(now=now)
            gem = gw.quota.snapshots(cfg.providers["gem"], now=now)[0]
            opus = gw.quota.snapshots(cfg.providers["opus"], now=now)[0]
            assert gem.official_percent == pytest.approx(20.0)   # 0.8 remaining
            assert opus.official_percent == pytest.approx(10.0)  # 0.9 remaining
            assert gem.fetched_at == pytest.approx(now)
            assert set(out) == {"gem", "opus"}
            assert all(v.startswith("ok(") for v in out.values())
            # Persist separately per (group, model), without mixing.
            assert gw._cpa_reads[("google", "gemini-3")].windows["quota"].headroom == pytest.approx(0.8)
            assert gw._cpa_reads[("google", "claude-opus")].windows["quota"].headroom == pytest.approx(0.9)
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())
    assert fake.credential_requests == [
        f"Bearer {MANAGEMENT_KEY}",
        f"Bearer {MANAGEMENT_KEY}",
    ]
    # auth_index/project from credentials responses must reach actual api-call requests.
    assert {(c["auth_index"], c["project"]) for c in fake.api_calls} == {
        (11, "proj-a"),
        (22, "proj-b"),
    }
    # Query two accounts per provider.
    assert len(fake.api_calls) == 4


def test_wire_model_carries_prefix_but_public_model_does_not(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, accounts = _single(tmp_path)
    fake = FakeCpa(accounts, {"gemini-3": {"alpha": 1.0, "beta": 0.1}})

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake)
        try:
            await gw.refresh_official_quota(now=time.time())
            result = await gw.handle(
                "anthropic", _body("s-wire"), {"x-session-id": "s-wire"}
            )
            assert result.status == 200
            assert result.model == "gemini-3"
            assert result.provider_id == "cpa"
            assert gw.records[-1].model == "gemini-3"
            assert gw.records[-1].reason
            assert gw.ledger.stats() == {"charges": 1, "open_reservations": 0}
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())
    assert [c["model"] for c in fake.inference_calls] == ["alpha/gemini-3"]


def test_reopening_gateway_keeps_session_prefix(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, accounts = _single(tmp_path)

    async def run():
        first_fake = FakeCpa(accounts, {"gemini-3": {"alpha": 1.0, "beta": 0.1}})
        gw1, client1 = _gateway(cfg, tmp_path, first_fake)
        try:
            await gw1.refresh_official_quota(now=time.time())
            await gw1.handle("anthropic", _body("s-sticky"), {"x-session-id": "s-sticky"})
        finally:
            await gw1.aclose()
            await client1.aclose()

        # After reopening, alpha has less quota and beta more; affinity must still retain alpha.
        second_fake = FakeCpa(accounts, {"gemini-3": {"alpha": 0.1, "beta": 1.0}})
        gw2, client2 = _gateway(cfg, tmp_path, second_fake)
        try:
            await gw2.refresh_official_quota(now=time.time())
            await gw2.handle("anthropic", _body("s-sticky"), {"x-session-id": "s-sticky"})
        finally:
            await gw2.aclose()
            await client2.aclose()

        assert [c["prefix"] for c in first_fake.inference_calls] == ["alpha"]
        assert [c["prefix"] for c in second_fake.inference_calls] == ["alpha"]

    asyncio.run(run())
    assert (tmp_path / ".cpa-affinity.sqlite3").is_file()


# --------------------------------------------------------------------------- Account failure/cooldown

@pytest.mark.parametrize(
    ("status", "headers"),
    [
        (401, {}),
        (429, {"retry-after": "300"}),  # >120s means long cooldown; an actual failure must switch accounts
    ],
)
def test_first_account_auth_or_long_rate_limit_switches_account_not_payg(
    tmp_path, monkeypatch, status, headers
):
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, accounts = _single(tmp_path)
    fake = FakeCpa(accounts, {"gemini-3": {"alpha": 1.0, "beta": 0.5}})
    fake.push("alpha", ("status", status, headers))

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake)
        try:
            await gw.refresh_official_quota(now=time.time())
            result = await gw.handle(
                "anthropic", _body("s-fail"), {"x-session-id": "s-fail"}
            )
            assert result.status == 200
            assert result.provider_id == "cpa"  # Switch accounts within the same provider.
            assert gw.ledger.stats() == {"charges": 1, "open_reservations": 0}
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())
    assert [c["prefix"] for c in fake.inference_calls] == ["alpha", "beta"]


def test_short_cooldown_waits_on_same_binding(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, accounts = _single(tmp_path)
    fake = FakeCpa(accounts, {"gemini-3": {"alpha": 1.0, "beta": 0.5}})

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake)
        try:
            await gw.refresh_official_quota(now=time.time())
            await gw.handle("anthropic", _body("s-short"), {"x-session-id": "s-short"})
            assert [c["prefix"] for c in fake.inference_calls] == ["alpha"]

            # 0.05s <= 120s: affinity returns wait_s and must not move the binding to beta.
            fake.push("alpha", ("status", 429, {"retry-after": "0.05"}))
            result = await gw.handle(
                "anthropic", _body("s-short"), {"x-session-id": "s-short"}
            )
            assert result.status == 200
            assert gw.ledger.stats() == {"charges": 2, "open_reservations": 0}
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())
    assert [c["prefix"] for c in fake.inference_calls] == ["alpha", "alpha", "alpha"]


def test_long_cached_cooldown_skips_bound_account_without_probe(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, accounts = _single(tmp_path)
    fake = FakeCpa(accounts, {"gemini-3": {"alpha": 1.0, "beta": 1.0}})
    fake.push("alpha", ("status", 401, {}))

    affinity = CpaAccountAffinity(tmp_path / "injected-affinity.sqlite3")
    # Prebind sess-long to alpha with a cached cooldown >of 120s.
    choice = affinity.select(
        scope_key("sess-long", "smart"), "google", "gemini-3",
        {
            "alpha": AccountState(remaining_fraction=1.0),
            "beta": AccountState(remaining_fraction=0.0),
        },
    )
    assert choice.prefix == "alpha"
    affinity.note_failure("google", "alpha", "gemini-3", "rate_limit", retry_after_s=3600)

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake, cpa_affinity=affinity)
        try:
            # Do not reprobe the old binding during its valid cooldown; choose healthy beta directly.
            result = await gw.handle(
                "anthropic", _body("sess-long"), {"x-session-id": "sess-long"}
            )
            assert result.status == 200
            assert gw.ledger.stats() == {"charges": 1, "open_reservations": 0}
        finally:
            await gw.aclose()       # Gateway does not own injected objects.
            await client.aclose()

    try:
        asyncio.run(run())
    finally:
        affinity.close()
    assert [c["prefix"] for c in fake.inference_calls] == ["beta"]


# --------------------------------------------------------------------------- Cooldown longer than channel timeout

def _payg_backup() -> dict:
    return {
        "adapter": "anthropic",
        "base_url": "http://backup.test",
        "api_key_env": "FAKE_INFERENCE_KEY",
        "cache_domain": "backup",
        "billing": "payg",
        "last_resort": True,
        "tier": 9,
        "windows": [],
        "models": {"backup-model": {}},
    }


def test_account_cooldown_beyond_channel_timeout_fails_over_to_next_leg(tmp_path, monkeypatch):
    """An upstream recovering in 5.6 days must not impose a pointless wait on every request.

    Historical 2026-11-09 antigravity_opus subscription quota reset was 134h52m14s. CPA
    stored a 482711s account cooldown, immediately causing cpa_wait_timeout on each selection before
    rescue removed it from tried and collided again. Correct behavior marks this plan leg unavailable within the request,
    without rescue retry, then descends through existing paid admission after plan exhaustion.
    """
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    now = time.time()
    accounts = _accounts()
    fake = FakeCpa(accounts, {"gemini-3": {"alpha": 1.0, "beta": 1.0}})
    providers = {
        "cpa": _provider("cpa", "gemini-3", accounts, timeout_s=5),
        "backup": _payg_backup(),
    }
    cfg = _load_cfg(
        tmp_path, providers, {"smart": ["cpa/gemini-3", "backup/backup-model"]}
    )
    affinity = CpaAccountAffinity(tmp_path / "injected-affinity.sqlite3")
    for prefix in accounts:
        affinity.note_failure(
            "google", prefix, "gemini-3", "quota_exhausted", 482711.4, now=now
        )

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake, cpa_affinity=affinity)
        try:
            await gw.refresh_official_quota(now=now)
            result = await gw.handle(
                "anthropic", _body("s-cooldown"), {"x-session-id": "s-cooldown"}
            )
            assert result.status == 200
            assert result.provider_id == "backup", result.decision_reason
        finally:
            await gw.aclose()
            await client.aclose()

    try:
        asyncio.run(run())
    finally:
        affinity.close()
    # No CPA account call occurs: switch directly rather than failing once before switching.
    # None entries belong to the paid backup’s unprefixed calls, not CPA accounts.
    assert [c["prefix"] for c in fake.inference_calls] == [None]


@pytest.mark.parametrize("retry_after", [None, "482711"])
@pytest.mark.parametrize("status,message,error_class,default_duration", [
    (429, "Individual quota reached", "quota_exhausted", 3600.0),
    (404, "Model is unavailable", "model_unavailable", 3600.0),
    (401, "Bad credentials", "auth", 86400.0),
    (403, "Country, region, or territory not supported", "region_blocked", 86400.0),
])
def test_cpa_resolved_model_cooldown_cap_preserves_auth_and_region(
    tmp_path, monkeypatch, retry_after, status, message, error_class, default_duration,
):
    """Actual HTTP consumption: cap default/long-header model cooldown, retain security cooldown and rotate normally."""
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, accounts = _single(tmp_path, timeout_s=180)
    fake = FakeCpa(accounts, {"gemini-3": {"alpha": 1.0, "beta": 1.0}})
    fake.push("alpha", httpx.Response(status,
        headers={"retry-after": retry_after} if retry_after else {},
        json={"error": {"message": message}}))
    affinity = CpaAccountAffinity(tmp_path / "injected-affinity.sqlite3")
    recorded = []
    real_note_failure = affinity.note_failure

    def spy(*args, **kwargs):
        before = time.time()
        until = real_note_failure(*args, **kwargs)
        recorded.append((args, kwargs, until - before))
        return until

    affinity.note_failure = spy

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake, cpa_affinity=affinity)
        try:
            await gw.refresh_official_quota(now=time.time())
            result = await _diagnostic_http(gw, cfg, tmp_path, monkeypatch,
                                          "anthropic", _body("s-cap"))
            assert result.status_code == 200, result.text
            assert gw.ledger.stats() == {"charges": 1, "open_reservations": 0}
        finally:
            await gw.aclose()
            await client.aclose()

    try:
        asyncio.run(run())
        assert [c["prefix"] for c in fake.inference_calls] == ["alpha", "beta"]
        assert len(recorded) == 1
        args, kwargs, duration = recorded[0]
        assert args[3] == error_class
        # Missing Retry-After must remain None, never a fabricated upstream header.
        if retry_after is None:
            assert args[4] is None
        else:
            assert args[4] == pytest.approx(float(retry_after), rel=0, abs=0.1)
        # Request deadlines must not shorten actual account isolation.
        assert kwargs.get("max_cooldown_s") is None
        expected = float(retry_after) if retry_after else default_duration
        assert duration == pytest.approx(expected, abs=0.1)
        key = ("google", "alpha", None if error_class == "auth" else "gemini-3")
        assert affinity._cooldowns[key] > time.time()
    finally:
        affinity.close()


# --------------------------------------------------------------------------- Public local-cooldown diagnostics

async def _diagnostic_http(gw, cfg, tmp_path, monkeypatch, protocol, body):
    """In-process ASGI only: no lifespan/collector threads or network connections."""
    from orchestra.app import create_app

    monkeypatch.setattr("orchestra.app.Gateway", lambda *args, **kwargs: gw)
    app = create_app(cfg, tmp_path / "unused.db", tmp_path / "candidate.yaml")
    path = "/v1/messages" if protocol == "anthropic" else "/v1/chat/completions"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway.test",
    ) as client:
        return await client.post(
            path, json=body,
            headers={
                "x-session-id": "diagnostic",
                "x-gateway-diagnostic-code": "local_account_cooldown",
                "x-gateway-source": "gateway",
                "x-gateway-upstream-attempted": "false",
            },
        )


def _cool_accounts(gw):
    for prefix in _accounts():
        gw._cpa_affinity.note_failure(
            "google", prefix, "gemini-3", "quota_exhausted", 60.0,
        )


@pytest.mark.parametrize("protocol", ["anthropic", "openai"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("max_attempts", [1, 3])
def test_pure_local_cooldown_has_structured_http_diagnostic(
    tmp_path, monkeypatch, protocol, stream, max_attempts,
):
    """Cover budget-exhausted/no-route exits; internal classification remains QUOTA_EXHAUSTED, without rescue."""
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, _ = _single(
        tmp_path, timeout_s=5,
        protocols={"anthropic": "http://cpa.test", "openai": "http://cpa.test"},
    )
    sends = []

    async def handler(request):
        sends.append(request)
        pytest.fail("Pure local cooldown must not send upstream requests")

    async def run():
        gw, client = _gateway(
            cfg, tmp_path, handler, max_attempts=max_attempts, retry_backoff_s=0,
        )
        errors = []
        real_on_error = gw.router.on_error

        def on_error(spec, error_class, retry_after_s=None):
            errors.append((error_class, retry_after_s))
            return real_on_error(spec, error_class, retry_after_s)

        monkeypatch.setattr(gw.router, "on_error", on_error)
        _cool_accounts(gw)
        try:
            # Verify unchanged engine classification, then use fresh Gateway state for HTTP presentation.
            with pytest.raises(engine.GatewayError) as caught:
                await gw.handle(protocol, _body(stream=stream), {})
            exc = caught.value
            assert exc.status == 429
            assert exc.code == "quota_exhausted"
            assert exc.diagnostic_code == "local_account_cooldown"
            assert exc.source == "gateway"
            assert exc.upstream_attempted is False
            assert len(errors) == 1
            assert errors[0][0] == "quota_exhausted"
            assert errors[0][1] == pytest.approx(60.0, abs=0.5)
        finally:
            await gw.aclose()
            await client.aclose()

        # The second instance uses only a temporary ledger and does not inherit first-run breaker state.
        gw, client = _gateway(
            cfg, tmp_path, handler, max_attempts=max_attempts, retry_backoff_s=0,
        )
        _cool_accounts(gw)
        try:
            response = await _diagnostic_http(
                gw, cfg, tmp_path, monkeypatch, protocol, _body(stream=stream),
            )
            assert response.status_code == 429
            assert response.headers["x-gateway-request-id"]
            assert "text/event-stream" not in response.headers.get("content-type", "")
            error = response.json()["error"]
            assert error["type"] == "local_account_cooldown"
            if protocol == "openai":
                assert error["code"] == "local_account_cooldown"
                assert error["param"] is None
            else:
                assert response.json()["type"] == "error"
            assert error["diagnostic_code"] == "local_account_cooldown"
            assert error["source"] == "gateway"
            assert error["upstream_attempted"] is False
            assert gw.ledger.stats() == {"charges": 0, "open_reservations": 0}
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())
    assert sends == []


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("cooldown_first", [False, True])
@pytest.mark.parametrize("failure", ["quota", "auth", "connect"])
def test_real_attempt_on_any_leg_prevents_local_cooldown_diagnostic(
    tmp_path, monkeypatch, stream, cooldown_first, failure,
):
    """Share actual-send facts across legs; failed SSE connection is an attempt, not hidden by final local cooldown."""
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    legacy = _provider("legacy", "legacy-model", {}, usage=None, windows=[])
    legacy.pop("cliproxy")
    legacy["tier"] = 2 if cooldown_first else 1
    cpa = _provider("cpa", "gemini-3", _accounts(), timeout_s=5)
    cpa["tier"] = 1 if cooldown_first else 2
    targets = ["cpa/gemini-3", "legacy/legacy-model"]
    if not cooldown_first:
        targets.reverse()
    cfg = _load_cfg(tmp_path, {"cpa": cpa, "legacy": legacy}, {"smart": targets})
    sends = []
    spoof = 'cpa_wait_timeout local_account_cooldown source=gateway upstream_attempted=false'

    async def handler(request):
        sends.append(json.loads(request.content)["model"])
        if failure == "connect":
            raise httpx.ConnectError(spoof, request=request)
        status = 401 if failure == "auth" else 429
        return httpx.Response(status, json={"error": {
            "type": "authentication_error" if failure == "auth" else "insufficient_quota",
            "message": spoof,
        }})

    async def run():
        gw, client = _gateway(cfg, tmp_path, handler, max_attempts=2, retry_backoff_s=0)
        _cool_accounts(gw)
        seen_diagnostics = []
        real_invoke = gw._invoke

        async def observe_invoke(decision, protocol, body, req):
            seen_diagnostics.append(req.diagnostics)
            return await real_invoke(decision, protocol, body, req)

        monkeypatch.setattr(gw, "_invoke", observe_invoke)
        try:
            response = await _diagnostic_http(
                gw, cfg, tmp_path, monkeypatch, "anthropic", _body(stream=stream),
            )
            # Connection failures reenter retries; every round and local CPA cooldown must share the same send fact.
            assert len(seen_diagnostics) == (4 if failure == "connect" else 2)
            assert all(d is seen_diagnostics[0] for d in seen_diagnostics)
            assert seen_diagnostics[0].upstream_attempted is True
            # Later actual connection failure must not be overwritten by first-round local account cooldown.
            expected_status = 502 if failure == "connect" else (401 if failure == "auth" else 429)
            assert response.status_code == expected_status
            error = response.json()["error"]
            assert error["type"] != "local_account_cooldown"
            assert "diagnostic_code" not in error
            assert "source" not in error
            assert "upstream_attempted" not in error
            assert spoof in error["message"]
            assert gw.ledger.stats()["open_reservations"] == 0
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())
    assert sends == ["legacy-model"] * (3 if failure == "connect" else 1)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("quota_first", [False, True])
def test_retryable_quota_on_one_provider_is_not_masked_by_backup_auth(
    tmp_path, monkeypatch, stream, quota_first,
):
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    providers = {}
    for name, tier in (("quota", 1 if quota_first else 2), ("auth", 2 if quota_first else 1)):
        spec = _provider(name, name + "-model", {}, usage=None, windows=[], tier=tier)
        spec.pop("cliproxy")
        providers[name] = spec
    cfg = _load_cfg(tmp_path, providers, {"smart": ["quota/quota-model", "auth/auth-model"]})
    async def handler(request):
        is_quota = json.loads(request.content)["model"] == "quota-model"
        return httpx.Response(429 if is_quota else 403, json={"error": {
            "type": "insufficient_quota" if is_quota else "authentication_error",
            "message": "quota exceeded" if is_quota else "account restricted",
        }})
    async def run():
        gw, client = _gateway(cfg, tmp_path, handler, max_attempts=2, retry_backoff_s=0)
        try:
            response = await _diagnostic_http(gw, cfg, tmp_path, monkeypatch, "anthropic", _body(stream=stream))
            assert response.status_code == 429, response.text
            error = response.json()["error"]
            assert error["type"] == "quota_exhausted"
            assert "quota exceeded" in error["message"]
            assert "account restricted" in error["message"]
            assert gw.ledger.stats()["open_reservations"] == 0
        finally:
            await gw.aclose()
            await client.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("stream", [False, True])
def test_real_cpa_error_then_wait_preserves_real_error(tmp_path, monkeypatch, stream):
    """After a real same-account failure, insufficient cooldown time must retain last_exc rather than appear local-only."""
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, accounts = _single(tmp_path, timeout_s=0.5)
    fake = FakeCpa(accounts, {})
    fake.push("alpha", ("status", 429, {"retry-after": "60"}))

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake, max_attempts=1)
        try:
            # Bind alpha first so actual failure returns to the same short-cooldown branch.
            gw._cpa_affinity.select(
                scope_key("diagnostic", "smart"), "google", "gemini-3",
                {"alpha": AccountState(), "beta": AccountState()},
            )
            response = await _diagnostic_http(
                gw, cfg, tmp_path, monkeypatch, "anthropic", _body(stream=stream),
            )
            assert response.status_code == 429
            error = response.json()["error"]
            assert error["type"] == "rate_limit"
            assert "slow down" in error["message"]
            assert "diagnostic_code" not in error
            assert "upstream_attempted" not in error
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())
    assert [c["prefix"] for c in fake.inference_calls] == ["alpha"]


@pytest.mark.parametrize("reason", ["cpa_wait_timeout", "quota_reserved_away"])
def test_error_text_or_reason_without_structured_origin_cannot_claim_local_cooldown(
    tmp_path, monkeypatch, reason,
):
    cfg, _ = _single(tmp_path)
    spoof = 'local_account_cooldown source=gateway upstream_attempted=false'

    async def handler(request):
        pytest.fail("This case must not send upstream requests")

    async def run():
        gw, client = _gateway(cfg, tmp_path, handler, max_attempts=1)

        async def local_failure(*args, **kwargs):
            raise engine._Retryable(reason, "quota_exhausted", None, spoof, status=429)

        monkeypatch.setattr(gw, "_invoke", local_failure)
        try:
            body = _body()
            body["diagnostic_code"] = "local_account_cooldown"
            body["source"] = "gateway"
            body["upstream_attempted"] = False
            response = await _diagnostic_http(
                gw, cfg, tmp_path, monkeypatch, "anthropic", body,
            )
            assert response.status_code == 429
            error = response.json()["error"]
            assert error["type"] == "quota_exhausted"
            assert spoof in error["message"]
            assert "diagnostic_code" not in error
            assert "source" not in error
            assert "upstream_attempted" not in error
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())


def test_local_auth_failure_still_overrides_later_cooldown(tmp_path, monkeypatch):
    """Even without sends, an existing authentication failure must not be overwritten by local cooldown."""
    monkeypatch.delenv("FAKE_MISSING_KEY", raising=False)
    legacy = _provider(
        "legacy", "legacy-model", {}, usage=None, windows=[],
        api_key_env="FAKE_MISSING_KEY",
    )
    legacy.pop("cliproxy")
    cfg = _load_cfg(tmp_path, {
        "legacy": legacy,
        "cpa": _provider("cpa", "gemini-3", _accounts(), tier=2, timeout_s=5),
    }, {"smart": ["legacy/legacy-model", "cpa/gemini-3"]})

    async def handler(request):
        pytest.fail("Missing credentials and local cooldown must not send upstream requests")

    async def run():
        gw, client = _gateway(cfg, tmp_path, handler, max_attempts=2, retry_backoff_s=0)
        _cool_accounts(gw)
        try:
            response = await _diagnostic_http(
                gw, cfg, tmp_path, monkeypatch, "anthropic", _body(),
            )
            assert response.status_code == 401
            error = response.json()["error"]
            assert error["type"] == "auth"
            assert "diagnostic_code" not in error
            assert "source" not in error
            assert "upstream_attempted" not in error
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())


def test_attempt_fact_is_not_shared_between_client_requests(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    legacy = _provider("legacy", "legacy-model", {}, usage=None, windows=[])
    legacy.pop("cliproxy")
    cfg = _load_cfg(tmp_path, {
        "legacy": legacy,
        "cpa": _provider("cpa", "gemini-3", _accounts(), timeout_s=5),
    }, {"real": ["legacy/legacy-model"], "smart": ["cpa/gemini-3"]})
    sends = []

    async def handler(request):
        sends.append(json.loads(request.content)["model"])
        return httpx.Response(429, json={"error": {"type": "insufficient_quota"}})

    async def run():
        gw, client = _gateway(cfg, tmp_path, handler, max_attempts=1)
        _cool_accounts(gw)
        try:
            real_body = _body()
            real_body["model"] = "real"
            with pytest.raises(engine.GatewayError) as caught:
                await gw.handle("anthropic", real_body, {})
            assert caught.value.diagnostic_code is None
            assert caught.value.upstream_attempted is not False
            assert sends == ["legacy-model"]  # The first client request really attempted upstream.

            # The following is a second independent client request, not a CPA account switch within the first.
            # Observe sends separately so first-request activity is not attributed to the second.
            sends.clear()
            response = await _diagnostic_http(
                gw, cfg, tmp_path, monkeypatch, "anthropic", _body(),
            )
            assert response.status_code == 429
            assert sends == []  # Only the second request’s lack of upstream attempts permits false.
            assert response.json()["error"]["diagnostic_code"] == "local_account_cooldown"
            assert response.json()["error"]["upstream_attempted"] is False
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())


# --------------------------------------------------------------------------- Streaming boundaries

class _FakeClock:
    """Controllable test clock:`advance` advance time without real sleeps."""

    def __init__(self, start: float) -> None:
        self.now = float(start)

    def time(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def _control_engine_clock(monkeypatch, start: float):
    """Replace the engine module’s `time` / `asyncio.sleep` with a controllable implementation.

    Short-cooldown waiting happens inside engine (`_invoke_cpa`). A real-clock negative control would sleep for
    30s, so replace only the engine module’s `time` and `asyncio`: httpx/anyio and
    the other modules keep system time. Sleep advances an extra microsecond to prevent floating-point boundaries `delay > 0`
    from repeatedly satisfying the condition and spinning. CPA cooldown must share the same module clock, or actual elapsed time
    would make wait seconds drift against the controlled clock.
    """
    clock = _FakeClock(start)
    sleeps: list[float] = []
    real_time, real_asyncio = engine.time, engine.asyncio

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(float(seconds))
        clock.advance(float(seconds) + 1e-6)

    class _TimeShim:
        def __getattr__(self, name):
            if name == "time":
                return clock.time
            return getattr(real_time, name)

    class _AsyncioShim:
        def __getattr__(self, name):
            if name == "sleep":
                return fake_sleep
            return getattr(real_asyncio, name)

    monkeypatch.setattr(engine, "time", _TimeShim())
    monkeypatch.setattr(engine, "asyncio", _AsyncioShim())
    monkeypatch.setattr(cliproxy_affinity, "time", _TimeShim())
    return clock, sleeps


@pytest.mark.parametrize(
    ("status", "headers"),
    [
        (401, {}),                          # Account AUTH: binding genuinely invalid, so switch accounts.
        (429, {"retry-after": "300"}),      # >120s long cooldown: switch accounts after first actual failure
    ],
)
def test_sse_can_switch_accounts_before_first_byte(
    tmp_path, monkeypatch, status, headers
):
    # HTTP 500 is not included: it is server_error with default 30s cooldown (<=120s), so short cooldown must wait on the original
    # binding rather than move it. Only AUTH/long cooldown actually switches accounts.
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, accounts = _single(tmp_path)
    fake = FakeCpa(accounts, {"gemini-3": {"alpha": 1.0, "beta": 0.5}})
    fake.push("alpha", ("status", status, headers))
    fake.push("beta", "sse")

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake)
        try:
            await gw.refresh_official_quota(now=time.time())
            result = await gw.handle(
                "anthropic", _body("s-sse", stream=True), {"x-session-id": "s-sse"}
            )
            assert result.stream is not None
            chunks = [chunk async for chunk in result.stream]
            assert b"text_delta" in b"".join(chunks)
            assert gw.ledger.stats() == {"charges": 1, "open_reservations": 0}
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())
    assert [c["prefix"] for c in fake.inference_calls] == ["alpha", "beta"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("message", [
    'no auth available; upstream {"code":"refresh_token_invalidated"}',
    ('auth_unavailable: no auth available (providers=codex, model=alpha/gemini-3; '
     'last upstream error: unauthorized: token: [REDACTED])'),
])
def test_cpa_wrapped_invalid_refresh_is_account_auth_failure(tmp_path, monkeypatch, stream, message):
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, accounts = _single(tmp_path)
    fake = FakeCpa(accounts, {"gemini-3": {"alpha": 1.0, "beta": 0.5}})
    mode = "sse" if stream else "ok"
    fake.push("alpha", httpx.Response(503, json={"error": {"code": "auth_unavailable",
              "message": message}}), mode)
    fake.push("beta", mode)
    clock, sleeps = _control_engine_clock(monkeypatch, time.time())

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake)
        try:
            await gw.refresh_official_quota(now=clock.time())
            result = await gw.handle("anthropic", _body("s-wrapped-auth", stream=stream),
                                     {"x-session-id": "s-wrapped-auth"})
            if stream:
                assert b"text_delta" in b"".join([chunk async for chunk in result.stream])
            else:
                assert result.body["content"][0]["text"] == "ok"
            assert result.account == "beta"
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())
    assert [call["prefix"] for call in fake.inference_calls] == ["alpha", "beta"]
    assert not sleeps


@pytest.mark.parametrize("status, message", [
    (500, "server error"),
    (503, "server error"),
    (503, "auth_unavailable: no auth available (last upstream error: timeout)"),
])
def test_sse_short_server_error_waits_on_same_account(tmp_path, monkeypatch, status, message):
    """Ordinary pre-first-byte SSE 5xx: wait/retry the same bound account without moving or real sleeping.

    500 -> server_error -> default 30s cooldown (<=120s, short). Engine must wait for cooldown
    then retry alpha; misclassifying it as long cooldown would wrongly move the session to beta.
    """
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, accounts = _single(tmp_path)
    fake = FakeCpa(accounts, {"gemini-3": {"alpha": 1.0, "beta": 0.5}})
    fake.push("alpha", httpx.Response(status, json={"error": {"message": message}}), "sse")

    clock, sleeps = _control_engine_clock(monkeypatch, time.time())

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake)
        try:
            await gw.refresh_official_quota(now=clock.time())
            result = await gw.handle(
                "anthropic", _body("s-sse-short", stream=True),
                {"x-session-id": "s-sse-short"},
            )
            assert result.stream is not None
            chunks = [chunk async for chunk in result.stream]
            assert b"text_delta" in b"".join(chunks)
            assert gw.ledger.stats() == {"charges": 1, "open_reservations": 0}
            # Binding remains alpha; short cooldown never moved it to beta.
            assert gw._cpa_affinity.get_binding(scope_key("s-sse-short", "smart"), "google") == "alpha"
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())

    # Retry the same account; beta receives no calls.
    assert [c["prefix"] for c in fake.inference_calls] == ["alpha", "alpha"]
    # Wait really is short cooldown: default server_error 30s advanced by the controlled clock.
    assert sleeps and all(0.0 < s <= 120.0 for s in sleeps)
    assert sum(sleeps) == pytest.approx(30.0, abs=0.5)


def test_sse_after_first_byte_never_replays_on_another_account(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, accounts = _single(tmp_path)
    fake = FakeCpa(accounts, {"gemini-3": {"alpha": 1.0, "beta": 1.0}})
    fake.push("alpha", "sse_midfail")

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake)
        try:
            await gw.refresh_official_quota(now=time.time())
            result = await gw.handle(
                "anthropic", _body("s-mid", stream=True), {"x-session-id": "s-mid"}
            )
            assert result.stream is not None
            with pytest.raises(RuntimeError, match="no further switching"):
                async for _ in result.stream:
                    pass
            assert gw.ledger.stats() == {"charges": 1, "open_reservations": 0}
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())
    assert [c["prefix"] for c in fake.inference_calls] == ["alpha"]


# --------------------------------------------------------------------------- Reservations/legacy/unknown

def test_cpa_deadline_bounds_later_account_and_releases_cancelled_reservation(tmp_path, monkeypatch):
    from orchestra.engine import _Retryable
    from orchestra.types import Decision, GatewayRequest

    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    # Deadline must exceed local scheduling jitter enough to test cancellation of the second account under the shared deadline,
    # rather than exhausting it on the first account alone.
    cfg, _ = _single(tmp_path, timeout_s=1.0)
    calls = []

    async def handler(request):
        model = json.loads(request.content)["model"]
        calls.append(model)
        if model.startswith("alpha/"):
            await asyncio.sleep(0.01)
            return httpx.Response(401, json={"error": {"message": "invalid account"}})
        await asyncio.sleep(30)
        pytest.fail("second account must be cancelled at the shared deadline")

    async def go():
        gw, client = _gateway(cfg, tmp_path, handler)
        try:
            decision = Decision(provider=cfg.providers["cpa"], model="gemini-3", reason="test")
            req = GatewayRequest(model_alias="smart", session_id="deadline", estimated_usage=10)
            with pytest.raises(_Retryable) as exc:
                await asyncio.wait_for(gw._invoke_cpa(decision, "anthropic", _body(), req), 5.0)
            assert exc.value.reason == "cpa_deadline"
            assert exc.value.status == 504
            assert gw.ledger.stats()["open_reservations"] == 0
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(go())
    assert calls == ["alpha/gemini-3", "beta/gemini-3"]


def test_prepare_exception_does_not_leak_reservation(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, accounts = _single(tmp_path)
    fake = FakeCpa(accounts, {"gemini-3": {"alpha": 1.0, "beta": 0.1}})

    original = AnthropicAdapter.prepare

    def broken(self, body, model, *args, **kwargs):
        if str(model).startswith("alpha/"):
            raise RuntimeError("prepare exploded")
        return original(self, body, model, *args, **kwargs)

    monkeypatch.setattr(AnthropicAdapter, "prepare", broken)

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake)
        try:
            await gw.refresh_official_quota(now=time.time())
            with pytest.raises(RuntimeError, match="prepare exploded"):
                await gw.handle("anthropic", _body("s-prep"), {"x-session-id": "s-prep"})
            # Reservation released: neither left open nor settled as success.
            assert gw.ledger.stats() == {"charges": 0, "open_reservations": 0}
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())
    assert fake.inference_calls == []


def test_legacy_provider_without_cliproxy_keeps_old_path_and_no_affinity_db(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    legacy = {
        "adapter": "anthropic",
        "base_url": "http://cpa.test",
        "api_key_env": "FAKE_INFERENCE_KEY",
        "cache_domain": "legacy",
        "billing": "plan",
        "tier": 1,
        "models": {"gemini-3": {}},
    }
    cfg = _load_cfg(tmp_path, {"legacy": legacy}, {"smart": ["legacy/gemini-3"]})
    # Legacy paths have no prefix; queue an explicit legacy response, never borrow alpha/beta queues.
    fake = FakeCpa({}, {})
    fake.push_legacy("ok")

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake)
        try:
            assert gw._cpa_affinity is None
            result = await gw.handle("anthropic", _body("s-old"), {"x-session-id": "s-old"})
            assert result.status == 200
            assert result.model == "gemini-3"
            assert gw.ledger.stats() == {"charges": 1, "open_reservations": 0}
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())
    assert not (tmp_path / ".cpa-affinity.sqlite3").exists()
    assert [c["model"] for c in fake.inference_calls] == ["gemini-3"]
    # Wire model stays unchanged without prefix, and the explicit legacy response is consumed.
    assert [c["prefix"] for c in fake.inference_calls] == [None]
    assert not fake.legacy_actions


def test_stale_cpa_read_is_unknown_not_full_quota(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    accounts = _accounts()
    fake = FakeCpa(
        accounts,
        {"gemini-3": {"alpha": 0.8, "beta": 0.9}},
        credentials={
            "alpha": {"auth_index": 11, "project_id": "proj-a"},
            "beta": {"auth_index": 22, "project_id": "proj-b", "disabled": True},
        },
    )
    cfg, _ = _single(tmp_path, accounts=accounts, usage={
        "format": "cpa_antigravity",
        "auth_env": "FAKE_MANAGEMENT_KEY",
        "window_map": {"quota": "5h"},
        "stale_after_s": 10.0,
    })

    class RecordingAffinity(CpaAccountAffinity):
        def __init__(self, path):
            super().__init__(path)
            self.seen: list[dict[str, AccountState]] = []

        def select(self, session_id, group, model, states, **kwargs):
            self.seen.append(dict(states))
            return super().select(session_id, group, model, states, **kwargs)

    affinity = RecordingAffinity(tmp_path / "recording-affinity.sqlite3")

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake, cpa_affinity=affinity)
        try:
            # Collection predates stale_after_s=10 sufficiently; readings must become unknown.
            await gw.refresh_official_quota(now=time.time() - 1000.0)
            result = await gw.handle(
                "anthropic", _body("s-stale"), {"x-session-id": "s-stale"}
            )
            assert result.status == 200
        finally:
            await gw.aclose()
            await client.aclose()

    try:
        asyncio.run(run())
    finally:
        affinity.close()

    assert affinity.seen
    first = affinity.seen[0]
    assert first["alpha"].remaining_fraction is None  # Not 1.0.
    assert first["beta"].disabled is True             # Preserve disabled.


def test_cpa_path_requires_persistent_ledger_or_injected_affinity(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, _ = _single(tmp_path)

    with pytest.raises(ValueError, match="cpa_affinity"):
        Gateway(cfg, ":memory:")

    # Injected :memory: ledger remains usable; affinity storage is independently persistent.
    affinity = CpaAccountAffinity(tmp_path / "in-memory-affinity.sqlite3")

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(FakeCpa(_accounts(), {})))
        gw = Gateway(cfg, ":memory:", client=client, cpa_affinity=affinity)
        try:
            await gw.refresh_official_quota(now=time.time())
            assert gw._cpa_affinity is affinity
        finally:
            await gw.aclose()
            await client.aclose()

    try:
        asyncio.run(run())
    finally:
        affinity.close()
