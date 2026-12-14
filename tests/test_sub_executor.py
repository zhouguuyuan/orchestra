"""Unified entrypoint: two backends, fact fields, environment binding, no replay on failure and process-group cleanup."""
from __future__ import annotations

import io
import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestra import sub_executor as sub
from orchestra.external_sub import ExternalSub
from orchestra.targets import ExecutionTarget

pytestmark = pytest.mark.usefixtures("registered_service")


@pytest.fixture
def target():
    return ExecutionTarget("cpa", "claude_code", "cpa", "gpt-test", "auto", "provider",
                           "provider", ("messages",), "agentos-target-cpa")


def fake_cli(tmp_path, monkeypatch, body):
    path = tmp_path / "fake-claude"
    path.write_text("#!/usr/bin/env python3\n" + body)
    path.chmod(0o700)
    monkeypatch.setattr(sub.shutil, "which", lambda _: str(path))
    return path


def test_native_agent_binds_gateway_and_preserves_safety_context(tmp_path, monkeypatch, target):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL_FORCE", "1")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://wrong.invalid")
    fake_cli(tmp_path, monkeypatch, '''import json,os,sys
args=sys.argv
assert args[args.index('--model')+1]=='agentos-target-cpa'
assert os.environ['ANTHROPIC_BASE_URL']=='http://127.0.0.1:19999'
assert os.environ['CLAUDECODE']=='1'
assert os.environ['CLAUDE_CODE_SUBAGENT_MODEL_FORCE']=='1'
assert 'skip-permissions' not in ' '.join(args)
assert json.loads(args[args.index('--settings')+1])['env']['ANTHROPIC_BASE_URL']==os.environ['ANTHROPIC_BASE_URL']
assert sys.stdin.read()=='read task'
print(json.dumps({'result':'read result','subtype':'success','is_error':False,'permission_denials':[], 'usage':{'input_tokens':4}}))
''')
    result, code, _ = sub.run_target(target, None, "read task", str(tmp_path), 5,
                                    "http://127.0.0.1:19999")
    assert code == 0 and result["response"] == "read result"
    assert result["account"] == {"mode": "auto", "ref": "provider"}
    assert result["selected_account"] is None and result["served_model"] is None
    assert result["gateway"] == "cpa" and result["agent"] == "claude_code"


@pytest.mark.parametrize("payload,exit_code,expected", [
    ({"result": "partial", "subtype": "success", "is_error": False}, 3, "native_agent_failed"),
    ({"result": "partial", "subtype": "error_max_turns", "is_error": True}, 0, "native_agent_failed"),
    ({"result": "", "subtype": "success", "is_error": False}, 0, "native_agent_failed"),
    ({"result": "partial", "subtype": "success", "is_error": False,
      "permission_denials": [{"tool_name": "Read"}]}, 0, "permission_denied"),
    (["not a terminal object"], 0, "invalid_result"),
])
def test_native_terminal_failure_not_success(tmp_path, monkeypatch, target, payload, exit_code, expected):
    fake_cli(tmp_path, monkeypatch,
             f"import sys\nprint({json.dumps(payload)!r})\nsys.exit({exit_code})\n")
    result, code, _ = sub.run_target(target, None, "task", str(tmp_path), 5)
    assert code == 1 and result["error"]["code"] == expected
    assert result["selected_account"] is None


@pytest.mark.parametrize("task_timeout", [100, 900])
def test_seatmux_uses_same_result_contract_and_actual_account(tmp_path, monkeypatch, target, task_timeout):
    calls = []
    hydrogen = replace(target, id="hydrogen4", agent="agy", gateway="seatmux", provider=None,
                       alias=None, model="gemini-4-hydrogen-medium", account_ref="antigravity")
    def run(spec, prompt, cwd):
        calls.append((spec, prompt, cwd))
        return {"status": "success", "agent": "antigravity", "account": "real-seat-account",
                "response": "file task result", "native_exit_code": 0}, 0, ""
    monkeypatch.setattr(sub, "run_external_sub", run)
    external = ExternalSub("/bin/true", str(tmp_path / "state"), 300)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    result, code, _ = sub.run_target(hydrogen, external, "task", str(workspace), task_timeout)
    assert code == 0 and len(calls) == 1 and calls[0][0].timeout == task_timeout
    assert result["selected_account"] == "real-seat-account"
    assert result["account"] == {"mode": "auto", "ref": "antigravity"}
    assert result["agent"] == "agy" and result["native_agent"] == "antigravity"


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), True, 3601])
def test_invalid_timeout_starts_nothing(tmp_path, monkeypatch, target, timeout):
    monkeypatch.setattr(sub.subprocess, "Popen", lambda *a, **k: pytest.fail("must not dispatch"))
    result, code, _ = sub.run_target(target, None, "task", str(tmp_path), timeout)
    assert code == 2 and result["error"]["code"] == "invalid_timeout"


