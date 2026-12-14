"""Unified execution targets: identity attributes, pool order, HTTP projection and legacy configuration compatibility."""
from __future__ import annotations

import asyncio
import time

import httpx
import yaml
import pytest

from orchestra.config import ConfigError, GatewayConfig


PROVIDERS = {
    "workbuddy_hy4": {
        "adapter": "openai_compatible",
        "base_url": "http://127.0.0.1:19001",
        "protocols": {"anthropic": "http://127.0.0.1:19001"},
        "api_key_env": "WK_KEY",
        "cache_domain": "wk_test",
        "models": {"hy4-preview-f": {"context": 1000}},
    },
    "cliproxy_codex_luna": {
        "adapter": "anthropic",
        "base_url": "http://127.0.0.1:18317",
        "api_key_env": "CPA_KEY",
        "cache_domain": "cpa_test",
        "models": {"gpt-5.6-luna": {"context": 1000}},
    },
}

TARGETS = {
    "wk-hy4": {
        "agent": "claude_code",
        "gateway": "workbuddy",
        "model": "hy4-preview-f",
        "account": {"mode": "configured", "ref": "workbuddy_hy4"},
        "provider": "workbuddy_hy4",
    },
    "hydrogen4": {
        "agent": "agy",
        "gateway": "seatmux",
        "model": "gemini-4-hydrogen-medium",
        "account": {"mode": "auto", "ref": "antigravity"},
        "provider": None,
    },
    "cpa-luna": {
        "agent": "claude_code",
        "gateway": "cpa",
        "model": "gpt-5.6-luna",
        "account": {"mode": "auto", "ref": "cliproxy_codex_luna"},
        "provider": "cliproxy_codex_luna",
    },
}


def _write(tmp_path, **overrides):
    data = {
        "settings": {"env_file": str(tmp_path / "missing.env")},
        "external_sub": {
            "executable": "/usr/bin/true",
            "home": str(tmp_path / "seatmux"),
            "model": "gemini-4-hydrogen-medium",
            "timeout": 300,
        },
        "providers": PROVIDERS,
        "execution_targets": TARGETS,
        "model_pools": {"agentos-subordinate": ["wk-hy4", "hydrogen4", "cpa-luna"]},
        "model_aliases": {"agentos-superior": ["cliproxy_codex_luna/gpt-5.6-luna"]},
    }
    data.update(overrides)
    path = tmp_path / "providers.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    (tmp_path / "missing.env").write_text("")
    return path


def test_canonical_pool_keeps_four_attributes_and_order(tmp_path):
    cfg = GatewayConfig.load(_write(tmp_path))
    assert cfg.model_pools["agentos-subordinate"] == ("wk-hy4", "hydrogen4", "cpa-luna")
    wk = cfg.execution_targets["wk-hy4"]
    assert (wk.agent, wk.gateway, wk.model) == ("claude_code", "workbuddy", "hy4-preview-f")
    assert wk.account_mode == "configured" and wk.account_ref == "workbuddy_hy4"
    hydrogen = cfg.execution_targets["hydrogen4"]
    assert (hydrogen.agent, hydrogen.gateway) == ("agy", "seatmux")
    assert hydrogen.provider is None
    cpa = cfg.execution_targets["cpa-luna"]
    assert (cpa.agent, cpa.gateway) == ("claude_code", "cpa")
    assert cpa.account_ref == "cliproxy_codex_luna"


def test_http_projection_contains_only_http_targets(tmp_path):
    cfg = GatewayConfig.load(_write(tmp_path))
    assert cfg.aliases["agentos-subordinate"].targets == (
        ("workbuddy_hy4", "hy4-preview-f"),
        ("cliproxy_codex_luna", "gpt-5.6-luna"),
    )
    assert cfg.aliases["agentos-target-wk-hy4"].targets == (
        ("workbuddy_hy4", "hy4-preview-f"),
    )
    assert "agentos-target-hydrogen4" not in cfg.aliases
    assert cfg.derived_aliases == frozenset({
        "agentos-subordinate", "agentos-target-wk-hy4", "agentos-target-cpa-luna",
    })


def test_double_writing_sub_alias_is_rejected(tmp_path):
    path = _write(
        tmp_path,
        model_aliases={
            "agentos-superior": ["cliproxy_codex_luna/gpt-5.6-luna"],
            "agentos-subordinate": ["workbuddy_hy4/hy4-preview-f"],
        },
    )
    with pytest.raises(ConfigError, match="conflicts with model_aliases"):
        GatewayConfig.load(path)


