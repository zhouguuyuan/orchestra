"""CPA（cliproxy）消费者路径测试。

只消费已验模块：
  · `quota.cliproxy.fetch_antigravity_usage` 的真实 HTTP 形状（auth_index/project）；
  · `CpaAccountAffinity` 的账号选择/短冷却/长缓存复探语义；
  · 既有 `Gateway` / `GatewayConfig`（不复制网关）。

全部使用 `httpx.MockTransport` + 假管理 key/假凭据文件名 + 临时 ledger，
不读生产/候选 YAML，不连真实服务。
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


# --------------------------------------------------------------------------- 配置夹具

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


# --------------------------------------------------------------------------- 假 CPA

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
    """一个进程内的假 CPA：管理凭据 + api-call + 推理端点。"""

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
        # 旧 provider（未声明 cliproxy）的 wire model **没有**账号前缀；
        # 它的动作单独排队，⛔ 不去 alpha/beta 队列里按模型名乱取。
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
                # 带 prefix 的 CPA 路径仍是**严格**的：prefix 必须是声明的账号，
                # 否则 KeyError —— 这是夹具对「wire model 必须带真实账号前缀」的检测力。
                prefix: str | None = wire_model.split("/", 1)[0]
                queue = self.behaviors[prefix]
                action = queue.popleft() if queue else "ok"
            else:
                # 旧路径：wire model 就是公开模型名本身（无 prefix），没有账号可归。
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


# --------------------------------------------------------------------------- 采集/配置消费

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
            assert gem.official_percent == pytest.approx(20.0)   # 0.8 剩余
            assert opus.official_percent == pytest.approx(10.0)  # 0.9 剩余
            assert gem.fetched_at == pytest.approx(now)
            assert set(out) == {"gem", "opus"}
            assert all(v.startswith("ok(") for v in out.values())
            # 逐 (group, model) 保存，不混用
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
    # auth_index / project 来自 credentials 响应，被真实带进 api-call
    assert {(c["auth_index"], c["project"]) for c in fake.api_calls} == {
        (11, "proj-a"),
        (22, "proj-b"),
    }
    # 每个 provider 各查两个账号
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

        # 重开后 alpha 的余量更低、beta 更高；粘滞仍必须留在 alpha。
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


# --------------------------------------------------------------------------- 账号失败/冷却

@pytest.mark.parametrize(
    ("status", "headers"),
    [
        (401, {}),
        (429, {"retry-after": "300"}),  # >120s ⇒ 长冷却，真实失败后必须换号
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
            assert result.provider_id == "cpa"  # 仍在同一 provider 内换号
            assert gw.ledger.stats() == {"charges": 1, "open_reservations": 0}
            assert gw.router.breaker.state("cpa", time.time()) == "closed"
            assert "cpa" not in gw.router._quota_bans
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())
    assert [c["prefix"] for c in fake.inference_calls] == ["alpha", "beta"]


@pytest.mark.parametrize("retry_after", ["300", "86400"])
def test_all_cpa_accounts_quota_failure_does_not_ban_provider(
    tmp_path, monkeypatch, retry_after,
):
    """即使全部 CPA 账号耗尽，长 Retry-After 也只留在账号冷却层。"""
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, accounts = _single(tmp_path)
    fake = FakeCpa(accounts, {"gemini-3": {"alpha": 1.0, "beta": 1.0}})
    quota_error = httpx.Response(
        429,
        headers={"retry-after": retry_after},
        json={"error": {"type": "insufficient_quota", "message": "quota exceeded"}},
    )
    for prefix in accounts:
        fake.push(prefix, quota_error)

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake, max_attempts=1)
        try:
            await gw.refresh_official_quota(now=time.time())
            with pytest.raises(engine.GatewayError) as caught:
                await gw.handle(
                    "anthropic", _body("s-all-quota"), {"x-session-id": "s-all-quota"}
                )
            assert caught.value.status == 429
            assert caught.value.code == "quota_exhausted"
            assert gw.router.breaker.state("cpa", time.time()) == "closed"
            assert "cpa" not in gw.router._quota_bans
            now = time.time()
            assert all(
                gw._cpa_affinity._cooldown_until("google", prefix, "gemini-3") > now
                for prefix in accounts
            )
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())
    assert sorted(c["prefix"] for c in fake.inference_calls) == ["alpha", "beta"]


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

            # 0.05s <= 120s：affinity 返回 wait_s，不能把绑定搬去 beta。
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
    # 预置：sess-long 绑定 alpha，且 alpha 带一个 >120s 的缓存冷却。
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
            # 冷却有效期内不复探旧绑定，直接选择健康 beta。
            result = await gw.handle(
                "anthropic", _body("sess-long"), {"x-session-id": "sess-long"}
            )
            assert result.status == 200
            assert gw.ledger.stats() == {"charges": 1, "open_reservations": 0}
        finally:
            await gw.aclose()       # 注入对象不由 Gateway 关闭
            await client.aclose()

    try:
        asyncio.run(run())
    finally:
        affinity.close()
    assert [c["prefix"] for c in fake.inference_calls] == ["beta"]


# --------------------------------------------------------------------------- 冷却超过渠道超时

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
    """上游说「5.6 天后才恢复」时，不能每个请求都先空等一次这条腿。

    实测 2026-11-09：antigravity_opus 的订阅额度 Resets in 134h52m14s，CPA
    账号冷却被原样记成 482711s ⇒ 每次选到 Opus 都立即 cpa_wait_timeout，再被
    救援逻辑从 tried 移除后重撞。正确行为：本次请求内直接判这条 Plan 腿不可用，
    不救援重试，并按「Plan 耗尽」下沉到既有付费兜底。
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
    # CPA 账号一次都没被打出去：不是「先撞一次再换腿」，而是直接换下一条。
    # 列表里的 None 是 paid backup 腿自己的（无 prefix）调用，不归 CPA 账号。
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
    """真实 HTTP 消费：默认/长 header 的模型冷却封顶，安全冷却不缩短并正常轮换。"""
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
        # 未提供 Retry-After 时必须仍传 None，不能伪造上游 header。
        if retry_after is None:
            assert args[4] is None
        else:
            assert args[4] == pytest.approx(float(retry_after), rel=0, abs=0.1)
        # 请求 deadline 不得截断真实账户隔离期。
        assert kwargs.get("max_cooldown_s") is None
        expected = float(retry_after) if retry_after else default_duration
        assert duration == pytest.approx(expected, abs=0.1)
        key = ("google", "alpha", None if error_class == "auth" else "gemini-3")
        assert affinity._cooldowns[key] > time.time()
    finally:
        affinity.close()