def test_state_ancestor_and_descendant_rejected(tmp_path, target):
    state = tmp_path / "state"
    child = state / "child"
    child.mkdir(parents=True)
    spec = ExternalSub("/bin/true", str(state))
    for workspace in (tmp_path, state, child, Path.home(), Path("/")):
        result, code, _ = sub.run_target(target, spec, "task", str(workspace), 5)
        assert code == 2 and result["error"]["code"] == "invalid_cwd"


@pytest.mark.parametrize("url", ["https://outside.invalid", "http://user:secret@127.0.0.1:8000",
                                  "http://127.0.0.1:8000/path", "http://127.0.0.1:8000?x=1"])
def test_invalid_gateway_rejected_before_execution(tmp_path, target, url):
    result, code, _ = sub.run_target(target, None, "task", str(tmp_path), 5, url)
    assert code == 2 and result["error"]["code"] == "invalid_gateway"


def test_timeout_cleans_owned_descendants(tmp_path, monkeypatch, target):
    fake_cli(tmp_path, monkeypatch, '''import subprocess,time,pathlib
p=subprocess.Popen(['python3','-c','import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(60)'])
pathlib.Path('child.pid').write_text(str(p.pid))
time.sleep(60)
''')
    result, code, _ = sub.run_target(target, None, "task", str(tmp_path), 1)
    assert code == 124 and result["error"]["code"] == "timeout"
    pid = int((tmp_path / "child.pid").read_text())
    status = Path(f"/proc/{pid}/status")
    # An orphan may already be reaped or temporarily zombie, but must not remain active.
    try:
        state = status.read_text()
    except (FileNotFoundError, ProcessLookupError):
        pass  # Init reaped it during reading, also satisfying the inactive assertion.
    else:
        assert "State:\tZ" in state


def test_status_does_not_launch_cli(monkeypatch, target):
    monkeypatch.setattr(sub.subprocess, "Popen", lambda *a, **k: pytest.fail("read only"))
    assert sub.NativeAgentExecutor().status(target)["generation_verified"] is False


def test_workbuddy_target_uses_own_gateway_identity(tmp_path, monkeypatch, target):
    wk = replace(target, id="wk-hy4", gateway="workbuddy", model="hy4-preview-f",
                 provider="workbuddy_hy4", account_ref="workbuddy_hy4", account_mode="configured",
                 alias="agentos-target-wk-hy4")
    fake_cli(tmp_path, monkeypatch, '''import json,sys
assert sys.argv[sys.argv.index('--model')+1]=='agentos-target-wk-hy4'
print(json.dumps({'result':'mock WK file result','subtype':'success','is_error':False}))
''')
    result, code, _ = sub.run_target(wk, None, "mock task", str(tmp_path), 5)
    assert code == 0 and result["gateway"] == "workbuddy"
    assert result["account_ref"] == "workbuddy_hy4" and result["selected_account"] is None


def test_cloud_mode_cannot_redirect_gateway_task(tmp_path, monkeypatch, target):
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setattr(sub.shutil, "which", lambda _: "/bin/true")
    monkeypatch.setattr(sub.subprocess, "Popen", lambda *a, **k: pytest.fail("must not dispatch"))
    result, code, _ = sub.run_target(target, None, "task", str(tmp_path), 5)
    assert code == 2 and result["error"]["code"] == "gateway_binding_conflict"


def test_cli_legacy_external_dispatch_still_works(tmp_path, monkeypatch, capsys):
    from orchestra import cli
    monkeypatch.setattr(cli, "_load", lambda _: SimpleNamespace(model_pools={}, execution_targets={}, external_sub=None))
    monkeypatch.setattr("orchestra.external_sub.run_external_sub", lambda *a: ({"status": "success"}, 0, ""))
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("legacy task"))
    args = SimpleNamespace(status=False, model=None, cwd=str(tmp_path))
    assert cli.cmd_sub(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "success"
