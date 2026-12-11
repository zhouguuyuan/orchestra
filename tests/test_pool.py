"""账号池测试。

这一层要挡住的是**静默退化**，而不是「功能不工作」：
  · 顺序写反（先读 env 再读内联 key）⇒ 所有变体拿到同一把 key，池子退化成
    一个账号，路由照常出词、看板照常满 —— 不报错。
  · cache_domain 不随账号变 ⇒ 粘滞把「换了账号」记成「没换」。
  · 池子空了静默退回模板 ⇒ 拿一个池子不知道的账号答题，额度记错实体。
    （本仓最忌讳的一类：答对了，但记在别人账上。）

所以断言里除了「变体长什么样」，还有一条**反向**的：给模板的 env 变量塞一把
假 key，变体**必须仍然用它自己的**。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from orchestra.cli import ledger_key_migration
from orchestra.config import ConfigError, GatewayConfig
from orchestra.pool import PoolError, load_accounts
from orchestra.quota.ledger import Ledger
from orchestra.quota.manager import QuotaManager


# --------------------------------------------------------------------------- 夹具

TEMPLATE_YAML = """
providers:
  go_a:
    adapter: openai_compatible
    base_url: https://example.invalid/zen/go
    api_key_env: GO_KEY
    cache_domain: dom_a
    billing: plan
    priority: 80
    windows:
      - {name: 5h, seconds: 18000, limit: 3.0, mode: rolling}
      - {name: 7d, seconds: 604800, limit: 7.5, mode: fixed}
    models:
      m-one: {capabilities: [tool_calling], context: 200000}
  go_b:
    adapter: openai_compatible
    base_url: https://example.invalid/zen/go
    api_key_env: GO_KEY
    cache_domain: dom_b
    billing: plan
    priority: 80
    windows:
      - {name: 5h, seconds: 18000, limit: 3.0, mode: rolling}
    models:
      m-two: {capabilities: [tool_calling], context: 200000}
  backup:
    adapter: openai_compatible
    base_url: https://backup.invalid
    api_key_env: BACKUP_KEY
    cache_domain: dom_backup
    billing: payg
    priority: -100
    models:
      m-one: {capabilities: [tool_calling], context: 100000}

model_aliases:
  smart: [go_a/m-one, go_b/m-two, backup/m-one]
