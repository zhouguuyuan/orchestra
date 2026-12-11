"""Super/Sub 角色池：有序成员的候选改写 + 路由消费。

⛔ 不触碰真实 `staging/` / `config/`：每个用例都在 `tmp_path` 造小型假配置，
把候选路径注入 `create_app`。测试只证明候选被安全改写、其他池/alias/生产配置
不变，以及运行路由只对两个角色 alias 消费顺序。
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
import hashlib
import json
import time
from pathlib import Path

import httpx
import pytest
import yaml

from orchestra.app import create_app
from orchestra.config import AliasSpec, GatewayConfig
from orchestra.model_management import ROLE_POOL_ALIASES, running_snapshot
from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import QuotaManager
from orchestra.router.affinity import AffinityStore, scope_key
from orchestra.router.breaker import Breaker
from orchestra.router.router import Router
from orchestra.types import (
    GatewayRequest,
    ModelSpec,
    ProviderSpec,
    WindowSpec,
)

POOL_YAML = """\
providers:
  ant_a:
    adapter: anthropic
    base_url: http://127.0.0.1:9
    api_key_env: ANT_A_KEY
    cache_domain: ant_a
    models:
      a1: {}
      a2: {}
      shared: {}
  ant_b:
    adapter: anthropic
    base_url: http://127.0.0.1:9
    api_key_env: ANT_B_KEY
    cache_domain: ant_b
    models:
      b1: {}
      shared: {}
  openai_x:
    adapter: openai_compatible
    base_url: http://127.0.0.1:9
    api_key_env: OPENAI_X_KEY
    cache_domain: openai_x
    models:
      o1: {}
model_aliases:
  agentos-superior: [ant_a/a1, ant_a/a2]
  agentos-subordinate: [ant_b/b1, ant_a/shared]
  other: [ant_a/a1]
"""

ANCHOR_YAML = """\
providers:
  ant_a:
    adapter: anthropic
    base_url: http://127.0.0.1:9
    api_key_env: ANT_A_KEY
    cache_domain: ant_a
    models:
      a1: {}
      a2: {}
  ant_b:
    adapter: anthropic
    base_url: http://127.0.0.1:9
    api_key_env: ANT_B_KEY
    cache_domain: ant_b
    models:
      b1: {}
model_aliases:
  agentos-superior: &shared_pool
    - ant_a/a1
    - ant_b/b1
  agentos-subordinate: *shared_pool
  other: *shared_pool
