"""Consume ACP completion evidence and real process exit separately; SIGTERM alone is not success."""
import importlib.util
import json
from pathlib import Path

import pytest

from orchestra.external_sub import native_task_completed, run_external_sub
from test_external_sub import fake

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("external_sub_release_contract", ROOT / "staging/external_sub_release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


def acp_result(original, code=-15):
    return {**original, "protocol": "acp", "stop_reason": "end_turn",
            "auth_method": "oauth-personal", "native_exit_code": code,
            "process_cleanup": "exited" if code == 0 else "terminated"}


@pytest.mark.parametrize("code", [0, -15])
def test_protocol_success_keeps_actual_exit_and_passes_same_release_contract(fake, code):
    config, cwd, original = fake
    value = acp_result(original, code)
    value["response"] = release.MARKER
    (cwd / "result.json").write_text(json.dumps(value))
    result, exit_code, _ = run_external_sub(config, "Execute this task once only", str(cwd))
    assert exit_code == 0 and result["status"] == "success"
    assert result["native_exit_code"] == code
    assert result["served_model"] is None
    release._check_result(result)


@pytest.mark.parametrize("defect", [
    {"protocol": None}, {"protocol": "other"}, {"stop_reason": None},
    {"stop_reason": "max_tokens"}, {"auth_method": "api-key"}, {"auth_method": None},
    {"process_cleanup": None}, {"process_cleanup": "killed"},
    {"process_cleanup": "exited"}, {"native_exit_code": -9},
    {"native_exit_code": 1}, {"native_exit_code": False},
    {"native_exit_code": 0}, {"status": "error"},
    {"error": {"code": "permission_required"}},
    {"permission_denials": [{"tool_name": "Read"}]},
])
def test_incomplete_or_forged_negative_exit_never_passes(fake, defect):
    config, cwd, original = fake
    value = {**acp_result(original), **defect, "response": release.MARKER}
    assert not native_task_completed(value)
    (cwd / "result.json").write_text(json.dumps(value))
    result, code, _ = run_external_sub(config, "task", str(cwd))
    assert code == 1 and result["status"] == "error"
    with pytest.raises(ValueError):
        release._check_result(result)


def test_legacy_zero_exit_remains_compatible_but_signal_alone_is_not_success():
    assert native_task_completed({"status": "success", "native_exit_code": 0})
    assert not native_task_completed({"status": "success", "native_exit_code": -15})
    assert not native_task_completed({"status": "success", "native_exit_code": False})
