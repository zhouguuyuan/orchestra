"""Super channel isolation and native authentication boundaries; local synthetic clients only, no model calls."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestra import cli
from orchestra import super_session as super_cli


@pytest.fixture
def installed(monkeypatch):
    monkeypatch.setattr(super_cli.shutil, "which", lambda _: "/synthetic/claude")


def test_official_overrides_route_without_mutating_host_or_permissions(tmp_path, monkeypatch, installed):
    inherited = {
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:8317",
        "ANTHROPIC_AUTH_TOKEN": "PRIVATE_GATEWAY_TOKEN",
        "ANTHROPIC_API_KEY": "PRIVATE_API_KEY",
        "ANTHROPIC_PROFILE": "paid-console",
        "ANTHROPIC_FEDERATION_RULE_ID": "console-federation",
        "ANTHROPIC_IDENTITY_TOKEN": "PRIVATE_FEDERATION_TOKEN",
        "ANTHROPIC_CUSTOM_HEADERS": "x-private: DO_NOT_FORWARD",
        "ANTHROPIC_DEFAULT_OPUS_MODEL": "agentos-superior",
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "CLAUDE_CODE_USE_VERTEX": "true",
        "CLAUDE_CODE_SUBAGENT_MODEL": "agentos-subordinate",
        "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "1",
        "CLAUDECODE": "native-nesting-guard",
        "CLAUDE_CONFIG_DIR": str(tmp_path / "native-config"),
        "CLAUDE_CODE_OAUTH_TOKEN": "NATIVE_TOKEN_STAYS_WITH_OFFICIAL_CLI",
        "HTTP_PROXY": "http://127.0.0.1:7890",
    }
    for key, value in inherited.items():
        monkeypatch.setenv(key, value)
    before = dict(os.environ)
    session = super_cli.prepare_session("claude-official", str(tmp_path))
    assert session.model == "claude-opus-5-5"
    assert session.environment["ANTHROPIC_BASE_URL"] == super_cli.OFFICIAL_ENDPOINT
    for key in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_PROFILE",
                "ANTHROPIC_FEDERATION_RULE_ID", "ANTHROPIC_IDENTITY_TOKEN",
                "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_CUSTOM_HEADERS"):
        assert session.environment[key] == ""
    assert session.environment["CLAUDE_CODE_USE_BEDROCK"] == "0"
    assert session.environment["CLAUDE_CODE_SUBAGENT_MODEL"] == ""
    assert session.environment["CLAUDE_CODE_SUBAGENT_MODEL_FORCE"] == "0"
    for key in ("CLAUDECODE", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "HTTP_PROXY"):
        assert session.environment[key] == inherited[key]
    assert session.settings["env"] == {key: session.environment[key] for key in session.settings["env"]}
    assert session.settings["apiKeyHelper"] == ""
    assert session.settings["customHeadersHelper"] == ""
    assert session.settings["fallbackModel"] == []
    assert not {"permissions", "sandbox", "hooks", "forceLoginMethod"} & session.settings.keys()
    command = session.command("--model", session.model)
    assert "--bare" not in command and "--setting-sources" not in command
    assert "skip-permissions" not in " ".join(command)
    assert "PRIVATE_" not in repr(session) and "NATIVE_TOKEN" not in repr(session)
    assert dict(os.environ) == before


def test_explicit_gateway_preserves_http_role_routing(tmp_path, monkeypatch, installed, registered_service):
    monkeypatch.setenv("NO_PROXY", "example.invalid,localhost")
    args = cli.build_parser().parse_args(["super", "--channel", "gateway", "--cwd", str(tmp_path)])
    assert args.channel == "gateway"
    session = super_cli.prepare_session(args.channel, args.cwd)
    assert session.model == "agentos-superior"
    env = session.environment
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:18931"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "local-gateway"
    assert env["CLAUDE_CODE_SUBAGENT_MODEL"] == "agentos-subordinate"
    assert env["CLAUDE_CODE_SUBAGENT_MODEL_FORCE"] == "1"
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "agentos-superior"
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "agentos-subordinate"
    assert "example.invalid" in env["NO_PROXY"]
    assert env["NO_PROXY"].split(",").count("localhost") == 1
    assert "fallbackModel" not in session.settings
    result, code = super_cli.session_status(session)
    assert code == 0 and result["status"] == "configured"
    assert result["generation_verified"] is False


@pytest.mark.parametrize("model", ["agentos-superior", "gpt-test", "--model=opus", "claude name"])
def test_official_rejects_gateway_alias_and_flags(tmp_path, installed, model):
    with pytest.raises(ValueError):
        super_cli.prepare_session("claude-official", str(tmp_path), model)


@pytest.mark.parametrize("url", ["https://outside.invalid", "http://user:secret@127.0.0.1:8000",
                                  "http://127.0.0.1:8000/path", "http://127.0.0.1:8000?key=secret"])
def test_gateway_url_does_not_forward_credentials_elsewhere(tmp_path, installed, url):
    with pytest.raises(ValueError):
        super_cli.prepare_session("gateway", str(tmp_path), gateway_url=url)


@pytest.mark.parametrize("method,logged_in,native_code,expected", [
    ("claude.ai", True, 0, 0), ("oauth_token", True, 0, 0),
    ("api_key", True, 0, 1), ("api_key_helper", True, 0, 1),
    ("third_party", True, 0, 1), ("claude.ai", False, 0, 1),
    ("claude.ai", "true", 0, 1), ("claude.ai", True, 1, 1),
    (None, True, 0, 1), ([], True, 0, 1), ({"token": "PRIVATE"}, True, 0, 1),
])
def test_auth_status_accepts_only_native_subscription_and_redacts_identity(
        tmp_path, monkeypatch, installed, method, logged_in, native_code, expected):
    session = super_cli.prepare_session("claude-official", str(tmp_path))
    calls = []

    def status(command, **kwargs):
        calls.append(command)
        assert command[-2:] == ["auth", "status"]
        assert kwargs["cwd"] == str(tmp_path)
        assert kwargs["env"] == session.environment
        return SimpleNamespace(returncode=native_code, stdout=json.dumps({
            "loggedIn": logged_in, "authMethod": method,
            "email": "PRIVATE_IDENTITY", "token": "PRIVATE_TOKEN",
        }), stderr="PRIVATE_DIAGNOSTIC")

    monkeypatch.setattr(super_cli.subprocess, "run", status)
    result, code = super_cli.session_status(session)
    assert code == expected and len(calls) == 1
    assert result["generation_verified"] is False
    assert "PRIVATE" not in json.dumps(result)
    assert result["status"] == ("authenticated" if expected == 0 else "error")


@pytest.mark.parametrize("stdout", ["not json", "[]", "null", "true"])
def test_malformed_auth_is_not_success(tmp_path, monkeypatch, installed, stdout):
    monkeypatch.setattr(super_cli.subprocess, "run", lambda *a, **k:
                        SimpleNamespace(returncode=0, stdout=stdout, stderr="secret"))
    result, code = super_cli.session_status(super_cli.prepare_session("claude-official", str(tmp_path)))
    assert code == 1 and result["error"]["code"] == "invalid_auth_status"


def test_auth_timeout_does_not_launch_or_fallback(tmp_path, monkeypatch, installed, capsys):
    calls = []

    def timeout(*args, **kwargs):
        calls.append(args)
        raise subprocess.TimeoutExpired("claude", 15)

    monkeypatch.setattr(super_cli.subprocess, "run", timeout)
    monkeypatch.setattr(super_cli, "replace_with_native", lambda *a, **k: pytest.fail("must not launch"))
    assert cli.main(["super", "--channel", "claude-official", "--cwd", str(tmp_path)]) == 1
    assert len(calls) == 1
    assert "auth_status_timeout" in capsys.readouterr().err


def test_list_channels_needs_no_native_client_or_config(monkeypatch, capsys):
    monkeypatch.setattr(super_cli.shutil, "which", lambda _: pytest.fail("must not inspect CLI"))
    monkeypatch.setattr(cli, "_load", lambda _: pytest.fail("must not load live config"))
    assert cli.main(["super", "--list-channels"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["default_channel"] is None
    assert payload["default_pool"] == "agentos-superior"
    assert payload["channels"]["claude-official"]["transport"] == "native_cli"


def test_default_super_consumes_native_first_pool_without_http_projection(tmp_path, monkeypatch, installed, capsys):
    calls = []
    cfg = SimpleNamespace(settings={}, model_pools={"agentos-superior": ["claude-pro", "gpt"]})
    monkeypatch.setattr(cli, "_load", lambda _: cfg)
    def prepare(config, target, cwd, url):
        calls.append(target)
        assert config is cfg
        return super_cli.prepare_session("claude-official", cwd, "claude-opus-5-5")
    monkeypatch.setattr(super_cli, "prepare_target_session", prepare)
    monkeypatch.setattr(super_cli, "session_status", lambda session: ({"channel": session.channel, "requested_model": session.model}, 0))
    assert cli.main(["super", "--cwd", str(tmp_path), "--status"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert calls == ["claude-pro"]
    assert result == {"channel": "claude-official", "requested_model": "claude-opus-5-5"}
    assert cli.main(["super", "--cwd", str(tmp_path), "--model", "other", "--status"]) == 2
    assert calls == ["claude-pro"]


def test_enabled_bridge_default_super_connects_complete_pool(tmp_path, monkeypatch, installed, capsys):
    cfg = SimpleNamespace(settings={"native_claude_bridge": True},
        model_pools={"agentos-superior": ["claude-pro", "gpt"]},
        execution_targets={"claude-pro": SimpleNamespace(channel="claude-official"),
                           "gpt": SimpleNamespace(channel="gateway")})
    monkeypatch.setattr(cli, "_load", lambda _: cfg)
    monkeypatch.setattr(super_cli, "prepare_target_session", lambda *args: pytest.fail("Do not exec only the first pool member"))
    assert cli.main(["super", "--cwd", str(tmp_path), "--gateway-url", "http://127.0.0.1:9", "--status"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["channel"] == "gateway" and result["requested_model"] == "agentos-superior"
    assert result["generation_verified"] is False


def test_native_handoff_preserves_terminal_and_prompt_as_one_argument(tmp_path, monkeypatch, installed):
    session = super_cli.prepare_session("claude-official", str(tmp_path), "opus")
    calls = []
    monkeypatch.setattr(super_cli.os, "chdir", lambda cwd: calls.append(cwd))
    monkeypatch.setattr(super_cli.os, "execvpe", lambda *args: calls.append(args))
    super_cli.replace_with_native(session, print_mode=True, prompt="--settings evil; $(false)", resume="id")
    assert calls[0] == str(tmp_path)
    executable, argv, env = calls[1]
    assert executable == "/synthetic/claude"
    assert argv[-2:] == ["--", "--settings evil; $(false)"]
    assert "--resume=id" in argv and "--print" in argv
    assert env == session.environment


def test_login_uses_official_flow_without_status_or_model_request(tmp_path, monkeypatch, installed):
    calls = []
    monkeypatch.setattr(super_cli, "session_status", lambda _: pytest.fail("login must not probe"))
    monkeypatch.setattr(super_cli.os, "chdir", lambda _: None)
    monkeypatch.setattr(super_cli.os, "execvpe", lambda *args: calls.append(args))
    assert cli.main(["super", "--channel", "claude-official", "--cwd", str(tmp_path), "--login"]) == 0
    assert calls[0][1][-3:] == ["auth", "login", "--claudeai"]
    assert "--model" not in calls[0][1]


@pytest.mark.parametrize("options", [["--status", "--print"], ["--login", "--prompt", "task"],
                                     ["--status", "--resume", "id"]])
def test_status_login_do_not_silently_ignore_execution_options(monkeypatch, options):
    monkeypatch.setattr(super_cli, "prepare_session", lambda *a: pytest.fail("invalid options"))
    assert cli.main(["super", *options]) == 2


def test_missing_client_and_bad_directory_are_actionable(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ORCHESTRA_HOME", str(tmp_path / "unregistered"))
    monkeypatch.setattr(super_cli.shutil, "which", lambda _: None)
    assert cli.main(["super", "--channel", "claude-official", "--cwd", str(tmp_path)]) == 2
    assert "Official Claude Code not found" in capsys.readouterr().err
    with pytest.raises(ValueError, match="project directory"):
        super_cli.prepare_session("gateway", str(tmp_path / "missing"))


def test_shell_entrypoint_official_and_gateway_use_same_cli_without_writing_settings(tmp_path):
    root = Path(__file__).resolve().parents[1]
    home = tmp_path / "home"
    config = home / ".claude"
    config.mkdir(parents=True)
    settings = config / "settings.json"
    original = json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://old.invalid"},
                           "permissions": {"deny": ["Bash"]}})
    settings.write_text(original)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    native = bin_dir / "claude"
    native.write_text('''#!/usr/bin/env python3
import json,os,sys
args=sys.argv[1:]
settings=json.loads(args[args.index('--settings')+1])
assert 'permissions' not in settings and 'hooks' not in settings
assert os.environ['CLAUDECODE']=='PRESERVED_NATIVE_GUARD'
if args[-2:]==['auth','status']:
    print(json.dumps({'loggedIn':True,'authMethod':'claude.ai','email':'PRIVATE'}))
else:
    assert os.environ['ANTHROPIC_BASE_URL']==settings['env']['ANTHROPIC_BASE_URL']
    print(json.dumps({'argv':args,'endpoint':os.environ['ANTHROPIC_BASE_URL']}))
    sys.exit(7)
''')
    native.chmod(0o700)
    for name in ("systemctl", "jq", "curl"):
        blocked = bin_dir / name
        blocked.write_text("#!/bin/sh\nexit 99\n")
        blocked.chmod(0o700)
    env = {**os.environ, "HOME": str(home), "PATH": f"{bin_dir}:{os.environ['PATH']}",
           "GW_PYTHON": sys.executable, "GW_CONFIG": str(tmp_path / "missing-live.yaml"),
           "CLAUDECODE": "PRESERVED_NATIVE_GUARD"}
    for channel, endpoint in (("claude-official", super_cli.OFFICIAL_ENDPOINT),
                              ("gateway", "http://127.0.0.1:18931")):
        process = subprocess.run(["bash", str(root / "gw.sh"), "super", "--channel", channel,
                                  "--cwd", str(tmp_path), "--gateway-url", endpoint, "--print", "--prompt", "test"],
                                 env=env, cwd=tmp_path, capture_output=True, text=True, timeout=20, check=False)
        assert process.returncode == 7, process.stderr
        payload = json.loads(process.stdout)
        assert payload["endpoint"] == endpoint
        assert "PRIVATE" not in process.stderr
        assert settings.read_text() == original
    assert not (config / ".gw-launcher.json").exists()
    assert not (config / "backups").exists()