"""


def write_accounts(path: Path, accounts: list[dict]) -> Path:
    path.write_text(
        json.dumps({"version": 1, "accounts": accounts}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def acct(slug: str, key: str, status: str = "active") -> dict:
    return {
        "slug": slug,
        "label": f"opencode-{slug}",
        "workspace_id": f"ws_{slug}",
        "api_key": key,
        "status": status,
    }


def build(tmp_path: Path, accounts_path: Path, providers: str = "[go_a, go_b]") -> Path:
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(
        TEMPLATE_YAML
        + f"\npool:\n  accounts_file: {accounts_path}\n  providers: {providers}\n",
        encoding="utf-8",
    )
    return cfg_path


# --------------------------------------------------------------------------- 向后兼容

def test_without_pool_section_nothing_changes(tmp_path, monkeypatch):
    """没配 pool: 段 ⇒ 逐位不变（模板还在、别名还是三个目标、key 仍读 env）。"""
    monkeypatch.setenv("GO_KEY", "sk-from-env")
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(TEMPLATE_YAML, encoding="utf-8")

    cfg = GatewayConfig.load(cfg_path)

    assert sorted(cfg.providers) == ["backup", "go_a", "go_b"]
    assert cfg.pool_file is None
    assert [p.id for p, _ in cfg.candidates("smart")] == ["go_a", "go_b", "backup"]
    assert cfg.api_key(cfg.providers["go_a"]) == "sk-from-env"
    assert cfg.missing_keys() == ["BACKUP_KEY"]


# --------------------------------------------------------------------------- 展开

def test_expansion_splits_templates_into_one_variant_per_account(tmp_path, monkeypatch):
    monkeypatch.delenv("GO_KEY", raising=False)
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1"), acct("oc2", "sk-2")])

    cfg = GatewayConfig.load(build(tmp_path, accounts))

    # 模板被**替换**掉，不是追加 —— 留着它，一份额度会被当成两条候选。
    assert "go_a" not in cfg.providers and "go_b" not in cfg.providers
    # 不在池里的渠道不受影响。
    assert "backup" in cfg.providers
    assert sorted(cfg.providers) == [
        "backup", "go_a__oc1", "go_a__oc2", "go_b__oc1", "go_b__oc2",
    ]
    assert len(cfg.pool_accounts) == 2 and cfg.pool_skipped == 0


def test_each_variant_carries_its_own_key_and_cache_domain(tmp_path, monkeypatch):
    """cache_domain 不随账号变 ⇒ 粘滞会把「换账号」读成「没换」。"""
    monkeypatch.setenv("GO_KEY", "sk-should-not-be-used")
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1"), acct("oc2", "sk-2")])

    cfg = GatewayConfig.load(build(tmp_path, accounts))

    assert cfg.api_key(cfg.providers["go_a__oc1"]) == "sk-1"
    assert cfg.api_key(cfg.providers["go_a__oc2"]) == "sk-2"
    domains = {pid: s.cache_domain for pid, s in cfg.providers.items()}
    assert len(set(domains.values())) == len(domains), domains
    assert domains["go_a__oc1"] == "dom_a__oc1"
    # 渠道属性逐字继承：变体之间除了 id / key / domain 不该有别的不一样。
    a1, a2 = cfg.providers["go_a__oc1"], cfg.providers["go_a__oc2"]
    assert a1.base_url == a2.base_url == "https://example.invalid/zen/go"
    assert a1.windows == a2.windows and a1.meter == a2.meter


def test_env_var_does_not_leak_into_variant_keys(tmp_path, monkeypatch):
    """反向护栏：env 里那把 key 是**模板**的，变体必须用自己的。

    顺序写反（先 env 后内联）时，这里会看到 sk-from-env 出现两次 —— 池子
    静默退化成一个账号，而所有别的断言仍然全绿。
    """
    monkeypatch.setenv("GO_KEY", "sk-from-env")
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1"), acct("oc2", "sk-2")])

    cfg = GatewayConfig.load(build(tmp_path, accounts))

    keys = {cfg.api_key(s) for s in cfg.providers.values() if s.id.startswith("go_a__")}
    assert keys == {"sk-1", "sk-2"}
    assert "sk-from-env" not in keys
    assert cfg.missing_keys() == ["BACKUP_KEY"], "池里的 key 是内联的，不该再被算成缺环境变量"


def test_alias_expands_in_template_order(tmp_path, monkeypatch):
    """展开后每个模板的账号排在一起，模板之间原有次序不变。"""
    monkeypatch.delenv("GO_KEY", raising=False)
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1"), acct("oc2", "sk-2")])

    cfg = GatewayConfig.load(build(tmp_path, accounts))

    assert [(p.id, m.name) for p, m in cfg.candidates("smart")] == [
        ("go_a__oc1", "m-one"),
        ("go_a__oc2", "m-one"),
        ("go_b__oc1", "m-two"),
        ("go_b__oc2", "m-two"),
        ("backup", "m-one"),
    ]


def test_only_active_accounts_enter_the_pool_and_skips_are_counted(tmp_path, monkeypatch):
    monkeypatch.delenv("GO_KEY", raising=False)
    accounts = write_accounts(
        tmp_path / "acc.json",
        [acct("oc1", "sk-1"), acct("oc2", "sk-2", status="exhausted")],
    )

    cfg = GatewayConfig.load(build(tmp_path, accounts))

    assert [p.id for p, _ in cfg.candidates("smart")] == [
        "go_a__oc1", "go_b__oc1", "backup",
    ]
    assert cfg.pool_skipped == 1, "被跳过的条数必须留痕，否则「池子空了」和「文件本来就少」读数同形"


# --------------------------------------------------------------------------- 失效方向

def test_missing_accounts_file_refuses_to_start(tmp_path):
    """⛔ 不静默退回模板渠道：那等于拿一个池子不知道的账号去答题。"""
    cfg_path = build(tmp_path, tmp_path / "nope.json")
    with pytest.raises(PoolError, match="不存在"):
        GatewayConfig.load(cfg_path)


def test_pool_with_no_active_account_refuses_to_start(tmp_path):
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1", status="invalid")])
    with pytest.raises(ConfigError, match="没有一条 status=active"):
        GatewayConfig.load(build(tmp_path, accounts))


def test_unknown_template_provider_is_rejected(tmp_path):
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1")])
    with pytest.raises(ConfigError, match="未知模板 provider"):
        GatewayConfig.load(build(tmp_path, accounts, providers="[go_a, nope]"))


def test_duplicate_slug_is_rejected(tmp_path):
    """重名 ⇒ id 与 cache_domain 都撞在一起，两份额度会被记成一份。"""
    p = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1"), acct("oc1", "sk-2")])
    with pytest.raises(PoolError, match="slug 重复"):
        load_accounts(p)


@pytest.mark.parametrize("second_key", ["test-key-only", " \ttest-key-only\n"])
def test_duplicate_active_credentials_do_not_create_two_capacities(tmp_path, second_key):
    accounts = write_accounts(
        tmp_path / "acc.json", [acct("oc1", "test-key-only"), acct("oc2", second_key)],
    )
    original = accounts.read_bytes()
    with pytest.raises(PoolError, match="重复凭据") as exc:
        GatewayConfig.load(build(tmp_path, accounts))
    assert "oc1" in str(exc.value) and "oc2" in str(exc.value)
    assert "test-key-only" not in str(exc.value)
    assert accounts.read_bytes() == original, "消费端不能静默重写账号池"


@pytest.mark.parametrize("status", ["invalid", "exhausted"])
@pytest.mark.parametrize("history_first", [False, True])
def test_inactive_duplicate_credentials_preserve_history_without_extra_capacity(
    tmp_path, status, history_first,
):
    entries = [acct("current", "test-key-only"), acct("history", "test-key-only", status)]
    if history_first:
        entries.reverse()
    accounts = write_accounts(tmp_path / "acc.json", entries)
    original = accounts.read_bytes()
    cfg = GatewayConfig.load(build(tmp_path, accounts))
    assert [item.slug for item in cfg.pool_accounts] == ["current"]
    assert cfg.pool_skipped == 1
    assert len(cfg.providers) == 3  # 两条协议腿共用一个账号，另加既有 backup。
    assert accounts.read_bytes() == original


@pytest.mark.parametrize("slug", ["中文", "has space", "-leading", "", "x" * 33])
def test_non_ascii_or_malformed_slug_is_rejected(tmp_path, slug):
    """slug 会进 `x-gateway-provider` 响应头 —— 头只能是 latin-1。"""
    p = write_accounts(tmp_path / "acc.json", [acct(slug, "sk-1")])
    with pytest.raises(PoolError, match="slug"):
        load_accounts(p)


def test_empty_api_key_is_rejected(tmp_path):
    p = write_accounts(tmp_path / "acc.json", [acct("oc1", "   ")])
    with pytest.raises(PoolError, match="api_key 为空"):
        load_accounts(p)


# --------------------------------------------------------------------------- 额度真的分家

def test_variants_keep_separate_quota_books(tmp_path, monkeypatch):
    """池子的全部意义在这一条：一个账号耗尽**不影响**另一个。

    共用一个账本时，A 的 5h 用满会把 B 也判死，而看板上两个 provider 都显示
    100% —— 一个「一直满、然后突然不满」的假平稳。
    """
    monkeypatch.delenv("GO_KEY", raising=False)
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1"), acct("oc2", "sk-2")])
    cfg = GatewayConfig.load(build(tmp_path, accounts))

    qm = QuotaManager(Ledger(tmp_path / "l.db"))
    a1 = cfg.providers["go_a__oc1"]
    a2 = cfg.providers["go_a__oc2"]
    qm.register(a1)
    qm.register(a2)

    # 把 oc1 的 5h 窗花光（limit 3.0 美元；meter 默认 1 ⇒ 单位按 token 算，
    # 所以直接按额度单位记账：3e6 token 级）。
    rid = qm.reserve(a1, 3.0e6)
    qm.settle(rid, a1, None, 3.0e6)

    ok_a, why_a = qm.can_reserve(a1, 1.0)
    ok_b, why_b = qm.can_reserve(a2, 1.0)
    assert not ok_a and "window 5h 不足" in why_a
    assert ok_b, why_b
    assert qm.headroom(a1) < 0.01 and qm.headroom(a2) == 1.0


# ------------------------------------------- 同一个账号的**多条协议腿**共用一份额度

TWO_LEG_YAML = """
providers:
  go_x:
    adapter: openai_compatible
    base_url: https://example.invalid/zen/go
    api_key_env: GO_KEY
    cache_domain: dom_x
    billing: plan
    priority: 80
    windows:
      - {name: 5h, seconds: 18000, limit: 3.0, mode: rolling}
    models:
      m-one: {capabilities: [tool_calling], context: 200000}
  go_x_cc:
    adapter: anthropic
    base_url: https://example.invalid/zen/go
    api_key_env: GO_KEY
    cache_domain: dom_x_cc
    billing: plan
    priority: 80
    windows:
      - {name: 5h, seconds: 18000, limit: 3.0, mode: rolling}
    models:
      m-one: {capabilities: [tool_calling, reasoning], context: 200000}

