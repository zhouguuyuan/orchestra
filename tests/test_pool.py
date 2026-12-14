"""Account-pool tests.

Prevent silent degradation rather than only nonworking features:
  * Reading env before inline keys gives every variant the same key, reducing the pool to
    one account while output/dashboard appear healthy without errors.
  * An unchanged cache_domain misreports account switches as no switch.
  * An empty pool falling back to its template uses an unknown account and attributes quota incorrectly.
    The dangerous failure is a correct answer charged to another entity.

Assertions therefore check variant shape and a negative control: put a fake key in the template env,
while every variant must retain its own key.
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


# --------------------------------------------------------------------------- Fixtures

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


# --------------------------------------------------------------------------- Backward compatibility

def test_without_pool_section_nothing_changes(tmp_path, monkeypatch):
    """No pool section preserves exact behavior: template, three alias targets and env-based keys."""
    monkeypatch.setenv("GO_KEY", "sk-from-env")
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(TEMPLATE_YAML, encoding="utf-8")

    cfg = GatewayConfig.load(cfg_path)

    assert sorted(cfg.providers) == ["backup", "go_a", "go_b"]
    assert cfg.pool_file is None
    assert [p.id for p, _ in cfg.candidates("smart")] == ["go_a", "go_b", "backup"]
    assert cfg.api_key(cfg.providers["go_a"]) == "sk-from-env"
    assert cfg.missing_keys() == ["BACKUP_KEY"]


# --------------------------------------------------------------------------- Expansion

def test_expansion_splits_templates_into_one_variant_per_account(tmp_path, monkeypatch):
    monkeypatch.delenv("GO_KEY", raising=False)
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1"), acct("oc2", "sk-2")])

    cfg = GatewayConfig.load(build(tmp_path, accounts))

    # Replace the template rather than append; retaining it would duplicate one quota as two candidates.
    assert "go_a" not in cfg.providers and "go_b" not in cfg.providers
    # Channels outside the pool stay unchanged.
    assert "backup" in cfg.providers
    assert sorted(cfg.providers) == [
        "backup", "go_a__oc1", "go_a__oc2", "go_b__oc1", "go_b__oc2",
    ]
    assert len(cfg.pool_accounts) == 2 and cfg.pool_skipped == 0


def test_each_variant_carries_its_own_key_and_cache_domain(tmp_path, monkeypatch):
    """An unchanged cache_domain would misreport an account switch as unchanged affinity."""
    monkeypatch.setenv("GO_KEY", "sk-should-not-be-used")
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1"), acct("oc2", "sk-2")])

    cfg = GatewayConfig.load(build(tmp_path, accounts))

    assert cfg.api_key(cfg.providers["go_a__oc1"]) == "sk-1"
    assert cfg.api_key(cfg.providers["go_a__oc2"]) == "sk-2"
    domains = {pid: s.cache_domain for pid, s in cfg.providers.items()}
    assert len(set(domains.values())) == len(domains), domains
    assert domains["go_a__oc1"] == "dom_a__oc1"
    # Inherit channel attributes exactly; only id/key/domain differ between variants.
    a1, a2 = cfg.providers["go_a__oc1"], cfg.providers["go_a__oc2"]
    assert a1.base_url == a2.base_url == "https://example.invalid/zen/go"
    assert a1.windows == a2.windows and a1.meter == a2.meter


def test_env_var_does_not_leak_into_variant_keys(tmp_path, monkeypatch):
    """Negative control: env key belongs to the template; variants must use their own.

    Reading env before inline keys would produce sk-from-env twice, silently reducing
    the pool to one account while other assertions still pass.
    """
    monkeypatch.setenv("GO_KEY", "sk-from-env")
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1"), acct("oc2", "sk-2")])

    cfg = GatewayConfig.load(build(tmp_path, accounts))

    keys = {cfg.api_key(s) for s in cfg.providers.values() if s.id.startswith("go_a__")}
    assert keys == {"sk-1", "sk-2"}
    assert "sk-from-env" not in keys
    assert cfg.missing_keys() == ["BACKUP_KEY"], "Inline pool keys must not be counted as missing environment variables"


def test_alias_expands_in_template_order(tmp_path, monkeypatch):
    """Expanded accounts remain grouped by template, preserving original template order."""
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
    assert cfg.pool_skipped == 1, "Retain skipped-entry counts so an empty pool differs from a source with fewer entries"


# --------------------------------------------------------------------------- Failure directions

def test_missing_accounts_file_refuses_to_start(tmp_path):
    """Never silently fall back to template channels using an account unknown to the pool."""
    cfg_path = build(tmp_path, tmp_path / "nope.json")
    with pytest.raises(PoolError, match="does not exist"):
        GatewayConfig.load(cfg_path)


def test_pool_with_no_active_account_refuses_to_start(tmp_path):
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1", status="invalid")])
    with pytest.raises(ConfigError, match="none has status=active"):
        GatewayConfig.load(build(tmp_path, accounts))


def test_unknown_template_provider_is_rejected(tmp_path):
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1")])
    with pytest.raises(ConfigError, match="unknown template provider"):
        GatewayConfig.load(build(tmp_path, accounts, providers="[go_a, nope]"))


def test_duplicate_slug_is_rejected(tmp_path):
    """Duplicate names collide in both id/cache_domain and merge separate quotas."""
    p = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1"), acct("oc1", "sk-2")])
    with pytest.raises(PoolError, match="duplicate slug"):
        load_accounts(p)


@pytest.mark.parametrize("second_key", ["test-key-only", " \ttest-key-only\n"])
def test_duplicate_active_credentials_do_not_create_two_capacities(tmp_path, second_key):
    accounts = write_accounts(
        tmp_path / "acc.json", [acct("oc1", "test-key-only"), acct("oc2", second_key)],
    )
    original = accounts.read_bytes()
    with pytest.raises(PoolError, match="duplicate credential") as exc:
        GatewayConfig.load(build(tmp_path, accounts))
    assert "oc1" in str(exc.value) and "oc2" in str(exc.value)
    assert "test-key-only" not in str(exc.value)
    assert accounts.read_bytes() == original, "Consumers must not silently rewrite the account pool"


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
    assert len(cfg.providers) == 3  # Two protocol legs share one account, plus existing backup.
    assert accounts.read_bytes() == original


@pytest.mark.parametrize("slug", ["中文", "has space", "-leading", "", "x" * 33])
def test_non_ascii_or_malformed_slug_is_rejected(tmp_path, slug):
    """Slugs enter `x-gateway-provider` response headers, which support only latin-1."""
    p = write_accounts(tmp_path / "acc.json", [acct(slug, "sk-1")])
    with pytest.raises(PoolError, match="slug"):
        load_accounts(p)


def test_empty_api_key_is_rejected(tmp_path):
    p = write_accounts(tmp_path / "acc.json", [acct("oc1", "   ")])
    with pytest.raises(PoolError, match="empty api_key"):
        load_accounts(p)


# --------------------------------------------------------------------------- Actual quota isolation

def test_variants_keep_separate_quota_books(tmp_path, monkeypatch):
    """The pool’s central contract: exhausting one account does not affect another.

    A shared ledger would make A’s full 5h usage reject B while both dashboard providers show
    100%, a false steady state before sudden simultaneous exhaustion.
    """
    monkeypatch.delenv("GO_KEY", raising=False)
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1"), acct("oc2", "sk-2")])
    cfg = GatewayConfig.load(build(tmp_path, accounts))

    qm = QuotaManager(Ledger(tmp_path / "l.db"))
    a1 = cfg.providers["go_a__oc1"]
    a2 = cfg.providers["go_a__oc2"]
    qm.register(a1)
    qm.register(a2)

    # Exhaust oc1’s 5h quota, limit 3.0 dollars; default meter=1 means token units,
    # so record directly in quota units at the 3e6-token scale.
    rid = qm.reserve(a1, 3.0e6)
    qm.settle(rid, a1, None, 3.0e6)

    ok_a, why_a = qm.can_reserve(a1, 1.0)
    ok_b, why_b = qm.can_reserve(a2, 1.0)
    assert not ok_a and "window 5h insufficient" in why_a
    assert ok_b, why_b
    assert qm.headroom(a1) < 0.01 and qm.headroom(a2) == 1.0


# ------------------------------------------- Multiple protocol legs share one account quota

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
    """Upstream grants quota per account, not protocol endpoint; same-account legs must share one ledger.

    Separate Go OpenAI/Anthropic ledgers each saw only half of account usage,
    underestimating both and delaying admission closure until upstream HTTP 402.
    Historical go2 readings were Anthropic 0.2566 and OpenAI 0.0000; actual account usage was their sum.

    Negative control: sharing within one account must not merge two separate accounts;
    A exhausting its quota must not affect B.
    """
    monkeypatch.delenv("GO_KEY", raising=False)
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1"), acct("oc2", "sk-2")])
    cfg = GatewayConfig.load(build_two_legs(tmp_path, accounts))

    assert sorted(cfg.providers) == [
        "go_x__oc1", "go_x__oc2", "go_x_cc__oc1", "go_x_cc__oc2",
    ]
    openai_leg = cfg.providers["go_x__oc1"]
    cc_leg = cfg.providers["go_x_cc__oc1"]

    # Ledger key is account slug: same for one account’s protocol legs, different across accounts.
    assert openai_leg.ledger_key == cc_leg.ledger_key == "oc1"
    assert cfg.providers["go_x__oc2"].ledger_key == "oc2"
    # Leg identities remain distinct for affinity/breakers/exclusions/headers/protocol filtering.
    assert openai_leg.id != cc_leg.id
    assert openai_leg.cache_domain != cc_leg.cache_domain
    assert openai_leg.adapter != cc_leg.adapter

    qm = QuotaManager(Ledger(tmp_path / "l.db"))
    for p in cfg.providers.values():
        qm.register(p)

    # Spend the full 5h quota of 3.0 through OpenAI; default meter=1 means token units.
    rid = qm.reserve(openai_leg, 3.0e6)
    qm.settle(rid, openai_leg, None, 3.0e6)

    # 1. The other leg immediately observes it: the repaired contract.
    used = {s.window: s.used for s in qm.snapshots(cc_leg)}
    assert used["5h"] == pytest.approx(3.0e6), "Anthropic leg must observe the 3.0 spent by OpenAI"
    ok_cc, why_cc = qm.can_reserve(cc_leg, 1.0)
    assert not ok_cc and "window 5h" in why_cc, why_cc
    # 2. The other account remains unaffected; account isolation must not collapse.
    ok_other, why_other = qm.can_reserve(cfg.providers["go_x__oc2"], 1.0)
    assert ok_other, why_other
    assert qm.headroom(cfg.providers["go_x__oc2"]) == 1.0


def test_exhausted_marker_is_account_scoped(tmp_path, monkeypatch):
    """Upstream exhaustion is account-wide: after one leg hits 429, the same account’s other leg is unavailable.

    Per-leg tracking would route through another protocol into known exhausted quota,
    making the gate ineffective while resembling ordinary channel fallback.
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
    """Migration criterion: reading through either leg after merging equals the sum previously recorded on both.

    The criterion is not merely an unchanged total: `UPDATE` preserving a text column’s `SUM(amount)` is tautological;
    check mappings: a wrong ledger key immediately changes per-leg readings.
    """
    monkeypatch.delenv("GO_KEY", raising=False)
    accounts = write_accounts(tmp_path / "acc.json", [acct("oc1", "sk-1")])
    cfg = GatewayConfig.load(build_two_legs(tmp_path, accounts))

    led = Ledger(tmp_path / "l.db")
    now = time.time()
    led.record("go_x__oc1", 2.0, now=now - 10)        # Legacy: separate accounting on each leg.
    led.record("go_x_cc__oc1", 5.0, now=now - 10)
    led.record("go_retired__oc1", 1.0, now=now - 10)  # Retired template, account retained.
    led.record("deepseek", 7.0, now=now - 10)         # Single-leg channel must remain unchanged.

    mapping = ledger_key_migration(cfg, led.providers())
    assert mapping == {
        "go_x__oc1": "oc1", "go_x_cc__oc1": "oc1", "go_retired__oc1": "oc1",
    }, mapping

    before = {old: led.usage(old, 0.0, now, now) for old in mapping}
    led.migrate_keys(mapping)

    assert led.usage("oc1", 0.0, now, now) == pytest.approx(sum(before.values()))
    assert led.usage("oc1", 0.0, now, now) == pytest.approx(8.0)
    assert led.usage("deepseek", 0.0, now, now) == pytest.approx(7.0)
    # Idempotency: rerunning is a no-op with no old names left to migrate.
    assert ledger_key_migration(cfg, led.providers()) == {}