# --------------------------------------------------------------------------- 本地冷却的对外诊断

async def _diagnostic_http(gw, cfg, tmp_path, monkeypatch, protocol, body):
    """仅进程内 ASGI，不启动 lifespan/采集线程，也不打开网络连接。"""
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
    """覆盖预算耗尽/路由无候选两个出口；内部仍是 QUOTA_EXHAUSTED，不救援。"""
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, _ = _single(
        tmp_path, timeout_s=5,
        protocols={"anthropic": "http://cpa.test", "openai": "http://cpa.test"},
    )
    sends = []

    async def handler(request):
        sends.append(request)
        pytest.fail("纯本地冷却不得发送上游请求")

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
            # 本地等待不产生额度耗尽证据；再用全新的网关状态验证 HTTP 呈现。
            with pytest.raises(engine.GatewayError) as caught:
                await gw.handle(protocol, _body(stream=stream), {})
            exc = caught.value
            assert exc.status == 429
            assert exc.code == "account_unavailable"
            assert exc.diagnostic_code == "local_account_cooldown"
            assert exc.source == "gateway"
            assert exc.upstream_attempted is False
            assert errors == []
            assert gw.router.breaker.state("cpa", time.time()) == "closed"
            assert "cpa" not in gw.router._quota_bans
        finally:
            await gw.aclose()
            await client.aclose()

        # 第二个实例只使用临时账本，不继承第一轮 provider breaker 状态。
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
    """跨腿共享发送事实；SSE 建连失败也算 attempt，不能被末尾本地冷却遮蔽。"""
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
            # 连接失败会绕回重试；所有圈和 CPA 本地冷却仍须共享同一发送事实。
            assert len(seen_diagnostics) == (4 if failure == "connect" else 2)
            assert all(d is seen_diagnostics[0] for d in seen_diagnostics)
            assert seen_diagnostics[0].upstream_attempted is True
            # 后续圈的真实连接失败不能被首圈的本地账号冷却覆盖。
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
    """同账号真实失败后等不及冷却时，必须沿用 last_exc，而非标为纯本地。"""
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, accounts = _single(tmp_path, timeout_s=0.5)
    fake = FakeCpa(accounts, {})
    fake.push("alpha", ("status", 429, {"retry-after": "60"}))

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake, max_attempts=1)
        try:
            # 先绑定 alpha，确保真实失败后回到同一短冷却分支。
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
        pytest.fail("此用例不允许发送上游请求")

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
    """即使没有任何上游发送，也不能把已有鉴权失败覆盖成本地冷却。"""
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
        pytest.fail("凭据缺失和本地冷却都不应发出上游请求")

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
            assert sends == ["legacy-model"]  # 第一个客户端请求确实尝试了上游。

            # 以下是第二个独立客户端请求，不是第一请求的 CPA 换腿。
            # 分开观察发送记录，避免把第一请求的发送误读为第二请求的发送。
            sends.clear()
            response = await _diagnostic_http(
                gw, cfg, tmp_path, monkeypatch, "anthropic", _body(),
            )
            assert response.status_code == 429
            assert sends == []  # 第二个请求未尝试任何上游，才允许返回 false。
            assert response.json()["error"]["diagnostic_code"] == "local_account_cooldown"
            assert response.json()["error"]["upstream_attempted"] is False
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())


