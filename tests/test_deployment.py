"""Isolated real-deployment-scenario checks; no host setting changes or native tasks."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from orchestra import client_settings, command, deployment, service
from orchestra.app import create_app
from orchestra.config import GatewayConfig


@pytest.fixture
def instance(registered_service, tmp_path, monkeypatch):
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    home = Path(registered_service["home"])
    config = Path(registered_service["config"])
    config.write_text("settings:\n  env_file: ''\nproviders: {}\nmodel_aliases: {}\n")
    monkeypatch.setattr(service, "status", lambda _: {"status": "ready", "running": True, "url": "http://127.0.0.1:18931"})
    return home, registered_service


def test_doctor_missing_instance_is_read_only(tmp_path, monkeypatch, capsys):
    home = tmp_path / "not-created"
    monkeypatch.setenv("ORCHESTRA_HOME", str(home))
    assert command.main(["doctor"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["instance"]["registered"] is False
    assert data["runtime"]["generation_verified"] is False
    assert not home.exists()
    assert command.main(["deploy", "--check"]) == 0
    assert not home.exists()


def test_setup_diagnostic_never_claims_model_or_client_acceptance(instance):
    home, _ = instance
    data = deployment.describe(home, active_native_sessions=0)
    assert data["configuration"]["status"] == "setup"
    assert data["client"]["status"] == "skipped"
    assert data["runtime"]["generation_verified"] is False
    assert "--mode local" in data["commands"]["deploy_local"]
    assert "--mode service-only" in data["commands"]["deploy_service_only"]


def test_service_only_mode_and_client_path_are_persisted(instance, monkeypatch, tmp_path):
    home, _ = instance
    deployment.persist(home, mode="service-only")
    assert client_settings.sync_claude_settings(home, service._state(home))["reason"] == "service_only"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "another-client"))
    state = service._state(home)
    assert client_settings.client_mode(state) == "service-only"
    assert client_settings.settings_path(state) == tmp_path / "claude/settings.json"
    deployment.persist(home, mode="local")
    assert client_settings.client_mode(service._state(home)) == "local"


def test_ssh_defaults_to_service_only_without_overriding_explicit_selection(instance, monkeypatch):
    home, state = instance
    monkeypatch.setenv("SSH_CONNECTION", "synthetic ssh")
    assert client_settings.client_mode(state) == "service-only"
    deployment.persist(home, mode="local")
    assert client_settings.client_mode(service._state(home)) == "local"


def test_doctor_reports_drift_keys_without_credential_values(instance, tmp_path):
    home, _ = instance
    cfg = GatewayConfig(aliases={"agentos-superior": None, "agentos-subordinate": None})
    path = tmp_path / "claude/settings.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": "must-not-leak"}}))
    data = deployment.describe(home, cfg=cfg, active_native_sessions=2)
    assert data["client"]["status"] == "drifted"
    assert "env.ANTHROPIC_AUTH_TOKEN" in data["client"]["drift"]
    assert "must-not-leak" not in json.dumps(data)
    assert data["runtime"]["restart_safe"] is False
    assert data["runtime"]["active_native_sessions"] == 2


def test_explicit_check_blocks_invalid_candidate_without_writes(instance, capsys):
    home, state = instance
    candidate = Path(state["config"]).with_name("providers.candidate.yaml")
    candidate.write_text("providers: [bad]\n")
    before = (home / "service.json").read_bytes()
    assert command.main(["deploy", "--check"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["preflight"]["status"] == "blocked"
    assert (home / "service.json").read_bytes() == before
    assert not (home / "backups").exists()


def test_deploy_validates_candidate_before_service_changes(instance, monkeypatch):
    home, state = instance
    live = Path(state["config"])
    original = live.read_text()
    live.with_name("providers.candidate.yaml").write_text("providers: [bad]\n")
    calls = []
    monkeypatch.setattr(service, "on", lambda *a, **kw: calls.append("on"))
    monkeypatch.setattr(service, "restart", lambda *a: calls.append("restart"))
    with pytest.raises(ValueError):
        deployment.deploy(home)
    assert live.read_text() == original and calls == []


def test_deploy_preflights_invalid_client_before_restart(instance, monkeypatch, tmp_path):
    home, _ = instance
    path = tmp_path / "claude/settings.json"
    path.parent.mkdir()
    path.write_text("invalid JSON")
    calls = []
    monkeypatch.setattr(service, "restart", lambda *a: calls.append("restart"))
    with pytest.raises(ValueError):
        deployment.deploy(home, mode="local", restart=True)
    assert calls == []
    assert deployment.deploy(home, mode="service-only")["status"] == "ready"
    assert path.read_text() == "invalid JSON"


def test_active_native_session_prevents_restart_before_systemctl(instance, monkeypatch):
    home, _ = instance
    monkeypatch.setattr(deployment, "runtime_snapshot", lambda _: {"runtime": {"restart_safe": False}})
    calls = []
    monkeypatch.setattr(service, "_systemctl", lambda *a: calls.append(a))
    with pytest.raises(RuntimeError, match="Active native session"):
        service.restart(home)
    assert calls == []


def test_deploy_keeps_ready_service_without_unnecessary_restart(instance, monkeypatch):
    home, _ = instance
    calls = []
    monkeypatch.setattr(service, "restart", lambda *a: calls.append("restart"))
    assert deployment.deploy(home, mode="service-only")["changed"] is False
    assert calls == []


def test_deploy_reloads_version_drift_once(instance, monkeypatch):
    home, _ = instance
    monkeypatch.setattr(deployment, "runtime_snapshot", lambda _: {"instance": {"running_version": "older"}, "runtime": {"restart_safe": True}})
    calls = []
    def restart(_):
        calls.append("restart")
        return {"status": "ready", "running": True}
    monkeypatch.setattr(service, "restart", restart)
    assert deployment.deploy(home, mode="service-only")["status"] == "ready"
    assert calls == ["restart"]


def test_first_setup_has_legal_target_pool_bridge_producer_path(instance):
    from orchestra.model_management import ModelCandidateStore, running_snapshot
    home, state = instance
    cfg = GatewayConfig(source_path=state["config"])
    running = running_snapshot(cfg)
    store = ModelCandidateStore(source_path=state["config"])
    view = store.describe(running)
    view = store.add_execution_target(running, "official", {
        "agent": "claude_code", "gateway": "claude-official", "model": "claude-opus-5-5",
        "account": {"mode": "configured", "ref": "claude-code"}, "provider": None,
    }, view["revision"])
    for pool in ("agentos-superior", "agentos-subordinate"):
        view = store.replace_pool(running, pool, ["official"], view["revision"])
    view = store.set_native_bridge(running, True, view["revision"])
    candidate = GatewayConfig.load(store.path)
    assert client_settings.available_pools(candidate)
    assert view["candidate"]["native_claude_bridge"] is True
    assert view["running"]["native_claude_bridge"] is False
    assert view["diff"]["native_claude_bridge"] == {"before": False, "after": True}
    assert Path(state["config"]).read_text().endswith("model_aliases: {}\n")
    assert not (home / "backups").exists()


def test_api_diagnostic_is_read_only_loopback_and_redacted(instance):
    home, state = instance
    cfg = GatewayConfig(source_path=state["config"])
    app = create_app(cfg, home / "test.sqlite3")
    app.state.gateway.native_messages.sessions["synthetic"] = SimpleNamespace(pending={"tool"}, lock=asyncio.Lock(), process=None)
    async def run():
        try:
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 123))
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                response = await client.get("/admin/deployment")
                assert response.status_code == 200
                data = response.json()
                assert data["runtime"]["restart_safe"] is False
                assert data["runtime"]["active_native_sessions"] == 1
                assert response.headers["cache-control"] == "no-store"
                assert (await client.post("/admin/deployment", json={})).status_code == 405
            transport = httpx.ASGITransport(app=app, client=("203.0.113.1", 123))
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                assert (await client.get("/admin/deployment")).status_code == 403
        finally:
            app.state.gateway.native_messages.sessions.clear()
            await app.state.gateway.aclose()
    asyncio.run(run())