model_aliases:
  smart: [go_x/m-one]
  smart-cc: [go_x_cc/m-one]
"""


def build_two_legs(tmp_path: Path, accounts_path: Path, providers: str = "[go_x, go_x_cc]") -> Path:
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(
        TWO_LEG_YAML
        + f"\npool:\n  accounts_file: {accounts_path}\n  providers: {providers}\n",
        encoding="utf-8",
    )
    return cfg_path


def test_two_protocol_legs_of_one_account_share_one_quota_book(tmp_path, monkeypatch):
    """⭐⭐ 上游按**账号**给额度，不按协议入口给 —— 同一个账号的两条腿必须共用一本账。

    这就是修的那个缺陷：Go 的 openai 腿与 anthropic 腿各记一份账时，每条腿只看
    得见自己那一半用量 ⇒ **双双低估**、闸门迟迟不关，最后靠上游 402 兜底
    （实测：go2 的 anthropic 腿记 0.2566、openai 腿记 0.0000，真实是两者之和）。

    这一条同时钉住**反向**：不能因为有共享就把两个**账号**也并成一本 ——
    池子的全部意义就是 A 用满不影响 B。
    """
    monkeypatch.delenv("GO_KEY", raising=False)
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1"), acct("oc2", "sk-2")])
    cfg = GatewayConfig.load(build_two_legs(tmp_path, accounts))

    assert sorted(cfg.providers) == [
        "go_x__oc1", "go_x__oc2", "go_x_cc__oc1", "go_x_cc__oc2",
    ]
    openai_leg = cfg.providers["go_x__oc1"]
    cc_leg = cfg.providers["go_x_cc__oc1"]

    # 账本键 = **账号 slug**：同一个账号的两条腿相同，两个账号不同
    assert openai_leg.ledger_key == cc_leg.ledger_key == "oc1"
    assert cfg.providers["go_x__oc2"].ledger_key == "oc2"
    # ⛔ 但**身份**仍是按腿的：粘滞 / 熔断 / 排除集 / 响应头 / 协议过滤都不能合
    assert openai_leg.id != cc_leg.id
    assert openai_leg.cache_domain != cc_leg.cache_domain
    assert openai_leg.adapter != cc_leg.adapter

    qm = QuotaManager(Ledger(tmp_path / "l.db"))
    for p in cfg.providers.values():
        qm.register(p)

    # 从 openai 腿花掉 5h 窗的全部 3.0（meter 默认 1 ⇒ 单位按 token 算）
    rid = qm.reserve(openai_leg, 3.0e6)
    qm.settle(rid, openai_leg, None, 3.0e6)

    # ① 另一条腿立刻看见（这就是修的那条）
    used = {s.window: s.used for s in qm.snapshots(cc_leg)}
    assert used["5h"] == pytest.approx(3.0e6), "anthropic 腿必须看见 openai 腿花掉的 3.0"
    ok_cc, why_cc = qm.can_reserve(cc_leg, 1.0)
    assert not ok_cc and "window 5h" in why_cc, why_cc
    # ② 另一个账号一点都没被牵连（池子的意义，别一起塌掉）
    ok_other, why_other = qm.can_reserve(cfg.providers["go_x__oc2"], 1.0)
    assert ok_other, why_other
    assert qm.headroom(cfg.providers["go_x__oc2"]) == 1.0


def test_exhausted_marker_is_account_scoped(tmp_path, monkeypatch):
    """上游按账号封，不按协议入口封：一条腿撞 429 后，同一账号的另一条腿也不能选。

    记在腿上时，路由下一轮可以经**另一条协议腿**把请求送进已知耗尽的额度里 ——
    闸门形同不存在，而且它长得像「换了个渠道」的正常降级。
    """
    monkeypatch.delenv("GO_KEY", raising=False)
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1")])
    cfg = GatewayConfig.load(build_two_legs(tmp_path, accounts))

    qm = QuotaManager(Ledger(tmp_path / "l.db"))
    for p in cfg.providers.values():
        qm.register(p)

    openai_leg = cfg.providers["go_x__oc1"]
    cc_leg = cfg.providers["go_x_cc__oc1"]
    qm.note_exhausted(openai_leg.ledger_key, "5h", until_ts=time.time() + 600)

    ok, why = qm.can_reserve(cc_leg, 1.0)
    assert not ok and "5h" in why, why


def test_ledger_migration_merges_the_legs_of_one_account(tmp_path, monkeypatch):
    """⭐ 迁移的验收判据：并完之后**从任一条腿读出来**的用量 == 两条腿原先之和。

    ⛔ 判据不是「总额不变」—— `UPDATE` 一个文本列保住 `SUM(amount)` 是恒真的，
    那种核对什么也没验。要验的是**映射对不对**：并错了键，读数立刻对不上。
    """
    monkeypatch.delenv("GO_KEY", raising=False)
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1")])
    cfg = GatewayConfig.load(build_two_legs(tmp_path, accounts))

    led = Ledger(tmp_path / "l.db")
    now = time.time()
    led.record("go_x__oc1", 2.0, now=now - 10)        # 旧世界：两条腿各记各的
    led.record("go_x_cc__oc1", 5.0, now=now - 10)
    led.record("go_retired__oc1", 1.0, now=now - 10)  # 退役模板，账号还在
    led.record("deepseek", 7.0, now=now - 10)         # 单腿渠道：⛔ 不许被碰

    mapping = ledger_key_migration(cfg, led.providers())
    assert mapping == {
        "go_x__oc1": "oc1", "go_x_cc__oc1": "oc1", "go_retired__oc1": "oc1",
    }, mapping

    before = {old: led.usage(old, 0.0, now, now) for old in mapping}
    led.migrate_keys(mapping)

    assert led.usage("oc1", 0.0, now, now) == pytest.approx(sum(before.values()))
    assert led.usage("oc1", 0.0, now, now) == pytest.approx(8.0)
    assert led.usage("deepseek", 0.0, now, now) == pytest.approx(7.0)
    # 幂等：再跑一次是空操作（第二次没有可迁的名字）
    assert ledger_key_migration(cfg, led.providers()) == {}
