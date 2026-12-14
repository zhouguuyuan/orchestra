"""Optional mirror-cache failures must not interrupt refresh; explicitly requested writes still fail strictly."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest
import yaml

from orchestra import cpa_accounts as accounts_module
from orchestra.config import GatewayConfig
from orchestra.cpa_accounts import CpaAuthFile, load_cache, save_cache, save_manual
from orchestra.engine import Gateway


def _inject_io_error(monkeypatch, stage):
    def fail(*args, **kwargs):
        raise OSError("synthetic-private-path-and-key")
    owner, name = {
        "mkdir": (Path, "mkdir"),
        "mkstemp": (accounts_module.tempfile, "mkstemp"),
        "write": (accounts_module.json, "dump"),
        "chmod": (accounts_module.os, "chmod"),
        "replace": (accounts_module.os, "replace"),
    }[stage]
    monkeypatch.setattr(owner, name, fail)


@pytest.mark.parametrize("stage", ["mkdir", "mkstemp", "write", "chmod", "replace"])
def test_cache_failure_preserves_previous_file_and_reports_error(tmp_path, monkeypatch, caplog, stage):
    path = tmp_path / "cache.json"
    save_cache(path, {"g": {"old": "old.json"}}, {"g": {"old.json"}}, now=1)
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        _inject_io_error(patch, stage)
        with caplog.at_level(logging.WARNING):
            save_cache(path, {"g": {"new": "new.json"}}, {"g": {"new.json"}}, now=2)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path], "Clean only this attempt’s incomplete temporary file"
    assert load_cache(path) == ({"g": {"old": "old.json"}}, {"g": {"old.json"}})
    assert "OSError" in caplog.text
    assert "synthetic-private-path-and-key" not in caplog.text


@pytest.mark.parametrize("stage", ["mkdir", "mkstemp"])
def test_successful_refresh_invalidates_old_reads_even_if_cache_cannot_be_created(
    tmp_path, monkeypatch, caplog, stage,
):
    auth = tmp_path / "auth"
    auth.mkdir()
    (auth / "new.json").write_text(json.dumps({"prefix": "new"}))
    config = tmp_path / "providers.yaml"
    config.write_text(yaml.safe_dump({"providers": {"cpa": {
        "adapter": "anthropic", "base_url": "http://unused.invalid",
        "api_key_env": "SYNTHETIC_UNUSED", "cache_domain": "synthetic",
        "models": {"m": {}},
        "usage": {"format": "cpa_management", "auth_file": str(tmp_path / "unused.key"),
                  "window_map": {"primary": "5h"}},
        "cliproxy": {"group": "g", "accounts": {}, "discover": {"provider": "codex"}},
    }}, "model_aliases": {"smart": ["cpa/m"]}}))

    async def scenario():
        gateway = Gateway(GatewayConfig.load(config), tmp_path / "ledger.db")
        async def inventory(spec):
            return [CpaAuthFile("new.json", "codex", False)], auth
        monkeypatch.setattr(gateway, "_fetch_cpa_inventory", inventory)
        gateway._cpa_reads[("g", "m")] = object()
        try:
            with monkeypatch.context() as patch:
                _inject_io_error(patch, stage)
                with caplog.at_level(logging.WARNING):
                    result = await gateway.refresh_cpa_accounts()
            assert result == {"g": "ok(1)"}
            assert gateway._cpa_accounts(gateway.cfg.providers["cpa"]) == {"new": "new.json"}
            assert gateway._cpa_reads == {}, "New mirrors must not consume old-account quota readings"
            assert "OSError" in caplog.text
            assert gateway.ledger.stats() == {"charges": 0, "open_reservations": 0}
        finally:
            gateway.events.close()
            await gateway.aclose()
            gateway.ledger.close()
    asyncio.run(scenario())


def test_manual_write_failure_is_not_silenced(tmp_path, monkeypatch):
    path = tmp_path / "manual.json"
    save_manual(path, {"g": {"old": "old.json"}})
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        _inject_io_error(patch, "replace")
        with pytest.raises(OSError):
            save_manual(path, {"g": {"new": "new.json"}})
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]
