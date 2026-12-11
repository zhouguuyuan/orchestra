"""常驻命令不依赖 cwd；只操作自有 unit，不改客户端或生产配置。"""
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
    # 停止时也不能根据登记操作已经被别人替换的服务。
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
    assert "配置不存在" in json.loads(capsys.readouterr().out)["error"]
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
