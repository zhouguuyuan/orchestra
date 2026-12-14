"""Full task pool: select before execution; unknown state/started tasks cannot silently degrade."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from orchestra import sub_pool
from orchestra.targets import ExecutionTarget


@pytest.fixture
def cfg(registered_service):
    targets = {
        "wk-hy4": ExecutionTarget("wk-hy4", "claude_code", "workbuddy", "hy4-preview-f",
                                  "configured", "wk", "wk", ("messages",), "agentos-target-wk-hy4"),
        "hydrogen4": ExecutionTarget("hydrogen4", "agy", "seatmux", "gemini-4-hydrogen-medium",
                                     "auto", "antigravity", None, ("native_task",), None),
        "cpa-luna": ExecutionTarget("cpa-luna", "claude_code", "cpa", "gpt-5.6-luna",
                                    "auto", "luna", "luna", ("messages",), "agentos-target-cpa-luna"),
    }
    return SimpleNamespace(execution_targets=targets,
                           model_pools={"agentos-subordinate": tuple(targets)}, external_sub=None)


def install(monkeypatch, cfg, *, wk=False, native=None):
    calls = []
    monkeypatch.setattr(sub_pool, "fetch_admission", lambda *a: {
        "pool": list(cfg.model_pools["agentos-subordinate"]),
        "targets": {key: {"target": target.to_dict(), "eligible": wk if key == "wk-hy4" else True,
                           "reason": "ok" if key != "wk-hy4" or wk else "Breaker recovering"}
                    for key, target in cfg.execution_targets.items() if target.provider is not None},
    })
    def run(target, *args):
        calls.append(target.id)
        if target.agent == "agy" and native is not None:
            return native
        return {"status": "success", "target_id": target.id, "response": "Actual task result"}, 0, ""
    monkeypatch.setattr(sub_pool, "run_target", run)
    monkeypatch.setattr("orchestra.external_sub.external_status", lambda _: pytest.fail("Fallback must not depend on quota snapshots"))
    return calls


def dispatch(cfg, tmp_path):
    return sub_pool.run_pool(cfg, "Read-only project analysis", str(tmp_path), 30)


def no_eligible():
    return ({"status": "error", "seatmux_exit_code": 1, "native_exit_code": None,
             "selected_account": None, "error": {"code": "no_eligible_account", "message": "no eligible accounts"}}, 1, "Original diagnostic")


def test_unavailable_first_executes_gemini_not_luna(cfg, tmp_path, monkeypatch):
    calls = install(monkeypatch, cfg)
    result, code, _ = dispatch(cfg, tmp_path)
    assert code == 0 and calls == ["hydrogen4"]
    assert result["selection"]["skipped"][0]["target_id"] == "wk-hy4"
    assert result["selection"]["order"] == ["wk-hy4", "hydrogen4", "cpa-luna"]


def test_recovered_first_is_selected_for_new_task(cfg, tmp_path, monkeypatch):
    calls = install(monkeypatch, cfg, wk=True)
    assert dispatch(cfg, tmp_path)[1] == 0
    assert calls == ["wk-hy4"]


@pytest.mark.parametrize("error", ["permission_denied", "timeout", "invalid_result", "auth_failed"])
def test_started_or_unproven_failure_never_replays(cfg, tmp_path, monkeypatch, error):
    failure = ({"status": "error", "error": {"code": error}, "response": "Partial result"}, 1, "Failure evidence")
    calls = install(monkeypatch, cfg, native=failure)
    result, code, diagnostic = dispatch(cfg, tmp_path)
    assert code == 1 and calls == ["hydrogen4"]
    assert result["error"]["code"] == error and diagnostic == "Failure evidence"


def test_prestart_no_account_advances_without_reading_quota(cfg, tmp_path, monkeypatch):
    calls = install(monkeypatch, cfg, native=no_eligible())
    result, code, diagnostic = dispatch(cfg, tmp_path)
    assert code == 0 and calls == ["hydrogen4", "cpa-luna"]
    skipped = result["selection"]["skipped"][1]
    assert skipped["reason"] == "no_eligible_account"  # Never label unknown/expired/busy as exhausted.
    assert skipped["error"] == no_eligible()[0]["error"] and skipped["seatmux_exit_code"] == 1
    assert "Original diagnostic" in diagnostic


@pytest.mark.parametrize("error", ["seatmux_unavailable", "not_configured", "no_available_account", "agent_not_installed"])
def test_explicit_prestart_unavailability_advances(cfg, tmp_path, monkeypatch, error):
    failure = ({"status": "error", "native_started": False, "error": {"code": error}}, 1, "Pre-start failure")
    calls = install(monkeypatch, cfg, native=failure)
    result, code, diagnostic = dispatch(cfg, tmp_path)
    assert code == 0 and calls == ["hydrogen4", "cpa-luna"]
    assert result["selection"]["skipped"][1]["reason"] == error and diagnostic == "Pre-start failure"


@pytest.mark.parametrize("change", [
    {"native_started": True}, {"native_started": 0}, {"native_exit_code": 1},
    {"selected_account": "chosen"}, {"response": "Partial result"}, {"permission_denials": ["Write"]},
    {"seatmux_exit_code": 0}, {"seatmux_exit_code": None},
    {"native_started": False, "error": {"code": "permission_denied"}},
    {"native_started": False, "error": {"code": "timeout"}},
    {"error": {"code": "seatmux_unavailable"}},
])
def test_no_replay_without_safe_prestart_proof(cfg, tmp_path, monkeypatch, change):
    receipt, _, diagnostic = no_eligible()
    receipt.update(change)
    calls = install(monkeypatch, cfg, native=(receipt, 1, diagnostic))
    result, code, _ = dispatch(cfg, tmp_path)
    assert code == 1 and calls == ["hydrogen4"]
    assert result["error"] == receipt["error"]


def test_all_targets_unavailable_reports_pool_not_first_error(cfg, tmp_path, monkeypatch):
    calls = install(monkeypatch, cfg, native=no_eligible())
    admission = sub_pool.fetch_admission("unused")
    admission["targets"]["cpa-luna"].update(eligible=False, reason="quota_exhausted")
    monkeypatch.setattr(sub_pool, "fetch_admission", lambda *a: admission)
    result, code, _ = dispatch(cfg, tmp_path)
    assert code == 1 and calls == ["hydrogen4"]
    assert result["error"]["code"] == "no_target_available"
    assert [row["target_id"] for row in result["selection"]["skipped"]] == list(cfg.execution_targets)


@pytest.mark.parametrize("failure", ["not_configured", "seatmux_unavailable", "no_eligible_account"])
def test_real_seatmux_receipt_flows_to_next_executor(cfg, tmp_path, monkeypatch, failure):
    from orchestra.external_sub import ExternalSub
    from orchestra.sub_executor import NativeAgentExecutor, SubResult, run_target

    install(monkeypatch, cfg)
    monkeypatch.setattr(sub_pool, "run_target", run_target)
    if failure != "not_configured":
        executable = tmp_path / "seatmux"
        if failure == "no_eligible_account":
            executable.write_text('#!/usr/bin/env python3\nimport json,sys\nsys.stdin.read()\n'
                'print(json.dumps({"status":"error","error":{"code":"no_eligible_account","message":"busy"}}))\n'
                'sys.exit(1)\n')
            executable.chmod(0o700)
        cfg.external_sub = ExternalSub(str(executable), str(tmp_path / "state"), 30)
    calls = []

    def execute(self, task, target):
        calls.append(target.id)
        return SubResult(target, {"status": "success", "response": "Completed"}, 0)

    monkeypatch.setattr(NativeAgentExecutor, "execute", execute)
    workspace = tmp_path / "project"
    workspace.mkdir()
    result, code, _ = dispatch(cfg, workspace)
    assert code == 0 and calls == ["cpa-luna"] and result["target_id"] == "cpa-luna"
    assert result["selection"]["skipped"][1]["reason"] == failure


def test_live_configuration_mismatch_starts_nothing(cfg, tmp_path, monkeypatch):
    calls = install(monkeypatch, cfg)
    monkeypatch.setattr(sub_pool, "fetch_admission", lambda *a: {"pool": ["cpa-luna"], "targets": {}})
    result, code, _ = dispatch(cfg, tmp_path)
    assert code != 0 and calls == []
    assert result["error"]["code"] == "admission_unavailable"


def test_unreadable_admission_does_not_jump_to_another_executor(cfg, tmp_path, monkeypatch):
    calls = install(monkeypatch, cfg)
    def unavailable(*args):
        raise ValueError("Gateway admission read failed")
    monkeypatch.setattr(sub_pool, "fetch_admission", unavailable)
    result, code, _ = dispatch(cfg, tmp_path)
    assert code != 0 and calls == []
    assert result["error"]["code"] == "admission_unavailable"


def test_invalid_task_never_refreshes_quota_or_starts_executor(cfg, tmp_path, monkeypatch):
    calls = install(monkeypatch, cfg)
    monkeypatch.setattr(sub_pool, "fetch_admission", lambda *a: pytest.fail("invalid task must not query"))
    result, code, _ = sub_pool.run_pool(cfg, "", str(tmp_path), 30)
    assert code == 2 and result["error"]["code"] == "invalid_prompt" and not calls


def test_cli_default_uses_complete_pool_and_explicit_model_stays_fixed(cfg, tmp_path, monkeypatch, capsys):
    import io
    from orchestra import cli, sub_executor
    monkeypatch.setattr(cli, "_load", lambda _: cfg)
    calls = []
    monkeypatch.setattr(sub_pool, "run_pool", lambda *a: (calls.append("pool") or {"status": "success"}, 0, ""))
    monkeypatch.setattr(sub_executor, "run_target", lambda t, *a: (calls.append(t.id) or {"status": "success"}, 0, ""))
    for model in (None, "hydrogen4"):
        monkeypatch.setattr(cli.sys, "stdin", io.StringIO("read task"))
        args = SimpleNamespace(status=False, model=model, cwd=str(tmp_path), timeout=30,
                               gateway_url="http://127.0.0.1:8000")
        assert cli.cmd_sub(args) == 0
        capsys.readouterr()
    assert calls == ["pool", "hydrogen4"]
