"""CLI per-task tool grants: no real model calls and no global permission grants."""
import io
import json
from types import SimpleNamespace

import pytest
from orchestra import cli, external_sub, sub_executor
from orchestra.config import GatewayConfig
from test_execution_targets import _write


@pytest.mark.parametrize("mode", ["pool", "fixed", "legacy"])
@pytest.mark.parametrize("grants", [[], ["*"], ["run_command"], ["run_shell_command", "view_file"]])
def test_cli_tool_grants_are_task_local_and_reach_seatmux(tmp_path, monkeypatch, capsys, mode, grants):
    config_path = _write(tmp_path)
    original_text = config_path.read_text()
    cfg = GatewayConfig.load(config_path)
    workspace = tmp_path / "project"
    workspace.mkdir()
    cfg.model_pools["agentos-subordinate"] = ("hydrogen4",)
    if mode == "legacy":
        cfg.execution_targets = {}
        cfg.model_pools = {}
    original = cfg.external_sub
    calls = []

    def run(spec, prompt, cwd):
        calls.append((spec, prompt, cwd))
        return {"status": "success", "response": "done", "account": "test-account", "native_exit_code": 0}, 0, ""

    monkeypatch.setattr(cli, "_load", lambda _: cfg)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("Independent test task"))
    monkeypatch.setattr(external_sub, "run_external_sub", run)
    monkeypatch.setattr(sub_executor, "run_external_sub", run)
    argv = ["sub", "--cwd", str(workspace), "--timeout", "30"]
    if mode == "fixed":
        argv += ["--model", "hydrogen4"]
    for name in grants:
        argv += ["--allow-tool", name]
    args = cli.build_parser().parse_args(argv)
    assert cli.cmd_sub(args) == 0
    assert len(calls) == 1
    assert calls[0][0].allowed_tools == tuple(grants)
    assert calls[0][1:] == ("Independent test task", str(workspace))
    assert cfg.external_sub is original and original.allowed_tools == ()
    assert config_path.read_text() == original_text
    assert json.loads(capsys.readouterr().out)["status"] == "success"


@pytest.mark.parametrize("mode", ["pool", "fixed", "legacy"])
@pytest.mark.parametrize("override", [None, ["view_file"]])
@pytest.mark.parametrize("configured", [["run_command"], ["*"]])
def test_default_dispatch_consumes_persistent_grants(tmp_path, monkeypatch, capsys, mode, override, configured):
    import yaml

    config_path = _write(tmp_path)
    raw = yaml.safe_load(config_path.read_text())
    raw["external_sub"]["allowed_tools"] = configured
    config_path.write_text(yaml.safe_dump(raw))
    original = config_path.read_text()
    cfg = GatewayConfig.load(config_path)
    cfg.model_pools["agentos-subordinate"] = ("hydrogen4",)
    if mode == "legacy":
        cfg.execution_targets = {}
        cfg.model_pools = {}
    workspace = tmp_path / "project"
    workspace.mkdir()
    calls = []

    def run(spec, prompt, cwd):
        calls.append(spec.allowed_tools)
        return {"status": "success", "response": "done", "account": "test-account"}, 0, ""

    monkeypatch.setattr(cli, "_load", lambda _: cfg)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("New task: search the source"))
    monkeypatch.setattr(external_sub, "run_external_sub", run)
    monkeypatch.setattr(sub_executor, "run_external_sub", run)
    argv = ["sub", "--cwd", str(workspace)]
    if mode == "fixed":
        argv += ["--model", "hydrogen4"]
    for name in override or []:
        argv += ["--allow-tool", name]
    assert cli.cmd_sub(cli.build_parser().parse_args(argv)) == 0
    assert calls == [tuple(override) if override is not None else tuple(configured)]
    assert cfg.external_sub.allowed_tools == tuple(configured)
    assert config_path.read_text() == original
    assert json.loads(capsys.readouterr().out)["status"] == "success"


@pytest.mark.parametrize("name", ["", "run_*", "--all", "run_shell_command --all"])
def test_cli_invalid_tool_grant_is_rejected_before_execution(tmp_path, monkeypatch, capsys, name):
    cfg = GatewayConfig.load(_write(tmp_path))
    monkeypatch.setattr(cli, "_load", lambda _: cfg)

    def forbidden(*args, **kwargs):
        pytest.fail("Invalid grants must not start a task")

    monkeypatch.setattr(external_sub, "run_external_sub", forbidden)
    args = SimpleNamespace(status=False, model=None, allow_tool=[name])
    assert cli.cmd_sub(args) == 2
    assert "Tool grants" in capsys.readouterr().err


def test_cli_unconfigured_seatmux_does_not_ignore_explicit_grants(tmp_path, monkeypatch, capsys):
    cfg = GatewayConfig.load(_write(tmp_path))
    cfg.external_sub = None
    monkeypatch.setattr(cli, "_load", lambda _: cfg)
    args = SimpleNamespace(status=False, model=None, allow_tool=["run_shell_command"])
    assert cli.cmd_sub(args) == 2
    assert "SeatMux" in capsys.readouterr().err


def test_fixed_http_target_rejects_seatmux_grants_before_start(tmp_path, monkeypatch, capsys):
    cfg = GatewayConfig.load(_write(tmp_path))
    monkeypatch.setattr(cli, "_load", lambda _: cfg)
    prompt = io.StringIO("Do not run this task by ignoring authorization arguments")
    monkeypatch.setattr(cli.sys, "stdin", prompt)

    def forbidden(*args, **kwargs):
        pytest.fail("A non-SeatMux target must not launch by silently ignoring authorization arguments")

    monkeypatch.setattr(sub_executor, "run_target", forbidden)
    args = SimpleNamespace(status=False, model="cpa-luna", allow_tool=["run_command"],
        cwd=str(tmp_path), timeout=30, gateway_url="http://127.0.0.1:8000")
    assert cli.cmd_sub(args) == 2
    assert "SeatMux" in capsys.readouterr().err
    assert prompt.tell() == 0


def test_cli_status_does_not_accept_execution_grants(tmp_path, monkeypatch, capsys):
    cfg = GatewayConfig.load(_write(tmp_path))
    monkeypatch.setattr(cli, "_load", lambda _: cfg)
    args = SimpleNamespace(status=True, allow_tool=["run_shell_command"])
    assert cli.cmd_sub(args) == 2
    assert "status" in capsys.readouterr().err