"""


class PoolHarness:
    """临时 live 配置 + 临时候选 + 注入路径的 app。"""

    def __init__(
        self,
        tmp_path: Path,
        *,
        source_text: str = POOL_YAML,
        candidate_text: str | None = None,
        candidate_exists: bool = True,
    ) -> None:
        self.tmp = Path(tmp_path)
        self.live = self.tmp / "config" / "providers.live.yaml"
        self.live.parent.mkdir(parents=True, exist_ok=True)
        self.live.write_text(source_text, encoding="utf-8")

        self.candidate = self.tmp / "staging" / "providers.candidate.yaml"
        self.candidate.parent.mkdir(parents=True, exist_ok=True)
        if candidate_exists:
            text = source_text if candidate_text is None else candidate_text
            self.candidate.write_text(text, encoding="utf-8")

        self.cfg = GatewayConfig.load(self.live)
        self.running = running_snapshot(self.cfg)
        self.app = create_app(
            self.cfg,
            str(self.tmp / "ledger.db"),
            model_candidate_path=self.candidate,
        )

    @property
    def live_bytes(self) -> bytes:
        return self.live.read_bytes()

    @property
    def candidate_bytes(self) -> bytes:
        return self.candidate.read_bytes()

    def revision(self, data: bytes | None = None) -> str:
        payload = self.candidate.read_bytes() if data is None else data
        return hashlib.sha256(payload).hexdigest()

    async def request(
        self,
        method: str,
        *,
        path: str = "/admin/model-config/pools",
        body: dict | list | None = None,
        content: bytes | None = None,
        headers: dict | None = None,
    ) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            kwargs: dict = {}
            if body is not None:
                kwargs["json"] = body
            if content is not None:
                kwargs["content"] = content
            if headers is not None:
                kwargs["headers"] = headers
            return await client.request(method, path, **kwargs)


@pytest.mark.parametrize("capability", ["    translate: true\n", "    protocols:\n      anthropic: http://127.0.0.1:9/anthropic\n"])
def test_role_pool_management_accepts_runtime_compatible_openai_leg(tmp_path, capability):
    from orchestra.core.candidates import outbound_for

    text = POOL_YAML.replace("    adapter: openai_compatible\n", "    adapter: openai_compatible\n" + capability)
    h = PoolHarness(tmp_path, source_text=text)
    before = h.cfg.aliases["agentos-superior"]
    response = asyncio.run(h.request("PUT", body={
        "pool": "agentos-subordinate",
        "targets": [{"provider": "ant_b", "model": "b1"}, {"provider": "openai_x", "model": "o1"}],
        "revision": h.revision(),
    }))
    assert response.status_code == 200, response.text
    assert response.json()["published"] is False
    candidate = GatewayConfig.load(h.candidate)
    assert candidate.aliases["agentos-subordinate"].targets == (("ant_b", "b1"), ("openai_x", "o1"))
    assert outbound_for(candidate.providers["openai_x"], "anthropic") is not None
    assert candidate.aliases["agentos-superior"] == before
    assert h.cfg.aliases["agentos-subordinate"].targets == (("ant_b", "b1"), ("ant_a", "shared"))


def run(coro):
    return asyncio.run(coro)


def put_body(pool: str, targets: list[dict], revision: str) -> dict:
    return {"pool": pool, "targets": targets, "revision": revision}


def targets(*pairs: tuple[str, str]) -> list[dict]:
    return [{"provider": provider, "model": model} for provider, model in pairs]


# --------------------------------------------------------------------------- 写接口


def test_two_role_pools_can_add_remove_and_reorder_independently(tmp_path):
    h = PoolHarness(tmp_path)
    before_live = h.live_bytes
    before_running = running_snapshot(h.cfg)
    before_models = {
        pid: set(spec.models) for pid, spec in h.cfg.providers.items()
    }

    # Super：加入 ant_b/b1，并把两个原有成员换序。
    res = run(
        h.request(
            "PUT",
            body=put_body(
                "agentos-superior",
                targets(("ant_b", "b1"), ("ant_a", "a1"), ("ant_a", "a2")),
                h.revision(),
            ),
        )
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["saved"] is True
    assert data["published"] is False
    assert data["notice"] == "候选已保存，运行中未变"

    candidate_cfg = GatewayConfig.load(h.candidate)
    assert candidate_cfg.aliases["agentos-superior"].targets == (
        ("ant_b", "b1"),
        ("ant_a", "a1"),
        ("ant_a", "a2"),
    )
    # 另一个池与其它 alias 一个都不许动。
    assert candidate_cfg.aliases["agentos-subordinate"].targets == (
        ("ant_b", "b1"),
        ("ant_a", "shared"),
    )
    assert candidate_cfg.aliases["other"].targets == (("ant_a", "a1"),)
    # 池编辑不是模型注册表：provider/models 完全不变。
    assert {pid: set(spec.models) for pid, spec in candidate_cfg.providers.items()} == before_models
    assert h.live_bytes == before_live
    assert running_snapshot(h.cfg) == before_running

    # Sub：先用新 revision 换序（shared 提前），再删掉 shared；Super 保持上一步结果。
    res = run(
        h.request(
            "PUT",
            body=put_body(
                "agentos-subordinate",
                targets(("ant_a", "shared"), ("ant_b", "b1")),
                data["revision"],
            ),
        )
    )
    assert res.status_code == 200, res.text
    candidate_cfg = GatewayConfig.load(h.candidate)
    assert candidate_cfg.aliases["agentos-subordinate"].targets == (
        ("ant_a", "shared"),
        ("ant_b", "b1"),
    )

    res = run(
        h.request(
            "PUT",
            body=put_body(
                "agentos-subordinate",
                targets(("ant_b", "b1"),),
                res.json()["revision"],
            ),
        )
    )
    assert res.status_code == 200, res.text
    candidate_cfg = GatewayConfig.load(h.candidate)
    assert candidate_cfg.aliases["agentos-subordinate"].targets == (("ant_b", "b1"),)
    assert candidate_cfg.aliases["agentos-superior"].targets == (
        ("ant_b", "b1"),
        ("ant_a", "a1"),
        ("ant_a", "a2"),
    )
    assert candidate_cfg.aliases["other"].targets == (("ant_a", "a1"),)
    assert h.live_bytes == before_live


def test_pure_reorder_makes_diff_changed_and_reports_before_after(tmp_path):
    h = PoolHarness(tmp_path)
    initial = run(h.request("GET", path="/admin/model-config"))
    assert initial.status_code == 200
    assert initial.json()["diff"] == {
        "providers": [],
        "aliases": [],
        "changed": False,
    }

    res = run(
        h.request(
            "PUT",
            body=put_body(
                "agentos-superior",
                targets(("ant_a", "a2"), ("ant_a", "a1")),
                h.revision(),
            ),
        )
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["diff"]["changed"] is True
    entry = next(
        row for row in data["diff"]["aliases"] if row["name"] == "agentos-superior"
    )
    assert entry["added"] == []
    assert entry["removed"] == []
    assert entry["reordered"] is True
    assert entry["before"] == [
        {"provider": "ant_a", "model": "a1"},
        {"provider": "ant_a", "model": "a2"},
    ]
    assert entry["after"] == [
        {"provider": "ant_a", "model": "a2"},
        {"provider": "ant_a", "model": "a1"},
    ]
    # 差异视图不能借 provider/model 之外的内容泄密。
    text = res.text
    assert "ANT_A_KEY" not in text
    assert "base_url" not in text
    assert "127.0.0.1:9" not in text


def test_shared_alias_anchor_is_copy_on_write(tmp_path):
    h = PoolHarness(tmp_path, source_text=ANCHOR_YAML)
    raw_before = yaml.safe_load(h.candidate.read_text(encoding="utf-8"))
    assert (
        raw_before["model_aliases"]["agentos-superior"]
        is raw_before["model_aliases"]["agentos-subordinate"]
    )

    res = run(
        h.request(
            "PUT",
            body=put_body(
                "agentos-superior",
                targets(("ant_b", "b1"), ("ant_a", "a1")),
                h.revision(),
            ),
        )
    )

    assert res.status_code == 200, res.text
    candidate_cfg = GatewayConfig.load(h.candidate)
    assert candidate_cfg.aliases["agentos-superior"].targets == (
        ("ant_b", "b1"),
        ("ant_a", "a1"),
    )
    # 锚点共享的另外两个 alias 必须保持原顺序/原值。
    assert candidate_cfg.aliases["agentos-subordinate"].targets == (
        ("ant_a", "a1"),
        ("ant_b", "b1"),
    )
    assert candidate_cfg.aliases["other"].targets == (
        ("ant_a", "a1"),
        ("ant_b", "b1"),
    )
    raw = yaml.safe_load(h.candidate.read_text(encoding="utf-8"))
    assert raw["model_aliases"]["agentos-subordinate"] == ["ant_a/a1", "ant_b/b1"]
    assert raw["model_aliases"]["other"] == ["ant_a/a1", "ant_b/b1"]


@pytest.mark.parametrize(
    ("pool", "pool_targets", "status", "needle"),
    [
        ("agentos-superior", [], 422, "非空"),
        (
            "agentos-superior",
            targets(("ant_a", "a1"), ("ant_a", "a1")),
            422,
            "重复",
        ),
        ("agentos-superior", targets(("nope", "a1")), 404, "未知 provider"),
        ("agentos-superior", targets(("ant_a", "nope")), 404, "模型不存在"),
        ("agentos-superior", targets(("openai_x", "o1")), 422, "Anthropic"),
        ("not-a-pool", targets(("ant_a", "a1")), 404, "未知模型池"),
        ("", targets(("ant_a", "a1")), 422, "pool"),
        (
            "agentos-superior",
            [{"provider": "ant_a", "model": "a1", "extra": 1}],
            422,
            "恰好包含",
        ),
    ],
    ids=[
        "empty-pool",
        "duplicate",
        "unknown-provider",
        "unknown-model",
        "non-anthropic-adapter",
        "unknown-pool",
        "blank-pool",
        "extra-target-key",
    ],
)
def test_invalid_pool_targets_are_rejected_without_writing(
    tmp_path, pool, pool_targets, status, needle
):
    h = PoolHarness(tmp_path)
    before_candidate = h.candidate_bytes
    before_live = h.live_bytes

    res = run(
        h.request(
            "PUT",
            body=put_body(pool, pool_targets, h.revision()),
        )
    )

    assert res.status_code == status, res.text
    assert needle in res.json()["detail"]
    assert h.candidate_bytes == before_candidate
    assert h.live_bytes == before_live


def test_targets_must_be_a_non_empty_list_and_no_extra_body_keys(tmp_path):
    h = PoolHarness(tmp_path)
    before = h.candidate_bytes
    revision = h.revision()

    for body in (
        {"pool": "agentos-superior", "targets": "ant_a/a1", "revision": revision},
        {
            "pool": "agentos-superior",
            "targets": targets(("ant_a", "a1")),
            "revision": revision,
            "path": "/tmp/evil.yaml",
        },
        {
            "pool": "agentos-superior",
            "targets": targets(("ant_a", "a1")),
        },
    ):
        res = run(h.request("PUT", body=body))
        assert res.status_code == 422, res.text
        assert h.candidate_bytes == before


def test_stale_revision_is_409_and_never_overwrites(tmp_path):
    h = PoolHarness(tmp_path)
    stale = h.revision()
    before_live = h.live_bytes
    h.candidate.write_text(
        h.candidate.read_text(encoding="utf-8") + "\n# other writer\n",
        encoding="utf-8",
    )
    after_other = h.candidate_bytes

    res = run(
        h.request(
            "PUT",
            body=put_body(
                "agentos-superior",
                targets(("ant_b", "b1"), ("ant_a", "a1")),
                stale,
            ),
        )
    )

    assert res.status_code == 409
    assert "revision 冲突" in res.json()["detail"]
    assert h.candidate_bytes == after_other
    assert h.live_bytes == before_live


def test_cross_origin_and_non_json_pool_writes_are_rejected(tmp_path):
    h = PoolHarness(tmp_path)
    body = put_body("agentos-superior", targets(("ant_a", "a1")), h.revision())

    res = run(
        h.request("PUT", body=body, headers={"Origin": "http://evil.example"})
    )
    assert res.status_code == 403
    assert "跨源" in res.json()["detail"]

    res = run(
        h.request(
            "PUT",
            content=json.dumps(body).encode(),
            headers={"Content-Type": "text/plain"},
        )
    )
    assert res.status_code == 415
    assert "application/json" in res.json()["detail"]

    # 同源正常放行，证明上面的 403 不是「有 Origin 就拒」。
    res = run(
        h.request("PUT", body=body, headers={"Origin": "http://testserver"})
    )
    assert res.status_code == 200, res.text


# --------------------------------------------------------------------------- 路由消费


W5H = WindowSpec("5h", 18000, 1000.0, "rolling")


def provider(
    pid: str,
    *,
    tier: int = 99,
    billing: str = "plan",
    windows: tuple[WindowSpec, ...] = (W5H,),
    priority: int = 0,
) -> ProviderSpec:
    return ProviderSpec(
        id=pid,
        adapter="anthropic",
        base_url="http://x",
        api_key_env="K",
        cache_domain=f"dom_{pid}",
        billing=billing,
        priority=priority,
        tier=tier,
        models={
            "m": ModelSpec(
                name="m",
                capabilities=frozenset({"tool_calling"}),
                context=200_000,
            )
        },
        windows=tuple(windows),
    )


def build_router(tmp_path, providers, aliases, recovery_min_dwell_s=300.0):
    cfg = GatewayConfig(
        providers={p.id: p for p in providers},
        aliases={
            name: AliasSpec(name, tuple(members))
            for name, members in aliases.items()
        },
        control=replace(GatewayConfig().control, recovery_min_dwell_s=recovery_min_dwell_s),
    )
    ledger = Ledger(tmp_path / "router.db")
    quota = QuotaManager(ledger)
    for p in providers:
        quota.register(p)
    affinity = AffinityStore()
    breaker = Breaker(failure_threshold=3, cooldown_s=60.0)
    return cfg, Router(cfg, quota, affinity, breaker), ledger


def request(alias: str, session: str = "s1", est: float = 1.0) -> GatewayRequest:
    return GatewayRequest(
        model_alias=alias,
        session_id=session,
        required_capabilities=frozenset(),
        estimated_usage=est,
        protocol="anthropic",
    )


def test_role_alias_uses_pool_order_while_normal_alias_keeps_tier(tmp_path):
    assert set(ROLE_POOL_ALIASES) == {"agentos-superior", "agentos-subordinate"}
    # 列表顺序 = first, second；tier 顺序恰好相反（second 更优先）。
    first = provider("first", tier=2)
    second = provider("second", tier=1)
    cfg, router, _ledger = build_router(
        tmp_path,
        [first, second],
        {
            "agentos-superior": [("first", "m"), ("second", "m")],
            "smart": [("first", "m"), ("second", "m")],
        },
    )

    role = router.select(request("agentos-superior", "role-1"), now=time.time())
    assert role.provider.id == "first", role.reason

    normal = router.select(request("smart", "normal-1"), now=time.time())
    assert normal.provider.id == "second", normal.reason


def test_healthy_sticky_session_is_not_moved_by_pool_reorder(tmp_path):
    first = provider("first", tier=2)
    second = provider("second", tier=1)
    cfg, router, _ledger = build_router(
        tmp_path,
        [first, second],
        {"agentos-superior": [("first", "m"), ("second", "m")]},
    )
    now = time.time()

    d1 = router.select(request("agentos-superior", "sticky-1"), now=now)
    assert d1.provider.id == "first"
    assert d1.stuck_to_session is False

    # 改顺序后，新会话按新顺序；已绑定且健康的会话仍粘在原渠道。
    cfg.aliases["agentos-superior"] = AliasSpec(
        "agentos-superior", (("second", "m"), ("first", "m"))
    )
    router = Router(cfg, router.quota, router.affinity, router.breaker)
    d2 = router.select(request("agentos-superior", "sticky-1"), now=now + 1)
    assert d2.provider.id == "first"
    assert d2.stuck_to_session is True

    d3 = router.select(request("agentos-superior", "sticky-2"), now=now + 1)
    assert d3.provider.id == "second"


def test_disabled_role_members_are_skipped(tmp_path):
    first = provider("first", tier=1)
    second = provider("second", tier=2)
    cfg, router, ledger = build_router(
        tmp_path,
        [first, second],
        {"agentos-superior": [("first", "m"), ("second", "m")]},
    )
    ledger.set_provider_disabled("first", True)

    d = router.select(request("agentos-superior"), now=time.time())
    assert d.provider.id == "second", d.reason


def test_payg_at_top_does_not_steal_a_healthy_plan(tmp_path):
    cash = provider("cash", billing="payg", windows=())
    plan = provider("plan", billing="plan", tier=5)
    cfg, router, _ledger = build_router(
        tmp_path,
        [cash, plan],
        {"agentos-superior": [("cash", "m"), ("plan", "m")]},
    )

    d = router.select(request("agentos-superior"), now=time.time())
    assert d.provider.id == "plan", d.reason
    assert "payg" not in d.reason


def test_multiple_payg_members_follow_pool_order_only_after_legal_fallback(tmp_path):
    plan = provider(
        "plan", billing="plan", windows=(WindowSpec("5h", 18000, 10.0, "rolling"),)
    )
    pay1 = provider("pay1", billing="payg", windows=(), tier=9)
    pay2 = provider("pay2", billing="payg", windows=(), tier=1)
    cfg, router, ledger = build_router(
        tmp_path,
        [plan, pay1, pay2],
        {
            "agentos-superior": [
                ("plan", "m"),
                ("pay1", "m"),
                ("pay2", "m"),
            ]
        },
    )
    # Plan 仍有额度：PAYG 一步都不能上（即使 pay2 的 tier 更优）。
    fresh = router.select(request("agentos-superior", "fresh"), now=time.time())
    assert fresh.provider.id == "plan", fresh.reason

    # Plan 额度耗尽后，兜底合法触发；角色池按列表顺序取 pay1，而不是 tier 更优的 pay2。
    ledger.record("plan", 100.0)
    fallback = router.select(request("agentos-superior", "fallback", est=5.0), now=time.time())
    assert fallback.provider.id == "pay1", fallback.reason
    assert "payg-fallback" in fallback.reason


def test_super_and_sub_do_not_overwrite_each_others_binding(tmp_path):
    """相同 session 分别调用两个角色入口，不能互相覆盖绑定或误记 rebind。"""
    gpt = provider("gpt", tier=1)
    backup = provider("backup", tier=2)
    hy4 = provider("hy4", tier=1)
    cfg, router, _ledger = build_router(
        tmp_path,
        [gpt, backup, hy4],
        {
            "agentos-superior": [("gpt", "m"), ("backup", "m")],
            "agentos-subordinate": [("hy4", "m")],
        },
    )
    now = time.time()
    shared_session = "same-agent-session"

    d1 = router.select(request("agentos-superior", shared_session), now=now)
    assert d1.provider.id == "gpt", d1.reason
    assert d1.stuck_to_session is False

    d2 = router.select(request("agentos-subordinate", shared_session), now=now + 1)
    assert d2.provider.id == "hy4", d2.reason
    assert not d2.reason.startswith("rebind-from"), (
        f"sub 换的是自己的绑定，不该记成 super 的 rebind：{d2.reason}"
    )

    rebinds_before = router.rebinds
    d3 = router.select(request("agentos-superior", shared_session), now=now + 2)
    assert d3.provider.id == "gpt", (
        f"super 的粘滞被 sub 覆盖了：{d3.reason}"
    )
    assert d3.stuck_to_session is True, d3.reason
    assert router.rebinds == rebinds_before, "super 没换渠道，不该记 rebind"


def test_degraded_session_returns_to_the_preferred_pool_member(tmp_path):
    """首选停用时降级，解除停用且过了最小粘滞后同一会话回切。"""
    first = provider("first", tier=1)
    second = provider("second", tier=2)
    cfg, router, ledger = build_router(
        tmp_path,
        [first, second],
        {"agentos-superior": [("first", "m"), ("second", "m")]},
    )
    now = time.time()

    # ① 首选不可准入（人工停用）⇒ 会话降级到 second，并记下降级标记与起点。
    ledger.set_provider_disabled("first", True)
    d1 = router.select(request("agentos-superior", "sess-1"), now=now)
    assert d1.provider.id == "second", d1.reason
    key = scope_key("sess-1", "agentos-superior")
    assert router.affinity.get(key, now).degraded is True
    assert router.affinity.get(key, now).degraded_since == pytest.approx(now)

    # ② 首选恢复但仍在 dwell 内 ⇒ 继续粘滞，不考察更靠前的成员。
    ledger.set_provider_disabled("first", False)
    d2 = router.select(request("agentos-superior", "sess-1"), now=now + 299)
    assert d2.provider.id == "second", d2.reason
    assert "recovery-dwell remaining=1.0s" in d2.reason
    assert router.affinity.get(key, now + 299).degraded_since == pytest.approx(now)

    # ③ 超过 dwell ⇒ 这条会话回池，并清空降级状态。
    d3 = router.select(request("agentos-superior", "sess-1"), now=now + 301)
    assert d3.provider.id == "first", (
        f"首选已恢复，降级会话仍粘在低档（会一直不花 gpt 额度）：{d3.reason}"
    )
    recovered = router.affinity.get(key, now + 301)
    assert recovered.degraded is False
    assert recovered.degraded_since is None


def test_sticky_on_the_preferred_member_is_never_displaced(tmp_path):
    """负控：本来就在首选上的会话，不会被「让位」逻辑搬走。"""
    first = provider("first", tier=1)
    second = provider("second", tier=2)
    cfg, router, _ledger = build_router(
        tmp_path,
        [first, second],
        {"agentos-superior": [("first", "m"), ("second", "m")]},
    )
    now = time.time()
    d1 = router.select(request("agentos-superior", "sess-2"), now=now)
    assert d1.provider.id == "first"
    assert router.affinity.get(
        scope_key("sess-2", "agentos-superior"), now
    ).degraded is False

    rebinds_before = router.rebinds
    d2 = router.select(request("agentos-superior", "sess-2"), now=now + 1)
    assert d2.provider.id == "first"
    assert d2.stuck_to_session is True
    assert router.rebinds == rebinds_before


@pytest.mark.parametrize("block", ["disabled", "quota", "breaker", "half_open"])
def test_recovery_does_not_displace_sticky_when_preferred_is_not_ready(tmp_path, block):
    first, second = provider("first"), provider("second")
    cfg, router, ledger = build_router(
        tmp_path, [first, second],
        {"agentos-superior": [("first", "m"), ("second", "m")]},
        recovery_min_dwell_s=0,  # Exercise recovery gates, not the dwell short-circuit.
    )
    now = time.time()
    ledger.set_provider_disabled("first", True)
    assert router.select(request("agentos-superior"), now=now).provider.id == "second"
    if block != "disabled":
        ledger.set_provider_disabled("first", False)
    if block == "quota":
        ledger.record("first", 1001, now=now)
    elif block in {"breaker", "half_open"}:
        router.breaker.open_for("first", 60, now)
    check_at = now + (61 if block == "half_open" else 1)
    decision = router.select(request("agentos-superior"), now=check_at)
    assert decision.provider.id == "second"
    assert decision.stuck_to_session
    assert not router.breaker.probe_held("first", check_at)


def test_recovery_uses_quantum_gate_before_displacing_a_healthy_binding(tmp_path):
    first = replace(provider("first"), activation_quantum=0.2, fragment_floor=0.5)
    second = provider("second")
    cfg, router, ledger = build_router(
        tmp_path, [first, second],
        {"agentos-superior": [("first", "m"), ("second", "m")]},
        recovery_min_dwell_s=0,
    )
    # 额度准入与量化门槛分开验证，不让生命周期提前挡住 first；
    # dwell=0 让本例只考察量化门槛。
    cfg.control = replace(cfg.control, drain_headroom=0, recover_headroom=0)
    router = Router(cfg, router.quota, router.affinity, router.breaker)
    now = time.time()
    ledger.set_provider_disabled("first", True)
    assert router.select(request("agentos-superior"), now=now).provider.id == "second"
    ledger.set_provider_disabled("first", False)
    ledger.record("first", 950, now=now)
    ledger.record("second", 950, now=now)
    assert router._admissible(first, first.models["m"], request("agentos-superior"),
                              now + 1, new_session=True)[0]
    decision = router.select(request("agentos-superior"), now=now + 1)
    assert decision.provider.id == "second"
    assert decision.stuck_to_session


def test_due_preferred_probe_can_recover_a_degraded_session(tmp_path):
    first, second = provider("first"), provider("second")
    _, router, _ = build_router(
        tmp_path, [first, second],
        {"agentos-superior": [("first", "m"), ("second", "m")]},
        recovery_min_dwell_s=0,
    )
    now = time.time()
    router.breaker.open_for("first", 60, now)
    assert router.select(request("agentos-superior"), now=now).provider.id == "second"
    assert router.select(request("agentos-superior"), now=now + 61).stuck_to_session
    probe = router.select(request("agentos-superior"), now=now + 121)
    assert probe.provider.id == "first"
    assert router.breaker.probe_held("first", now + 121)
    router.breaker.record_success("first", 0.01, now=now + 121)
    assert router.select(request("agentos-superior"), now=now + 122).provider.id == "first"


def test_recovery_distinguishes_models_within_one_provider(tmp_path):
    one = provider("one")
    one = replace(one, models={
        "preferred": replace(one.models["m"], name="preferred", context=100),
        "backup": replace(one.models["m"], name="backup", capabilities=frozenset({"tool_calling", "vision"})),
    })
    cfg, router, _ = build_router(
        tmp_path, [one],
        {"agentos-superior": [("one", "preferred"), ("one", "backup")]},
        recovery_min_dwell_s=0,
    )
    now = time.time()
    large = replace(request("agentos-superior"), required_capabilities=frozenset({"vision"}))
    initial = router.select(large, now=now)
    assert initial.model == "backup"
    recovered = router.select(request("agentos-superior"), now=now + 1)
    assert recovered.model == "preferred"
    assert not recovered.stuck_to_session
    assert router.rebinds == 1


# ------------------------------------------------------- 降级回切的最小粘滞时长


def degraded_router(tmp_path, *, recovery_min_dwell_s: float) -> tuple[Router, Ledger, float]:
    """首选暂时停用 ⇒ 同一会话降级到 second；返回时首选已恢复。"""
    first, second = provider("first"), provider("second")
    _cfg, router, ledger = build_router(
        tmp_path, [first, second],
        {"agentos-superior": [("first", "m"), ("second", "m")]},
        recovery_min_dwell_s=recovery_min_dwell_s,
    )
    now = time.time()
    ledger.set_provider_disabled("first", True)
    assert router.select(request("agentos-superior"), now=now).provider.id == "second"
    ledger.set_provider_disabled("first", False)
    return router, ledger, now


def test_degraded_session_keeps_sticky_immediately_after_recovery(tmp_path):
    router, _ledger, now = degraded_router(tmp_path, recovery_min_dwell_s=300.0)
    decision = router.select(request("agentos-superior"), now=now + 1)

    assert decision.provider.id == "second", decision.reason
    assert decision.stuck_to_session is True
    assert "recovery-dwell" in decision.reason
    assert "remaining=299.0s" in decision.reason
    assert decision.reason.isascii(), decision.reason


def test_degraded_session_recovers_after_minimum_dwell(tmp_path):
    router, _ledger, now = degraded_router(tmp_path, recovery_min_dwell_s=300.0)
    # 边界前仍粘滞；刚好到 dwell 才考察更靠前且已可准入的首选。
    before = router.select(request("agentos-superior"), now=now + 299.9)
    assert before.provider.id == "second", before.reason

    recovered = router.select(request("agentos-superior"), now=now + 300.0)
    assert recovered.provider.id == "first", recovered.reason
    assert not recovered.stuck_to_session
    binding = router.affinity.get(
        scope_key("s1", "agentos-superior"), now=now + 300.0
    )
    assert binding.degraded is False and binding.degraded_since is None


def test_zero_dwell_recovers_immediately(tmp_path):
    router, _ledger, now = degraded_router(tmp_path, recovery_min_dwell_s=0.0)
    decision = router.select(request("agentos-superior"), now=now + 1)

    assert decision.provider.id == "first", decision.reason
    assert not decision.stuck_to_session
    assert "recovery-dwell" not in decision.reason
