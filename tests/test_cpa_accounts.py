"""CPA account mirroring: additions enter, deletions leave, and inventory constrains the manual layer.

Temporary auth directories and httpx.MockTransport only; no production config or real CPA connections.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import yaml

from orchestra.config import ConfigError, GatewayConfig
from orchestra.cpa_accounts import (
    CpaAccountsError,
    CpaAuthFile,
    derive_codex_prefix,
    eligible_accounts,
    ensure_codex_prefix,
    load_cache,
    load_manual,
    parse_inventory,
    resolve_accounts,
    save_cache,
    save_manual,
)
from orchestra.engine import Gateway


def _write_auth(auth_dir, filename, *, prefix=None, excluded=()):
    auth_dir.mkdir(parents=True, exist_ok=True)
    doc = {"type": "codex", "disabled": False}
    if prefix is not None:
        doc["prefix"] = prefix
    if excluded:
        doc["excluded_models"] = list(excluded)
    (auth_dir / filename).write_text(json.dumps(doc), encoding="utf-8")


# ---------------------------------------------------------- Inventory and eligibility

def test_parse_inventory_uses_basename_and_skips_runtime_only():
    files = parse_inventory({"files": [
        {"name": "a.json", "provider": "codex"},
        {"id": "b.json", "type": "codex", "disabled": True},
        {"id": "runtime", "runtime_only": True},
    ]})
    assert [(f.filename, f.provider, f.disabled) for f in files] == [
        ("a.json", "codex", False),
        ("b.json", "codex", True),
    ]


@pytest.mark.parametrize("name", ["../x.json", "a/b.json", "", None])
def test_parse_inventory_rejects_unsafe_names(name):
    with pytest.raises(CpaAccountsError):
        parse_inventory({"files": [{"name": name, "provider": "codex"}]})


def test_parse_inventory_rejects_duplicate_files():
    with pytest.raises(CpaAccountsError, match="duplicate"):
        parse_inventory({"files": [{"name": "a.json"}, {"name": "a.json"}]})


def test_eligible_requires_routable_prefix_and_respects_exclusions(tmp_path):
    auth = tmp_path / "auth"
    _write_auth(auth, "a.json", prefix="c-a")
    _write_auth(auth, "b.json", prefix="c-b", excluded=["gpt-x"])
    _write_auth(auth, "unmaterialized.json")
    files = [
        CpaAuthFile("a.json", "codex", False),
        CpaAuthFile("b.json", "codex", False),
        CpaAuthFile("unmaterialized.json", "codex", False),
        CpaAuthFile("off.json", "codex", True),
    ]
    _write_auth(auth, "off.json", prefix="c-off")
    assert eligible_accounts(files, auth_dir=auth, provider="codex") == {
        "c-a": "a.json", "c-b": "b.json",
    }
    assert eligible_accounts(files, auth_dir=auth, provider="codex",
                             model="gpt-x") == {"c-a": "a.json"}
    assert eligible_accounts(files, auth_dir=auth, provider="google") == {}


def test_ensure_codex_prefix_uses_platform_api_and_preserves_refreshed_tokens(tmp_path):
    auth = tmp_path / "auth"
    _write_auth(auth, "new.json")
    target = auth / "new.json"
    calls = []

    def handler(request):
        assert request.method == "PATCH"
        assert request.url.path == "/v8/management/credentials/fields"
        assert request.headers["authorization"] == "Bearer fake-key"
        body = json.loads(request.content)
        assert body == {"name": "new.json", "prefix": derive_codex_prefix("new.json")}
        calls.append(body)
        # Simulate CPA refreshing credentials just before the metadata update: the gateway may submit only the prefix,
        # never overwrite the platform's new token with its old file snapshot.
        target.write_text(json.dumps({"type": "codex", "prefix": body["prefix"],
            "access_token": "new-at", "refresh_token": "new-rt"}))
        return httpx.Response(200, json={"status": "ok"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            kwargs = dict(base_url="http://cpa.test", management_key="fake-key",
                          auth_dir=auth, filename="new.json")
            prefix = await ensure_codex_prefix(client, **kwargs)
            assert prefix == derive_codex_prefix("new.json")
            assert await ensure_codex_prefix(client, **kwargs) == prefix

    asyncio.run(run())
    assert len(calls) == 1
    assert json.loads(target.read_text())["refresh_token"] == "new-rt"


@pytest.mark.parametrize("status", [403, 404, 500, 200])
def test_failed_or_unpersisted_prefix_registration_does_not_write_file(tmp_path, status):
    auth = tmp_path / "auth"
    _write_auth(auth, "new.json")
    target = auth / "new.json"
    before = target.read_bytes()

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(status, json={"status": "ok"})
        )) as client:
            with pytest.raises(CpaAccountsError):
                await ensure_codex_prefix(client, base_url="http://cpa.test",
                    management_key="fake-key", auth_dir=auth, filename="new.json")

    asyncio.run(run())
    assert target.read_bytes() == before


def test_ensure_codex_prefix_rejects_symlink(tmp_path):
    auth = tmp_path / "auth"
    auth.mkdir()
    real = tmp_path / "real.json"
    real.write_text(json.dumps({"type": "codex"}), encoding="utf-8")
    (auth / "link.json").symlink_to(real)

    async def run():
        async with httpx.AsyncClient(trust_env=False) as client:
            with pytest.raises(CpaAccountsError, match="symlink"):
                await ensure_codex_prefix(client, base_url="http://cpa.test",
                    management_key="fake-key", auth_dir=auth, filename="link.json")

    asyncio.run(run())


def test_eligible_rejects_prefix_collision(tmp_path):
    auth = tmp_path / "auth"
    _write_auth(auth, "a.json", prefix="c-same")
    _write_auth(auth, "b.json", prefix="c-same")
    with pytest.raises(CpaAccountsError, match="points to both"):
        eligible_accounts(
            [CpaAuthFile("a.json", "codex", False),
             CpaAuthFile("b.json", "codex", False)],
            auth_dir=auth, provider="codex",
        )


def test_resolve_drops_manual_account_removed_from_cpa():
    effective, dropped = resolve_accounts(
        {"manual": "gone.json", "keep": "keep.json"},
        {"mirror": "mirror.json"},
        {"keep.json", "mirror.json"},
    )
    assert effective == {"keep": "keep.json", "mirror": "mirror.json"}
    assert dropped == {"manual": "gone.json"}


def test_resolve_keeps_manual_when_never_synced():
    effective, dropped = resolve_accounts({"manual": "x.json"}, {}, None)
    assert effective == {"manual": "x.json"}
    assert dropped == {}


# ---------------------------------------------------------- Cache and manual files

def test_cache_roundtrip(tmp_path):
    path = tmp_path / "cache.json"
    save_cache(path, {"codex": {"c-a": "a.json"}},
               {"codex": {"a.json"}}, now=1.5)
    groups, usable = load_cache(path)
    assert groups == {"codex": {"c-a": "a.json"}}
    assert usable == {"codex": {"a.json"}}
    assert (path.stat().st_mode & 0o777) == 0o600


def test_manual_roundtrip_and_validation(tmp_path):
    path = tmp_path / "manual.json"
    save_manual(path, {"codex": {"c-a": "a.json"}})
    assert load_manual(path) == {"codex": {"c-a": "a.json"}}
    path.write_text(json.dumps({"version": 1, "groups": {"codex": {"../x": "a.json"}}}))
    with pytest.raises(CpaAccountsError):
        load_manual(path)


# ---------------------------------------------------------- Configuration

def _cfg(tmp_path, *, accounts=None, discover=True, extra=None):
    spec = {
        "adapter": "anthropic",
        "base_url": "http://cpa.test",
        "api_key_env": "FAKE_KEY",
        "cache_domain": "codex",
        "billing": "plan",
        "tier": 1,
        "usage": {
            "format": "cpa_management",
            "auth_file": str(tmp_path / "management.key"),
            "window_map": {"primary": "5h"},
        },
        "models": {"gpt-x": {}},
        "cliproxy": {"group": "codex", "accounts": accounts or {}},
    }
    if discover:
        spec["cliproxy"]["discover"] = {"provider": "codex"}
    raw = {"providers": {"cpa": spec},
           "model_aliases": {"smart": ["cpa/gpt-x"]}}
    if extra:
        raw.update(extra)
    path = tmp_path / "providers.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path


def test_discover_allows_empty_accounts(tmp_path):
    cfg = GatewayConfig.load(_cfg(tmp_path))
    cp = cfg.providers["cpa"].cliproxy
    assert cp.accounts == {}
    assert cp.discover.provider == "codex"
    assert cfg.cpa_accounts_file == str(tmp_path / "cpa-accounts.manual.json")


def test_discover_requires_management_key_file(tmp_path):
    path = _cfg(tmp_path)
    raw = yaml.safe_load(path.read_text())
    del raw["providers"]["cpa"]["usage"]["auth_file"]
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ConfigError, match="usage.auth_file"):
        GatewayConfig.load(path)


def test_same_group_must_share_discovery_rule(tmp_path):
    path = _cfg(tmp_path)
    raw = yaml.safe_load(path.read_text())
    second = json.loads(json.dumps(raw["providers"]["cpa"]))
    second["cache_domain"] = "second"
    second["cliproxy"]["discover"] = {"provider": "antigravity"}
    raw["providers"]["second"] = second
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ConfigError, match="discover"):
        GatewayConfig.load(path)


def test_manual_overlay_is_merged_and_conflicts_rejected(tmp_path):
    manual = tmp_path / "manual.json"
    save_manual(manual, {"codex": {"c-manual": "manual.json"}})
    path = _cfg(
        tmp_path,
        accounts={"c-declared": "declared.json"},
        extra={"settings": {"cpa_accounts_file": str(manual)}},
    )
    cfg = GatewayConfig.load(path)
    assert cfg.providers["cpa"].cliproxy.accounts == {
        "c-declared": "declared.json", "c-manual": "manual.json",
    }

    # Configuration already maps the same prefix to another file; reject during loading.
    save_manual(manual, {"codex": {"c-declared": "manual.json"}})
    with pytest.raises(ConfigError, match="points to both"):
        GatewayConfig.load(path)


# ---------------------------------------------------------- Runtime mirroring

def test_engine_adds_and_removes_accounts(tmp_path):
    (tmp_path / "management.key").write_text("fake-key\n", encoding="utf-8")
    auth = tmp_path / "auth"
    _write_auth(auth, "a.json", prefix="c-a")
    _write_auth(auth, "b.json", prefix="c-b")
    _write_auth(auth, "off.json", prefix="c-off")
    _write_auth(auth, "manual.json", prefix="c-manual")
    state = {"files": [
        {"name": "a.json", "provider": "codex", "disabled": False},
        {"name": "b.json", "provider": "codex", "disabled": False},
        {"name": "off.json", "provider": "codex", "disabled": True},
        # Manual supplement: this provider is outside Codex mirroring, but the file remains in CPA's inventory.
        {"name": "manual.json", "provider": "other", "disabled": False},
    ]}

    async def handler(request):
        if request.method == "PATCH":
            assert request.url.path == "/v8/management/credentials/fields"
            body = json.loads(request.content)
            target = auth / body["name"]
            doc = json.loads(target.read_text())
            doc["prefix"] = body["prefix"]
            target.write_text(json.dumps(doc))
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(200, json={"files": state["files"]})

    cfg = GatewayConfig.load(_cfg(tmp_path, accounts={"c-manual": "manual.json"}))

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            gw = Gateway(cfg, tmp_path / "ledger.db", client=client)
            try:
                spec = cfg.providers["cpa"]
                assert await gw.refresh_cpa_accounts() == {"codex": "ok(2)"}
                assert gw._cpa_accounts(spec) == {
                    "c-a": "a.json",
                    "c-b": "b.json",
                }
                # A manual entry with the wrong provider must no longer enter the Codex pool from this round onward.
                assert gw.cpa_accounts_snapshot()[0]["dropped"] == ["c-manual"]
                # Delete b and disable a: replace the whole mirror; manual entries cannot bypass eligibility filters.
                state["files"] = [
                    {"name": "a.json", "provider": "codex", "disabled": True},
                    {"name": "off.json", "provider": "codex", "disabled": True},
                    {"name": "manual.json", "provider": "other", "disabled": False},
                ]
                assert await gw.refresh_cpa_accounts() == {"codex": "ok(0)"}
                assert gw._cpa_accounts(spec) == {}
                # Delete the manual file too; leave no stale entry.
                state["files"] = [
                    {"name": "a.json", "provider": "codex", "disabled": True},
                    {"name": "off.json", "provider": "codex", "disabled": True},
                ]
                assert await gw.refresh_cpa_accounts() == {"codex": "ok(0)"}
                assert gw._cpa_accounts(spec) == {}
                snapshot = gw.cpa_accounts_snapshot()[0]
                assert snapshot["status"] == "ok(0)"
                assert snapshot["effective"] == []
                assert snapshot["dropped"] == ["c-manual"]

                # Newly signed-in shape without a prefix: the mirror must fill it automatically and use it immediately,
                # without waiting for CPA to restart and materialize it.
                _write_auth(auth, "new.json")
                state["files"] = [
                    {"name": "new.json", "provider": "codex", "disabled": False},
                ]
                assert await gw.refresh_cpa_accounts() == {"codex": "ok(1)"}
                prefix = derive_codex_prefix("new.json")
                assert gw._cpa_accounts(spec) == {prefix: "new.json"}
                assert json.loads(
                    (auth / "new.json").read_text(encoding="utf-8")
                )["prefix"] == prefix
            finally:
                await gw.aclose()

    asyncio.run(run())


def test_declared_account_cannot_override_model_exclusion(tmp_path):
    (tmp_path / "management.key").write_text("fake-key")
    auth = tmp_path / "auth"
    _write_auth(auth, "excluded.json", prefix="c-excluded", excluded=["gpt-x"])
    cfg = GatewayConfig.load(_cfg(tmp_path, accounts={"c-excluded": "excluded.json"}))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"files": [
                {"name": "excluded.json", "provider": "codex", "disabled": False},
            ]})
        )) as client:
            gw = Gateway(cfg, tmp_path / "ledger.db", client=client)
            try:
                assert await gw.refresh_cpa_accounts() == {"codex": "ok(0)"}
                assert gw._cpa_accounts(cfg.providers["cpa"]) == {}
                assert gw.cpa_accounts_snapshot()[0]["dropped"] == ["c-excluded"]
            finally:
                await gw.aclose()

    asyncio.run(run())


def test_periodic_loop_repeats_sync_without_manual_refresh(monkeypatch):
    """The periodic loop repeatedly invokes refresh with account sync, without requiring a manual POST."""
    from types import SimpleNamespace

    import orchestra.app as app_module

    calls = []
    sleeps = []

    class FakeGateway:
        cfg = SimpleNamespace(control=SimpleNamespace(official_refresh_s=300))

        async def refresh_official_quota(self):
            calls.append(len(calls) + 1)
            return {"codex": "ok"}

    async def tick(delay):
        sleeps.append(delay)
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(app_module.asyncio, "sleep", tick)

    async def run():
        with pytest.raises(asyncio.CancelledError):
            await app_module._official_refresh_loop(FakeGateway())

    asyncio.run(run())
    assert calls == [1, 2]
    assert sleeps == [300, 300]