# --------------------------------------------------------------------------- 流式边界

class _FakeClock:
    """测试用可控时钟：`advance` 推进时间，不真实休眠。"""

    def __init__(self, start: float) -> None:
        self.now = float(start)

    def time(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def _control_engine_clock(monkeypatch, start: float):
    """把 engine 模块看到的 `time` / `asyncio.sleep` 换成可控实现。

    短冷却等待发生在 engine 内部（`_invoke_cpa`）。用真实时钟做负控就得真睡
    30s，因此这里只替换 **engine 模块**的 `time` 与 `asyncio`：httpx/anyio 与
    其余模块仍用系统时钟。sleep 额外推进 1µs，避免浮点边界让 `delay > 0`
    反复成立导致空转。CPA 账号冷却也读模块时钟，必须同源，否则真实耗时会让
    等待秒数相对控制时钟漂移。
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
        (401, {}),                          # 账号级 AUTH：绑定真实失效 ⇒ 换号
        (429, {"retry-after": "300"}),      # >120s 长冷却：首次真实失败后换号
    ],
)
def test_sse_can_switch_accounts_before_first_byte(
    tmp_path, monkeypatch, status, headers
):
    # ⚠️ 500 不在此列：它归 server_error，默认冷却 30s（<=120s）⇒ 短冷却要等原
    # 绑定，不能搬家（负控见下一条）。只有 AUTH / 长冷却才是真换号。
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


@pytest.mark.parametrize('empty', [True, False])
@pytest.mark.parametrize('order', [('shed', 'bad', 'cpa'), ('cpa', 'shed', 'bad'), ('bad', 'cpa', 'shed')])
def test_mixed_failures_preserve_capacity_without_false_plan_exhaustion(tmp_path, monkeypatch, order, empty):
    monkeypatch.setenv('FAKE_INFERENCE_KEY', INFERENCE_KEY)
    providers = {}
    for tier, name in enumerate(order, 1):
        if name == 'cpa':
            spec = _provider(name, 'gemini-3', _accounts(), tier=tier, timeout_s=5)
        else:
            spec = _provider(name, 'gemini-3', {}, tier=tier, usage=None, windows=[])
            spec.pop('cliproxy')
        providers[name] = spec
    cfg = _load_cfg(tmp_path, providers, {'smart': [f'{name}/gemini-3' for name in order]})

    async def run():
        gw, client = _gateway(cfg, tmp_path, lambda req: pytest.fail("unexpected upstream"), max_attempts=1, retry_backoff_s=0)
        if empty:
            monkeypatch.setattr(gw, "_cpa_states", lambda *args: {})
        else:
            _cool_accounts(gw)
        invoke = gw._invoke
        attempts = []
        selected = []
        select = gw.router.select

        def observe(req):
            selected.append(req.quota_exhausted)
            return select(req)

        async def fail(decision, protocol, body, req):
            name = decision.provider.id
            attempts.append(name)
            if name == 'cpa':
                return await invoke(decision, protocol, body, req)
            req.diagnostics.upstream_attempted = True
            code = 'capacity_shed' if name == 'shed' else 'invalid_request'
            raise engine._Retryable(code, code, None, code, status=429 if name == 'shed' else 400)

        monkeypatch.setattr(gw.router, 'select', observe)
        monkeypatch.setattr(gw, '_invoke', fail)
        try:
            with pytest.raises(engine.GatewayError) as caught:
                await gw.handle('anthropic', _body(), {})
            assert tuple(attempts) == order
            assert not any(selected)
            assert (caught.value.status, caught.value.code) == (429, 'capacity_shed')
            assert caught.value.retry_after_s == engine.CAPACITY_SHED_RETRY_AFTER_S
            assert caught.value.diagnostic_code is None
        finally:
            await gw.aclose()
            await client.aclose()
    asyncio.run(run())


def test_capacity_shed_switches_accounts_without_rehitting_short_cooldown(
    tmp_path, monkeypatch,
):
    """CPA 削峰必须在本请求内换号，而不是等待后再次撞同一账号。"""
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, accounts = _single(tmp_path)
    fake = FakeCpa(accounts, {"gemini-3": {"alpha": 1.0, "beta": 0.5}})
    fake.push(
        "alpha",
        httpx.Response(
            503,
            json={
                "error": {
                    "type": "session_capacity",
                    "message": "Active session limit reached; model not started",
                },
            },
        ),
    )
    fake.push("beta", "ok")
    _clock, sleeps = _control_engine_clock(monkeypatch, time.time())

    async def run():
        gw, client = _gateway(cfg, tmp_path, fake)
        try:
            await gw.refresh_official_quota(now=time.time())
            result = await gw.handle(
                "anthropic", _body("s-capacity"), {"x-session-id": "s-capacity"},
            )
            assert result.status == 200
            assert result.body["content"][0]["text"] == "ok"
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())
    assert [c["prefix"] for c in fake.inference_calls] == ["alpha", "beta"]
    assert sleeps == []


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
    """SSE 首字节前的普通 5xx：等原绑定重试**同一账号**，不搬家、不真实等待。

    500 ⇒ server_error ⇒ 默认 30s 冷却（<=120s，短冷却）。engine 必须在冷却上
    等待后重试 alpha；若把它当成长冷却/换号信号就会错误地搬到 beta。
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
            # 绑定仍是 alpha：短冷却从未把会话搬去 beta。
            assert gw._cpa_affinity.get_binding(scope_key("s-sse-short", "smart"), "google") == "alpha"
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())

    # 同一账号被重试，beta 一次都没被调用。
    assert [c["prefix"] for c in fake.inference_calls] == ["alpha", "alpha"]
    # 等待的确实是短冷却（server_error 默认 30s），且由可控时钟推进。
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
            with pytest.raises(RuntimeError, match="不再切换") as caught:
                async for _ in result.stream:
                    pass
            assert caught.value.stage == 'transport'
            assert not gw._active_calls
            assert gw._cpa_affinity._cooldown_until('google', 'alpha', 'gemini-3') > time.time()
            assert gw._cpa_affinity._cooldown_until('google', 'beta', 'gemini-3') == 0
            assert gw.router.breaker.state('cpa', time.time()) == 'closed'
            assert gw.ledger.stats() == {"charges": 1, "open_reservations": 0}
        finally:
            await gw.aclose()
            await client.aclose()

    asyncio.run(run())
    assert [c["prefix"] for c in fake.inference_calls] == ["alpha"]


