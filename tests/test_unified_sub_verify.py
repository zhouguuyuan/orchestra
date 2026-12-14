"""Staging unified-task evidence binds current targets and actual tool consumption."""
import copy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from orchestra.targets import ExecutionTarget

spec = importlib.util.spec_from_file_location("unified_sub_verify", Path(__file__).parents[1] / "staging/unified_sub_verify.py")
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)


@pytest.fixture
def fixture(monkeypatch, tmp_path):
    targets = {
        "cpa-luna": ExecutionTarget("cpa-luna", "claude_code", "cpa", "gpt-test", "auto", "cpa", "cpa", ("messages",), "agentos-target-cpa-luna"),
        "hydrogen4": ExecutionTarget("hydrogen4", "agy", "seatmux", "gemini-4-hydrogen-medium", "auto", "antigravity", None, ("native_task",), None),
    }
    cfg = SimpleNamespace(execution_targets=targets, model_pools={"agentos-subordinate": tuple(targets)})
    monkeypatch.setattr(verify.GatewayConfig, "load", lambda _: cfg)
    rows = []
    for target in targets.values():
        expected = {"marker": "synthetic-test-only", "total": 113}
        result = {key: target.to_dict()[key] for key in ["agent", "gateway", "model", "account"]}
        result.update(target_id=target.id, requested_model=target.model, status="success", native_exit_code=0,
                      seatmux_exit_code=0 if target.agent == "agy" else None, selected_account="test-account" if target.agent == "agy" else None,
                      subtype="success", is_error=False, response=json.dumps(expected))
        rows.append({"target": target.to_dict(), "result": result, "expected": expected,
                     "exit_code": 0, "file_result_consumed": True})
    path = tmp_path / "evidence.json"
    evidence = {"scope": "unified-sub-tasks", "result": "PASS", "cases": rows}
    return cfg, path, evidence


def test_complete_backend_evidence_matches_current_targets(fixture):
    _, path, evidence = fixture
    path.write_text(json.dumps(evidence))
    verify.check(Path("synthetic-candidate"), path)


@pytest.mark.parametrize("defect", ["missing_backend", "changed_gateway", "changed_account", "wrong_read",
                                     "nonzero_native", "nonzero_seatmux", "failed_status", "duplicate", "permission_denied"])
def test_wrong_or_incomplete_task_evidence_is_rejected(fixture, defect):
    _, path, evidence = fixture
    if defect == "missing_backend":
        evidence["cases"].pop()
    elif defect == "duplicate":
        evidence["cases"].append(copy.deepcopy(evidence["cases"][0]))
    elif defect == "changed_gateway":
        evidence["cases"][0]["target"]["gateway"] = "workbuddy"
    elif defect == "changed_account":
        evidence["cases"][0]["result"]["account"]["ref"] = "wrong-account"
    elif defect == "wrong_read":
        evidence["cases"][0]["result"]["response"] = '{"marker":"wrong","total":113}'
    elif defect == "nonzero_native":
        evidence["cases"][0]["result"]["native_exit_code"] = 1
    elif defect == "nonzero_seatmux":
        evidence["cases"][1]["result"]["seatmux_exit_code"] = 1
    elif defect == "permission_denied":
        evidence["cases"][0]["result"]["permission_denials"] = [{"tool_name": "Read"}]
    elif defect == "failed_status":
        evidence["cases"][0]["result"]["status"] = "error"
    path.write_text(json.dumps(evidence))
    with pytest.raises(ValueError):
        verify.check(Path("synthetic-candidate"), path)


def test_pool_scope_requires_actual_default_entrypoint_evidence(fixture):
    cfg, path, evidence = fixture
    path.write_text(json.dumps(evidence))
    with pytest.raises(ValueError, match="default full-pool entry"):
        verify.check(Path("synthetic-candidate"), path, require_pool=True)
    evidence["cases"][0]["result"]["selection"] = {
        "pool": "agentos-subordinate", "order": list(cfg.model_pools["agentos-subordinate"]),
    }
    path.write_text(json.dumps(evidence))
    verify.check(Path("synthetic-candidate"), path, require_pool=True)
    evidence["cases"][0]["result"]["selection"]["order"].reverse()
    path.write_text(json.dumps(evidence))
    with pytest.raises(ValueError, match="default full-pool entry"):
        verify.check(Path("synthetic-candidate"), path, require_pool=True)


def test_verify_creates_private_scratch_on_fresh_checkout(fixture, monkeypatch, tmp_path):
    cfg, path, evidence = fixture
    root = tmp_path / "fresh-checkout"
    root.mkdir()
    monkeypatch.setattr(verify, "ROOT", root)
    monkeypatch.setenv("CLAUDECODE", "preserved-native-context")
    calls = []

    def run(command, **kwargs):
        workspace = Path(command[command.index("--cwd") + 1])
        assert workspace.parent == root / "tmp"
        assert workspace.stat().st_mode & 0o777 == 0o700
        fixture_path = workspace / "input.json"
        assert fixture_path.stat().st_mode & 0o777 == 0o600
        data = json.loads(fixture_path.read_text())
        assert data["marker"] not in kwargs["input"]
        assert kwargs["env"]["CLAUDECODE"] == "preserved-native-context"
        target_id = command[command.index("--model") + 1]
        row = next(row for row in evidence["cases"] if row["target"]["id"] == target_id)
        result = {**row["result"], "response": json.dumps({"marker": data["marker"], "total": sum(data["numbers"])})}
        calls.append(target_id)
        return SimpleNamespace(stdout=json.dumps(result), stderr="", returncode=0)

    monkeypatch.setattr(verify.subprocess, "run", run)
    for _ in range(2):
        result = verify.verify(Path("synthetic-candidate"), "http://test", path, list(cfg.execution_targets))
        assert result["result"] == "PASS"
        assert not list((root / "tmp").iterdir())
    assert (root / "tmp").stat().st_mode & 0o777 == 0o700
    assert calls == list(cfg.execution_targets) * 2


def test_response_parser_does_not_accept_only_a_marker():
    assert verify._json_response("synthetic-test-only") is None
    assert verify._json_response('```json\n{"marker":"x","total":113}\n```') == {"marker": "x", "total": 113}
