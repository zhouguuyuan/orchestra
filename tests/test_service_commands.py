"""Persistent commands work independently of cwd, touching only owned units without client/production config changes."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestra import command, service


@pytest.fixture
def environment(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("ORCHESTRA_HOME", str(tmp_path / "data"))
    calls = []
    state = {"active": False}
    def systemctl(*arguments):
        calls.append(arguments)
        if arguments[0] == "enable":
            state["active"] = True
        if arguments[0] == "disable":
            state["active"] = False
        if arguments[0] == "is-active":
            return SimpleNamespace(returncode=0 if state["active"] else 3, stdout="active\n" if state["active"] else "inactive\n")
        return SimpleNamespace(returncode=0, stdout="")
    monkeypatch.setattr(service, "_systemctl", systemctl)
    class Response:
        status = 200
        def read(self):
            return b'{}'
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
    monkeypatch.setattr(service, "build_opener", lambda *args: SimpleNamespace(open=lambda *a, **kw: Response()))
    return tmp_path / "data", calls


def test_global_on_off_status_from_unrelated_directory(environment, tmp_path, monkeypatch, capsys):
    home, calls = environment
    unrelated = tmp_path / "other"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    assert command.main(["on"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ready" and result["provider_status"] == "not_verified"
    state = json.loads((home / "service.json").read_text())
    text = Path(state["unit_path"]).read_text()
    assert "-I -m orchestra.service_runner --setup-mode" in text
    assert "KillMode=control-group" in text
    assert f"WorkingDirectory={home}\n" in text
    assert 'WorkingDirectory="' not in text
    assert str(home) in text
    assert not list(unrelated.iterdir())
    assert not (tmp_path / "config/claude").exists()
    assert command.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["running"] is True
    assert command.main(["off"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "off"
    assert (home / "providers.yaml").is_file()
    assert any(args[0] == "disable" for args in calls)


def test_unknown_unit_drift_is_not_overwritten_or_started(environment, capsys):
    home, calls = environment
    assert service.main(["on"]) == 0
    capsys.readouterr()
    state = json.loads((home / "service.json").read_text())
    unit = Path(state["unit_path"])
    unit.write_text("user changes")
    calls.clear()
    # Stopping must not operate on a registered service that another actor replaced.
    assert service.main(["off"]) == 2
    assert unit.read_text() == "user changes"
    assert not calls


def test_status_off_does_not_start_service(environment, capsys):
    _, calls = environment
    assert service.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "off"
    assert calls == []


def test_missing_explicit_config_is_not_replaced(environment, tmp_path, capsys):
    home, calls = environment
    assert service.main(["on", "--config", str(tmp_path / "absent")]) == 2
    assert "configuration does not exist" in json.loads(capsys.readouterr().out)["error"]
    assert not (home / "providers.yaml").exists()
    assert calls == []


def test_home_symlink_is_rejected(environment, tmp_path, capsys):
    outside = tmp_path / "outside"
    outside.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(outside, target_is_directory=True)
    assert service.main(["on", "--home", str(linked)]) == 2
    assert not list(outside.iterdir())


def test_service_defaults_do_not_depend_on_praxismesh_home(environment):
    home, _ = environment
    assert service.default_home() == home


def test_gateway_defaults_use_instance_registration(registered_service, monkeypatch, tmp_path, capsys):
    from orchestra import cli, super_session, codex_session
    from orchestra.sub_executor import NativeAgentExecutor

    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(super_session.shutil, "which", lambda _: "/synthetic/native")
    expected = "http://127.0.0.1:18931"
    assert service.gateway_url() == expected
    assert service.configuration_path() == registered_service["config"]
    assert command.main(["url"]) == 0
    assert capsys.readouterr().out.strip() == expected
    for subcommand in ("super", "sub"):
        args = cli.build_parser().parse_args([subcommand])
        assert args.gateway_url is None and args.config is None
    assert NativeAgentExecutor().gateway_url == expected
    session = super_session.prepare_session("gateway", str(tmp_path))
    assert session.environment["ANTHROPIC_BASE_URL"] == expected
    codex = codex_session.prepare_codex_session("codex-gateway", str(tmp_path))
    assert expected + "/v1" in " ".join(codex.overrides)


def test_absent_or_drifted_instance_never_falls_back_to_old_gateway(environment, monkeypatch, tmp_path):
    from orchestra import super_session, codex_session

    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(super_session.shutil, "which", lambda _: "/synthetic/native")
    with pytest.raises(ValueError, match="orchestra on"):
        service.gateway_url()
    with pytest.raises(ValueError, match="orchestra on"):
        super_session.prepare_session("gateway", str(tmp_path))
    assert service.gateway_url("http://127.0.0.1:19000") == "http://127.0.0.1:19000"
    # Official and inherited-native-config channels must not depend on Gateway registration.
    assert super_session.prepare_session("claude-official", str(tmp_path)).channel == "claude-official"
    assert super_session.prepare_session("claude-native", str(tmp_path)).settings == {}
    assert codex_session.prepare_codex_session("codex-native", str(tmp_path)).overrides == ()


def test_restart_only_selected_owned_unit(environment):
    home, calls = environment
    service.on(home)
    calls.clear()
    assert service.restart(home)["status"] == "ready"
    state = json.loads((home / "service.json").read_text())
    assert ("restart", state["unit"]) in calls
    assert all("llm-gateway" not in " ".join(call) for call in calls)
    Path(state["unit_path"]).write_text("changed by user")
    calls.clear()
    with pytest.raises(ValueError, match="drift"):
        service.gateway_url()
    assert not calls


def test_explicit_existing_config_and_ledger_remain_the_single_source(environment, tmp_path):
    home, _ = environment
    config = tmp_path / "existing.yaml"
    config.write_text("# existing configuration\n")
    ledger = tmp_path / "existing.sqlite3"
    ledger.write_bytes(b"existing ledger")
    service.on(home, config=config, ledger=ledger)
    state = json.loads((home / "service.json").read_text())
    assert service.configuration_path() == str(config)
    assert service.ledger_path() == str(ledger)
    assert f'--ledger "{ledger}"' in state["unit_content"]
    assert not (home / "providers.yaml").exists()
    assert ledger.read_bytes() == b"existing ledger"
    assert service.on(home)["changed"] is False
    with pytest.raises(ValueError, match="another configuration/ledger"):
        service.on(home, ledger=tmp_path / "other.sqlite3")


def test_shell_default_entry_delegates_to_installed_orchestra(tmp_path):
    import os
    import subprocess

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launcher = bin_dir / "orchestra"
    launcher.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    launcher.chmod(0o700)
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    env.pop("GW_PYTHON", None)
    for arguments, expected in (([], ["on"]), (["url"], ["url"]), (["sub", "--status"], ["sub", "--status"])):
        result = subprocess.run(["bash", str(root / "gw.sh"), *arguments], env=env,
                                cwd=tmp_path, capture_output=True, text=True, timeout=5)
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == expected
    retired = subprocess.run(["bash", str(root / "gw.sh"), "switch", "old"], env=env,
                             capture_output=True, text=True, timeout=5)
    assert retired.returncode == 2 and "retired" in retired.stderr


def test_configure_rebinds_stopped_instance_without_new_identity(environment, tmp_path):
    home, calls = environment
    service.on(home)
    original = service._state(home)
    configuration = home / "independent.yaml"
    configuration.write_text("settings:\n  env_file: ''\nproviders: {}\nmodel_aliases: {}\n")
    ledger = home / "independent.sqlite3"
    ledger.write_bytes(b"preserved ledger")
    with pytest.raises(ValueError, match="Run orchestra off first"):
        service.configure(home, config=configuration, ledger=ledger)
    service.off(home)
    calls.clear()
    service.configure(home, config=configuration, ledger=ledger)
    state = service._state(home)
    assert state["unit"] == original["unit"] and state["port"] == original["port"]
    assert state["config"] == str(configuration) and state["ledger"] == str(ledger)
    assert calls.count(("daemon-reload",)) == 1
    assert not any(call[0] in {"restart", "enable"} for call in calls)
    assert ledger.read_bytes() == b"preserved ledger"


def test_publish_validates_owned_candidate_and_preserves_rollback(environment, monkeypatch):
    from orchestra import model_management
    home, calls = environment
    service.on(home)
    candidate = home / "providers.candidate.yaml"
    candidate.write_text("# new candidate\n")
    validated = []
    monkeypatch.setattr(model_management, "_validate_candidate_with_loader", lambda path: validated.append(path.read_text()))
    monkeypatch.setattr(service, "restart", lambda _: {"status": "ready"})
    original = (home / "providers.yaml").read_text()
    result = service.publish(home)
    assert validated == ["# new candidate\n"]
    assert (home / "providers.yaml").read_text() == candidate.read_text()
    assert Path(result["backup"]).read_text() == original
    assert not list(home.glob("validate-*"))
    assert service.publish(home)["changed"] is False


def test_publish_bad_candidate_leaves_live_and_service_untouched(environment):
    home, calls = environment
    service.on(home)
    live = home / "providers.yaml"
    original = live.read_bytes()
    (home / "providers.candidate.yaml").write_text("providers: [invalid]\n")
    calls.clear()
    with pytest.raises(ValueError):
        service.publish(home)
    assert live.read_bytes() == original and calls == []


def test_configure_reload_failure_restores_registration_and_unit(environment, monkeypatch):
    home, _ = environment
    service.on(home)
    service.off(home)
    original = service._state(home)
    monkeypatch.setattr(service, "_systemctl", lambda *args: SimpleNamespace(returncode=1, stdout="inactive"))
    with pytest.raises(RuntimeError, match="reload failed"):
        service.configure(home, config=home / "providers.yaml", ledger=_make_ledger(home))
    assert service._state(home) == original


def _make_ledger(home):
    ledger = home / "new.sqlite3"
    ledger.write_bytes(b"preserved")
    return ledger


def test_publish_restart_failure_restores_yaml_without_replaying(environment, monkeypatch):
    from orchestra import model_management
    home, _ = environment
    service.on(home)
    live = home / "providers.yaml"
    original = live.read_text()
    (home / "providers.candidate.yaml").write_text("# valid candidate\n")
    monkeypatch.setattr(model_management, "_validate_candidate_with_loader", lambda _: None)
    calls = []
    def fail(_):
        calls.append("restart")
        raise RuntimeError("synthetic readiness failure")
    monkeypatch.setattr(service, "restart", fail)
    with pytest.raises(RuntimeError, match="configuration rolled back"):
        service.publish(home)
    assert live.read_text() == original and calls == ["restart"]
    assert list((home / "backups").iterdir())


def test_candidate_defaults_follow_configuration_not_package_staging(tmp_path):
    from orchestra.model_management import ModelCandidateStore
    source = tmp_path / "owned" / "providers.yaml"
    assert ModelCandidateStore(source_path=source).path == source.with_name("providers.candidate.yaml")


def test_setup_console_accepts_only_exact_empty_producer(tmp_path):
    from orchestra.config import ConfigError
    from orchestra.service_runner import load_configuration
    source = tmp_path / "providers.yaml"
    source.write_text("settings:\n  env_file: ''\nproviders: {}\nmodel_aliases: {}\n")
    with pytest.raises(ConfigError):
        load_configuration(source)
    cfg, setup = load_configuration(source, setup_mode=True)
    assert setup is True and not cfg.providers and not cfg.aliases
    source.write_text("providers: {}\nmodel_aliases: {}\n")
    with pytest.raises(ConfigError):
        load_configuration(source, setup_mode=True)