# --------------------------------------------------------------------------- 预占/旧路径/unknown

def test_cpa_deadline_bounds_later_account_and_releases_cancelled_reservation(tmp_path, monkeypatch):
    from orchestra.engine import _Retryable
    from orchestra.types import Decision, GatewayRequest

    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    # 期限需明显长于本机调度抖动，才能稳定验证「第二个账号被同一期限取消」，
    # 而不是让首个账号自己先耗尽期限。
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
            # 预占已释放：既没有留 open，也没有被当成成功 settle。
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
    # 旧路径没有账号前缀：显式排队一条 legacy 响应，⛔ 不借用 alpha/beta 队列。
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
    # wire 模型必须原样（无 prefix），且显式 legacy 响应确实被消费。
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
            # 采集时刻远早于 stale_after_s=10 ⇒ 读数必须降级成 unknown。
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
    assert first["alpha"].remaining_fraction is None  # ⛔ 不是 1.0
    assert first["beta"].disabled is True             # disabled 原样保留


def test_cpa_path_requires_persistent_ledger_or_injected_affinity(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MANAGEMENT_KEY", MANAGEMENT_KEY)
    monkeypatch.setenv("FAKE_INFERENCE_KEY", INFERENCE_KEY)
    cfg, _ = _single(tmp_path)

    with pytest.raises(ValueError, match="cpa_affinity"):
        Gateway(cfg, ":memory:")

    # 注入后 :memory: ledger 可以照用（粘滞库自身仍是持久文件）。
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
