"""Configuration -> candidate API -> native/HTTP selection; all accounts/clients are local synthetic inputs."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import yaml
from orchestra.app import create_app
from orchestra.dispatch import dispatch_plan, ordered_targets
from orchestra.targets import ExecutionTarget

from orchestra import cli, sub_executor, super_session
from orchestra.config import ConfigError, GatewayConfig

OFFICIAL = {"agent": "claude_code", "gateway": "claude-official", "model": "claude-opus-5-5",
            "account": {"mode": "configured", "ref": "claude-code"}, "provider": None}
HTTP = {"agent": "claude_code", "gateway": "cpa", "model": "test-model",
        "account": {"mode": "configured", "ref": "cpa"}, "provider": "cpa"}


def config_file(tmp_path, native_only=False):
    data = {"settings": {"env_file": None},
            "execution_targets": {"official": dict(OFFICIAL)},
            "model_pools": {"agentos-superior": ["official"], "agentos-subordinate": ["official"]}}
    if not native_only:
        data["providers"] = {"cpa": {"adapter": "anthropic", "base_url": "http://127.0.0.1:9",
                                     "api_key_env": "SYNTHETIC_CPA_KEY", "cache_domain": "synthetic-cpa",
                                     "models": {"test-model": {"context": 1000}}}}
        data["execution_targets"]["cpa"] = HTTP
        data["model_pools"] = {"agentos-superior": ["cpa", "official"],
                               "agentos-subordinate": ["cpa", "official"]}
    path = tmp_path / "source.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def test_native_catalog_and_http_projection_keep_distinct_contracts(tmp_path):
    cfg = GatewayConfig.load(config_file(tmp_path))
    target = cfg.execution_targets["official"]
    assert target.native_session_only and target.provider is None and target.alias is None
    assert target.to_dict()["channel"] == "claude-official"
    assert target.capabilities == ("native_session", "native_task")
    assert cfg.aliases["agentos-superior"].targets == (("cpa", "test-model"),)
    assert cfg.uses_native_backend("agentos-superior") is False
    assert "agentos-target-official" not in cfg.aliases


def test_official_only_configuration_needs_no_dummy_http_provider(tmp_path):
    cfg = GatewayConfig.load(config_file(tmp_path, native_only=True))
    assert not cfg.providers and not cfg.aliases
    assert cfg.execution_targets["official"].channel == "claude-official"


@pytest.mark.parametrize("change", [{"provider": "cpa"}, {"agent": "agy"},
                                    {"account": {"mode": "auto", "ref": "claude-code"}},
                                    {"model": "agentos-superior"}])
def test_official_target_rejects_http_or_invented_account_binding(tmp_path, change):
    path = config_file(tmp_path)
    data = yaml.safe_load(path.read_text())
    data["execution_targets"]["official"].update(change)
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ConfigError):
        GatewayConfig.load(path)


def test_explicit_canonical_target_controls_connection_and_model(tmp_path, monkeypatch, registered_service):
    cfg = GatewayConfig.load(config_file(tmp_path))
    monkeypatch.setattr(super_session.shutil, "which", lambda _: "/synthetic/claude")
    official = super_session.prepare_target_session(cfg, "official", str(tmp_path))
    gateway = super_session.prepare_target_session(cfg, "cpa", str(tmp_path))
    assert official.channel == "claude-official" and official.target_id == "official"
    assert official.model == "claude-opus-5-5"
    assert gateway.channel == "gateway" and gateway.model == "agentos-target-cpa"


def test_native_host_dispatch_is_explicit_and_does_not_modify_config(tmp_path):
    cfg = GatewayConfig.load(config_file(tmp_path))
    original = cfg.model_pools.copy()
    assert ordered_targets(cfg) == ["cpa", "official"]
    assert ordered_targets(cfg, harness="claude-code", host_channel="claude-official") == ["official", "cpa"]
    plan = dispatch_plan(cfg.execution_targets["official"], harness="claude-code", host_channel="claude-official")
    assert plan["recommended"] == "native_agent" and plan["execution_owner"] == "host"
    assert plan["executed"] is False and "native_teammate" in plan["methods"]
    for harness, channel in [("codex", "claude-official"), ("claude-code", "gateway"), (None, None)]:
        other = dispatch_plan(cfg.execution_targets["official"], harness=harness, host_channel=channel)
        assert other["recommended"] == "headless_cli" and other["execution_owner"] == "gateway"
    agy = ExecutionTarget("agy", "agy", "seatmux", "gemini-test", "auto", "antigravity", None, ("native_task",), None)
    assert dispatch_plan(agy)["recommended"] == "seatmux_acp"
    assert cfg.model_pools == original


def test_sub_dispatch_plan_never_reads_stdin_or_starts_clients(tmp_path, monkeypatch, capsys):
    path = config_file(tmp_path)
    monkeypatch.setattr(sub_executor.subprocess, "Popen", lambda *a, **k: pytest.fail("must not execute"))
    assert cli.main(["sub", "--config", str(path), "--dispatch-plan", "--harness", "claude-code",
                     "--host-channel", "claude-official"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["order"] == ["official", "cpa"] and payload["executed"] is False


def test_official_headless_sub_uses_native_auth_and_preserves_real_terminal_result(tmp_path, monkeypatch):
    cfg = GatewayConfig.load(config_file(tmp_path))
    marker = tmp_path / "native-was-run"
    fake = tmp_path / "claude"
    fake.write_text("#!/usr/bin/env python3\n" + '''import json,os,sys
args=sys.argv[1:]
settings=json.loads(args[args.index('--settings')+1])
assert settings['env']['ANTHROPIC_BASE_URL']=='https://api.anthropic.com'
assert os.environ['CLAUDECODE']=='PRESERVE_NATIVE_GUARD'
assert '--model' in args and args[args.index('--model')+1]=='claude-opus-5-5'
assert sys.stdin.read()=='synthetic task'
print(json.dumps({'result':'synthetic output','subtype':'success','is_error':False,'permission_denials':[], 'usage':{'input_tokens':3}}))
''')
    fake.chmod(0o700)
    monkeypatch.setattr(super_session.shutil, "which", lambda _: str(fake))
    monkeypatch.setattr(super_session, "session_status", lambda _: ({"status": "authenticated"}, 0))
    monkeypatch.setenv("CLAUDECODE", "PRESERVE_NATIVE_GUARD")
    result, code, _ = sub_executor.run_target(cfg.execution_targets["official"], None,
                                              "synthetic task", str(tmp_path), 5)
    assert code == 0 and result["channel"] == "claude-official" and result["native_exit_code"] == 0
    assert result["served_model"] is None and result["selected_account"] is None
    assert not marker.exists()
    monkeypatch.setattr(super_session, "session_status", lambda _: ({"status": "error"}, 1))
    monkeypatch.setattr(sub_executor.subprocess, "Popen", lambda *a, **k: pytest.fail("must not dispatch"))
    result, code, _ = sub_executor.run_target(cfg.execution_targets["official"], None, "task", str(tmp_path), 5)
    assert code != 0 and result["error"]["code"] == "official_login_required"


def test_candidate_registration_pool_cas_and_auth_api_guards(tmp_path):
    async def scenario():
        source = config_file(tmp_path)
        original = source.read_bytes()
        cfg = GatewayConfig.load(source)
        app = create_app(cfg, tmp_path / "ledger.db", model_candidate_path=tmp_path / "candidate.yaml")
        headers = {"Origin": "http://127.0.0.1"}
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
                before = (await client.get("/admin/model-config")).json()
                request = {"id": "official-second", "target": {**OFFICIAL, "model": "sonnet"}, "revision": before["revision"]}
                added = await client.post("/admin/model-config/execution-targets", json=request, headers=headers)
                assert added.status_code == 200, added.text
                data = added.json()
                assert data["published"] is False
                row = next(t for t in data["candidate"]["execution_targets"] if t["id"] == "official-second")
                assert row["channel"] == "claude-official" and row["capabilities"] == ["native_session", "native_task"]
                assert "official-second" not in cfg.execution_targets and source.read_bytes() == original
                conflict = await client.post("/admin/model-config/execution-targets", json=request, headers=headers)
                assert conflict.status_code == 409
                saved = await client.put("/admin/model-config/pools", json={"pool": "agentos-subordinate",
                    "targets": ["official-second", "cpa"], "revision": data["revision"]}, headers=headers)
                assert saved.status_code == 200, saved.text
                assert saved.json()["published"] is False
                candidate = GatewayConfig.load(tmp_path / "candidate.yaml")
                assert candidate.model_pools["agentos-subordinate"][0] == "official-second"
                assert candidate.aliases["agentos-subordinate"].targets == (("cpa", "test-model"),)
                page = await client.get("/channels")
                assert page.status_code == 200 and "Open official sign-in" in page.text
                assert page.headers["X-Frame-Options"] == "DENY"
                assert (await client.get("/")).text == page.text
                assert "Channels and authentication" in (await client.get("/dashboard")).text
                plan = (await client.get('/admin/sub-dispatch?harness=claude-code&host_channel=claude-official')).json()
                assert plan['order'] == ['official', 'cpa'] and plan['executed'] is False
                assert plan['targets'][0]['recommended'] == 'native_agent'
                for origin in [None, "http://outside.invalid"]:
                    auth = await client.post("/admin/official-auth/login", json={},
                        headers={} if origin is None else {"Origin": origin})
                    assert auth.status_code == 403
                app.state.official_auth.start = lambda: pytest.fail("bad body must not spawn")
                bad = await client.post("/admin/official-auth/login", json={"command": "evil"}, headers=headers)
                assert bad.status_code == 422
        finally:
            await app.state.official_auth.close()
            app.state.gateway.events.close()
            await app.state.gateway.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize(('host', 'client_address', 'content_type', 'expected'), [
    ('http://outside.invalid', '127.0.0.1', 'application/json', 403),
    ('http://localhost', '192.0.2.10', 'application/json', 403),
    ('http://localhost', '127.0.0.1', 'text/plain', 415),
])
def test_auth_rejects_remote_clients_rebinding_and_non_json(tmp_path, host, client_address, content_type, expected):
    async def scenario():
        app = create_app(GatewayConfig.load(config_file(tmp_path)), tmp_path / 'ledger.db')
        app.state.official_auth.start = lambda: pytest.fail('rejected request must not start authentication')
        try:
            transport = httpx.ASGITransport(app=app, client=(client_address, 12345))
            async with httpx.AsyncClient(transport=transport, base_url=host) as client:
                response = await client.post('/admin/official-auth/login', content='{}',
                    headers={'Origin': host, 'Content-Type': content_type})
                assert response.status_code == expected, response.text
                if content_type == 'application/json':
                    assert (await client.get('/admin/official-auth/sessions/unknown')).status_code == 403
        finally:
            await app.state.official_auth.close()
            app.state.gateway.events.close()
            await app.state.gateway.aclose()
    asyncio.run(scenario())


def test_native_only_http_requests_return_actionable_error_without_spawning(tmp_path):
    async def scenario():
        app = create_app(GatewayConfig.load(config_file(tmp_path, native_only=True)), tmp_path / "ledger.db")
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
                response = await client.post("/v1/messages", json={"model": "agentos-superior", "max_tokens": 10,
                    "messages": [{"role": "user", "content": "synthetic"}]})
                assert response.status_code == 409
                assert response.json()["error"]["type"] == "native_session_required"
        finally:
            app.state.gateway.events.close()
            await app.state.gateway.aclose()
    asyncio.run(scenario())