def test_legacy_config_without_targets_is_unchanged(tmp_path):
    path = _write(tmp_path, execution_targets=None, model_pools=None)
    cfg = GatewayConfig.load(path)
    assert cfg.execution_targets == {}
    assert cfg.model_pools == {}
    assert cfg.aliases["agentos-superior"].targets == (
        ("cliproxy_codex_luna", "gpt-5.6-luna"),
    )


def test_agy_target_must_reference_hydrogen_and_external_sub(tmp_path):
    bad = {**TARGETS, "hydrogen4": {**TARGETS["hydrogen4"], "model": "gemini-3.8-flash-high"}}
    with pytest.raises(ConfigError, match="gemini-4-hydrogen-medium"):
        GatewayConfig.load(_write(tmp_path, execution_targets=bad))
    path = _write(tmp_path, external_sub=None)
    with pytest.raises(ConfigError, match="external_sub"):
        GatewayConfig.load(path)


def test_canonical_pool_write_uses_target_ids(tmp_path):
    import hashlib

    from orchestra.model_management import ModelCandidateStore, running_snapshot

    path = _write(tmp_path)
    cfg = GatewayConfig.load(path)
    store = ModelCandidateStore(path, source_path=path)
    revision = hashlib.sha256(path.read_bytes()).hexdigest()
    store.replace_pool(
        running_snapshot(cfg),
        "agentos-subordinate",
        ["cpa-luna", "wk-hy4", "hydrogen4"],
        revision,
    )
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["model_pools"]["agentos-subordinate"] == [
        "cpa-luna", "wk-hy4", "hydrogen4",
    ]
    assert "agentos-subordinate" not in data["model_aliases"]
    reloaded = GatewayConfig.load(path)
    assert reloaded.aliases["agentos-subordinate"].targets == (
        ("cliproxy_codex_luna", "gpt-5.6-luna"),
        ("workbuddy_hy4", "hy4-preview-f"),
    )


@pytest.mark.parametrize("protocol,stream", [("messages", False), ("messages", True),
                                           ("chat/completions", False)])
def test_mixed_pool_http_cannot_silently_skip_native_target(tmp_path, monkeypatch, protocol, stream):
    from orchestra.app import create_app
    cfg = GatewayConfig.load(_write(tmp_path))
    assert cfg.uses_native_backend("agentos-subordinate")
    assert not cfg.uses_native_backend("agentos-target-cpa-luna")
    assert not cfg.uses_native_backend("agentos-superior")
    cfg.model_pools["agentos-subordinate"] = ("hydrogen4", "cpa-luna")
    from orchestra.native_messages import NativeSession

    async def unavailable(self, body):
        return {"type": "error", "error": {"code": "native_test_unavailable", "message": "Native target not ready"}}

    monkeypatch.setattr(NativeSession, "start", unavailable)
    app = create_app(cfg, tmp_path / "ledger.db")
    gw = app.state.gateway
    monkeypatch.setattr(gw.router, "select", lambda *a: pytest.fail("must not route a partial pool"))

    async def check():
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post("/v1/" + protocol, json={
                    "model": "agentos-subordinate", "messages": [{"role": "user", "content": "task"}],
                    "max_tokens": 10, "stream": stream,
                })
                assert response.status_code == (503 if protocol == "messages" else 400)
                assert response.json()["error"]["type"] == (
                    "native_test_unavailable" if protocol == "messages" else "unsupported_protocol")
                assert response.headers["x-gateway-request-id"]
                models = (await client.get("/v1/models")).json()["data"]
                assert "agentos-subordinate" in {m["id"] for m in models}
                assert "agentos-target-cpa-luna" in {m["id"] for m in models}
        finally:
            await gw.aclose()
    asyncio.run(check())


