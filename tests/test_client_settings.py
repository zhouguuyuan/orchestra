"""Deployment wiring uses private temporary directories only, never real clients or models."""
import json
from pathlib import Path

import pytest

from orchestra import client_settings, service


@pytest.fixture
def binding(registered_service, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    config = Path(registered_service["config"])
    config.write_text("""settings:
  env_file: ''
providers:
  p:
    adapter: anthropic
    base_url: http://127.0.0.1:1
    api_key_env: TEST_KEY
    cache_domain: p
    billing: plan
    models:
      m: {capabilities: [tool_calling], context: 1000}
model_aliases:
  agentos-superior: [p/m]
  agentos-subordinate: [p/m]
""")
    path = tmp_path / "claude/settings.json"
    path.parent.mkdir()
    return Path(registered_service["home"]), registered_service, path


def test_sync_merges_route_preserves_customizations_and_is_idempotent(binding):
    home, state, path = binding
    original = {"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8000",
                         "ANTHROPIC_API_KEY": "synthetic-old-secret", "EXTRA": "kept",
                         "NO_PROXY": "internal.test", "CLAUDECODE": "1"},
                "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "custom"}]}]},
                "permissions": {"deny": ["Bash(rm *)"]}, "enabledPlugins": {"custom@local": True},
                "model": "fable", "apiKeyHelper": "old-helper"}
    text = json.dumps(original)
    path.write_text(text)
    result = client_settings.sync_claude_settings(home, state)
    updated = json.loads(path.read_text())
    assert result["changed"] is True
    assert Path(result["backup"]).read_text() == text
    assert Path(result["backup"]).stat().st_mode & 0o777 == 0o600
    assert path.stat().st_mode & 0o777 == 0o600
    for key in ("hooks", "permissions", "enabledPlugins", "model"):
        assert updated[key] == original[key]
    env = updated["env"]
    assert env["ANTHROPIC_BASE_URL"] == f"http://127.0.0.1:{state['port']}"
    assert env["ANTHROPIC_MODEL"] == "agentos-superior"
    assert env["CLAUDE_CODE_SUBAGENT_MODEL"] == "agentos-subordinate"
    assert env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "agentos-superior"
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "agentos-subordinate"
    assert env["ANTHROPIC_API_KEY"] == "" and env["ANTHROPIC_AUTH_TOKEN"] == "local-gateway"
    assert env["EXTRA"] == "kept" and env["CLAUDECODE"] == "1"
    assert env["NO_PROXY"] == "127.0.0.1,localhost,::1,internal.test"
    assert updated["apiKeyHelper"] == updated["customHeadersHelper"] == ""
    stamp = path.stat().st_mtime_ns
    assert client_settings.sync_claude_settings(home, state)["changed"] is False
    assert path.stat().st_mtime_ns == stamp
    assert len(list((home / "backups").iterdir())) == 1


@pytest.mark.parametrize("content", ["invalid JSON", "[]", '{"env": []}', '{"env": {"NO_PROXY": null}}'])
def test_invalid_settings_are_not_overwritten(binding, content):
    home, state, path = binding
    path.write_text(content)
    with pytest.raises(ValueError):
        client_settings.sync_claude_settings(home, state)
    assert path.read_text() == content
    assert not (home / "backups").exists()


def test_create_settings_and_honor_custom_config_directory(binding):
    home, state, path = binding
    result = client_settings.sync_claude_settings(home, state)
    assert result["path"] == str(path) and result["changed"] is True
    assert "backup" not in result
    assert json.loads(path.read_text())["env"]["ANTHROPIC_MODEL"] == "agentos-superior"


def test_empty_setup_does_not_hijack_client(binding):
    home, state, path = binding
    Path(state["config"]).write_text("settings:\n  env_file: ''\nproviders: {}\nmodel_aliases: {}\n")
    assert client_settings.sync_claude_settings(home, state)["status"] == "skipped"
    assert not path.exists()


def test_native_only_pools_require_explicit_bridge(binding, monkeypatch):
    from orchestra import service_runner
    from orchestra.config import GatewayConfig
    home, state, path = binding
    cfg = GatewayConfig(model_pools={"agentos-superior": ("native",), "agentos-subordinate": ("native",)})
    monkeypatch.setattr(service_runner, "load_configuration", lambda *a, **kw: (cfg, False))
    assert client_settings.sync_claude_settings(home, state)["status"] == "skipped"
    cfg.settings["native_claude_bridge"] = True
    assert client_settings.sync_claude_settings(home, state)["status"] == "bound"
    assert path.exists()


def test_symlink_settings_are_not_followed(binding, tmp_path):
    home, state, path = binding
    target = tmp_path / "other.json"
    target.write_text("{}")
    path.symlink_to(target)
    with pytest.raises(ValueError, match="links"):
        client_settings.sync_claude_settings(home, state)
    assert target.read_text() == "{}"


def test_concurrent_edit_is_preserved(binding, monkeypatch):
    home, state, path = binding
    path.write_text("{}")
    write = service._atomic_write
    def edit_during_backup(target, text):
        write(target, text)
        path.write_text('{"user": "concurrent edit"}')
    monkeypatch.setattr(service, "_atomic_write", edit_during_backup)
    with pytest.raises(ValueError, match="changed concurrently"):
        client_settings.sync_claude_settings(home, state)
    assert json.loads(path.read_text()) == {"user": "concurrent edit"}


@pytest.mark.parametrize("action", ["on", "restart", "publish"])
def test_deployment_commands_sync_even_when_service_unchanged(binding, monkeypatch, capsys, action):
    _, _, path = binding
    monkeypatch.setattr(service, action, lambda *a, **kw: {"status": "ready", "changed": False})
    assert service.main([action]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["client_settings"]["status"] == "bound"
    assert path.exists()
    assert service.main([action]) == 0
    assert json.loads(capsys.readouterr().out)["client_settings"]["changed"] is False


def test_no_client_settings_opt_out_and_read_only_commands(binding, monkeypatch, capsys):
    _, _, path = binding
    monkeypatch.setattr(service, "on", lambda *a, **kw: {"status": "ready"})
    assert service.main(["on", "--no-client-settings"]) == 0
    capsys.readouterr()
    monkeypatch.setattr(service, "status", lambda _: {"status": "ready"})
    assert service.main(["status"]) == 0
    assert service.main(["url"]) == 0
    assert not path.exists()


def test_failed_start_does_not_rebind_and_sync_errors_are_reported(binding, monkeypatch, capsys):
    _, _, path = binding
    def fail(*a, **kw):
        raise RuntimeError("synthetic unhealthy service")
    monkeypatch.setattr(service, "on", fail)
    assert service.main(["on"]) == 2
    assert not path.exists()
    capsys.readouterr()
    monkeypatch.setattr(service, "on", lambda *a, **kw: {"status": "ready"})
    path.write_text("invalid JSON")
    assert service.main(["on"]) == 2
    assert "Service ready" in json.loads(capsys.readouterr().out)["error"]
    assert path.read_text() == "invalid JSON"


def test_stopped_publish_never_rebinds(binding, monkeypatch, capsys):
    _, _, path = binding
    monkeypatch.setattr(service, "publish", lambda _: {"status": "off", "changed": True})
    assert service.main(["publish"]) == 0
    assert json.loads(capsys.readouterr().out)["client_settings"]["reason"] == "service_not_ready"
    assert not path.exists()
