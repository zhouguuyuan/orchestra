"""Affinity scopes: aliases within one session must not overwrite each other’s bindings."""

from types import SimpleNamespace

import pytest

from orchestra.router import affinity as affinity_module
from orchestra.router.affinity import AffinityStore, scope_key

SESSION = "sub-shared-42"
SUPERIOR = "agentos-superior"
SUBORDINATE = "agentos-subordinate"
SUP, SUB = scope_key(SESSION, SUPERIOR), scope_key(SESSION, SUBORDINATE)
NUL = "\x00"
CLOCK_NOW = 1_800_000_000.0


@pytest.mark.parametrize("alias", [None, ""])
def test_scope_key_without_alias_keeps_bare_session(alias):
    assert scope_key(SESSION, alias) == scope_key(SESSION) == SESSION


def test_scope_key_separates_aliases_with_nul_before_session():
    keys = {a: scope_key(SESSION, a) for a in (SUPERIOR, SUBORDINATE)}
    assert keys == {a: f"{a}{NUL}{SESSION}" for a in (SUPERIOR, SUBORDINATE)}
    assert keys[SUPERIOR] != keys[SUBORDINATE] and keys[SUPERIOR] != scope_key(SESSION)


def test_two_aliases_on_one_session_do_not_overwrite_bindings():
    store, now = AffinityStore(ttl_s=600.0), CLOCK_NOW
    store.bind(SUP, "super_provider", "dom_super", "model_super", now=now - 5.0)
    store.bind(SUB, "sub_provider", "dom_sub", "model_sub", now=now - 4.0)
    assert (store.get(SUP, now=now - 3.0).provider_id,
            store.get(SUB, now=now - 3.0).provider_id) == ("super_provider", "sub_provider")
    store.rebind(SUB, "sub_provider_v2", "dom_sub_v2", "model_sub_v2", now=now - 2.0)
    assert store.get(SUP, now=now - 1.0).provider_id == "super_provider"
    store.rebind(SUP, "super_provider_v2", "dom_super_v2", "model_super_v2", now=now)
    got = [store.get(k, now=now) for k in (SUP, SUB)]
    assert all(b is not None for b in got)
    assert [(b.session_id, b.provider_id, b.cache_domain, b.model) for b in got] == [
        (SUP, "super_provider_v2", "dom_super_v2", "model_super_v2"),
        (SUB, "sub_provider_v2", "dom_sub_v2", "model_sub_v2")]
    assert store.active_domains(now=now) == {"dom_super_v2": 1, "dom_sub_v2": 1}


def test_snapshot_reports_plain_session_and_separate_alias_without_nul(monkeypatch):
    store, now = AffinityStore(ttl_s=600.0), CLOCK_NOW
    store.bind(SUP, "super_provider", "dom_super", "model_super", now=now - 60.0)
    store.bind(SUB, "sub_provider", "dom_sub", "model_sub", now=now - 30.0)
    store.bind(SESSION, "legacy_provider", "dom_legacy", "model_legacy", now=now - 10.0)
    monkeypatch.setattr(affinity_module, "time", SimpleNamespace(time=lambda: now))
    rows = store.snapshot()
    assert len(rows) == 3
    by_alias = {row["alias"]: row for row in rows}
    assert set(by_alias) == {SUPERIOR, SUBORDINATE, None}
    assert all(row["session_id"] == SESSION and row["session_id"] not in (SUP, SUB)
               for row in rows)
    assert all(NUL not in v for row in rows for v in row.values() if isinstance(v, str))
    assert NUL not in repr(rows)
    for alias, provider, domain, age in (
        (SUPERIOR, "super_provider", "dom_super", 60.0),
        (SUBORDINATE, "sub_provider", "dom_sub", 30.0),
        (None, "legacy_provider", "dom_legacy", 10.0),
    ):
        row = by_alias[alias]
        assert (row["alias"], row["provider"], row["cache_domain"]) == (alias, provider, domain)
        assert row["age_s"] == pytest.approx(age)


def test_bare_session_legacy_calls_remain_compatible(monkeypatch):
    store, now = AffinityStore(ttl_s=600.0), CLOCK_NOW
    bare_key = scope_key(SESSION)
    assert bare_key == SESSION and NUL not in bare_key
    store.bind(bare_key, "legacy_provider", "dom_legacy", "model_legacy", now=now - 20.0)
    store.bind(SUP, "scoped_provider", "dom_scoped", "model_scoped", now=now - 20.0)
    bare = store.get(SESSION, now=now)
    assert (bare.session_id, bare.provider_id) == (SESSION, "legacy_provider")
    assert store.get(SUP, now=now).provider_id == "scoped_provider"
    store.rebind(SESSION, "legacy_provider_v2", "dom_legacy_v2", "model_legacy_v2", now=now)
    assert store.get(SESSION, now=now).provider_id == "legacy_provider_v2"
    assert store.get(SUP, now=now).provider_id == "scoped_provider"
    assert store.active_domains(now=now) == {"dom_legacy_v2": 1, "dom_scoped": 1}
    monkeypatch.setattr(affinity_module, "time", SimpleNamespace(time=lambda: now))
    rows = {row["alias"]: row for row in store.snapshot()}
    assert rows[None]["session_id"] == SESSION and rows[None]["alias"] is None
    assert rows[SUPERIOR]["session_id"] == SESSION and rows[SUPERIOR]["alias"] == SUPERIOR
    assert NUL not in repr(rows)


def test_ttl_expiry_remains_isolated_per_alias():
    ttl_s, start = 100.0, CLOCK_NOW
    store = AffinityStore(ttl_s=ttl_s)
    store.bind(SUP, "stale_superior", "dom_stale_superior", "model_stale", now=start - ttl_s - 1.0)
    store.bind(SUB, "live_subordinate", "dom_live_subordinate", "model_live", now=start - 10.0)
    assert store.get(SUP, now=start) is None
    assert store.get(SUB, now=start).provider_id == "live_subordinate"
    assert store.active_domains(now=start) == {"dom_live_subordinate": 1}
    store.rebind(SUP, "fresh_superior", "dom_fresh_superior", "model_fresh", now=start)
    expiry = start + ttl_s - 9.0
    assert store.get(SUB, now=expiry) is None
    assert store.get(SUP, now=expiry).provider_id == "fresh_superior"
    assert store.active_domains(now=expiry) == {"dom_fresh_superior": 1}
    at_ttl, after_ttl = start + ttl_s, start + ttl_s + 1.0
    assert store.get(SUP, now=at_ttl).provider_id == "fresh_superior"
    assert store.get(SUP, now=after_ttl) is None
    store.bind(SUB, "rebound_subordinate", "dom_rebound_subordinate", "model_rebound", now=after_ttl)
    assert store.get(SUB, now=after_ttl).provider_id == "rebound_subordinate"
    assert store.get(SUP, now=after_ttl) is None