def test_complete_cli_path_reads_live_admission_and_executes_native_task_once(tmp_path, monkeypatch, capsys):
    import io
    import json
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    from orchestra import cli, sub_pool
    from orchestra.app import create_app

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "input.txt").write_text("Actual file task")
    native = tmp_path / "fake-seatmux"
    native.write_text('''#!/usr/bin/env python3
import json,pathlib,sys
assert sys.argv[1:5] == ['--home', str(pathlib.Path.cwd().parent/'seatmux'), 'run', '--agent']
assert '--account' in sys.argv and sys.argv[sys.argv.index('--account')+1]=='auto'
assert sys.stdin.read()=='Read input.txt without changing source'
p=pathlib.Path('calls.txt')
p.write_text((p.read_text() if p.exists() else '')+'native\\n')
print(json.dumps({'status':'success','agent':'antigravity','model':'gemini-4-hydrogen-medium',
                  'native_exit_code':0,'account':'fixture-account','response':pathlib.Path('input.txt').read_text()}))
''')
    native.chmod(0o700)
    cfg = GatewayConfig.load(_write(tmp_path, external_sub={
        "executable": str(native), "home": str(tmp_path / "seatmux"),
        "model": "gemini-4-hydrogen-medium", "timeout": 30,
    }))
    monkeypatch.setenv("WK_KEY", "synthetic")
    monkeypatch.setenv("CPA_KEY", "synthetic")
    app = create_app(cfg, tmp_path / "ledger.db")
    app.state.gateway.ledger.set_provider_disabled("workbuddy_hy4", True)
    # Use real ASGI admission; replace network transport only, not selection/execution.
    with TestClient(app) as client:
        def get(url, **kwargs):
            assert url == "http://127.0.0.1:8000/admin/sub-admission"
            assert kwargs == {"timeout": 5, "trust_env": False}
            return client.get("/admin/sub-admission")
        monkeypatch.setattr(sub_pool.httpx, "get", get)
        monkeypatch.setattr(cli, "_load", lambda _: cfg)
        monkeypatch.setattr(cli.sys, "stdin", io.StringIO("Read input.txt without changing source"))
        args = SimpleNamespace(status=False, model=None, cwd=str(workspace), timeout=30,
                               gateway_url="http://127.0.0.1:8000")
        assert cli.cmd_sub(args) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["target_id"] == "hydrogen4"
        assert result["response"] == "Actual file task"
        assert result["selected_account"] == "fixture-account"
        assert result["native_exit_code"] == result["seatmux_exit_code"] == 0
        assert (workspace / "calls.txt").read_text() == "native\n"
        assert app.state.gateway.stats()["total_requests"] == 0


def test_task_admission_uses_live_gates_without_taking_probe_or_running_cli(tmp_path, monkeypatch):
    from orchestra.app import create_app
    cfg = GatewayConfig.load(_write(tmp_path))
    monkeypatch.setenv("WK_KEY", "synthetic")
    monkeypatch.setenv("CPA_KEY", "synthetic")
    app = create_app(cfg, tmp_path / "ledger.db")
    gw = app.state.gateway
    monkeypatch.setattr(gw.breaker, "allow", lambda *a: pytest.fail("read must not take a probe"))

    async def check():
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                async def snapshot():
                    response = await client.get("/admin/sub-admission")
                    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
                    return response.json()
                first = await snapshot()
                assert first["pool"] == ["wk-hy4", "hydrogen4", "cpa-luna"]
                assert first["targets"]["wk-hy4"]["eligible"] is True
                assert first["targets"]["hydrogen4"]["eligible"] is None
                assert first["generation_verified"] is False
                gw.ledger.set_provider_disabled("workbuddy_hy4", True)
                disabled = await snapshot()
                assert disabled["targets"]["wk-hy4"]["eligible"] is False
                assert "Manually disabled" in disabled["targets"]["wk-hy4"]["reason"]
                gw.ledger.set_provider_disabled("workbuddy_hy4", False)
                gw.breaker.open_for("workbuddy_hy4", 1, now=time.time() - 2)
                recovering = await snapshot()
                assert recovering["targets"]["wk-hy4"]["eligible"] is False
                assert "half-open" in recovering["targets"]["wk-hy4"]["reason"]
                gw.breaker.record_success("workbuddy_hy4", 0.1)
                assert (await snapshot())["targets"]["wk-hy4"]["eligible"] is True
                from dataclasses import replace
                cfg.providers["workbuddy_hy4"] = replace(cfg.providers["workbuddy_hy4"], billing="payg")
                paid = (await snapshot())["targets"]["wk-hy4"]
                assert paid["eligible"] is False and "PAYG" in paid["reason"]
        finally:
            await gw.aclose()
    asyncio.run(check())
