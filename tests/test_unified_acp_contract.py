"""ACP completion contract for staging/unified_sub_verify.py; do not mock the function under test."""
from __future__ import annotations

import importlib.util
import json
import signal
from pathlib import Path

import pytest

from orchestra.targets import ExecutionTarget

_SPEC = importlib.util.spec_from_file_location(
    "unified_sub_verify",
    Path(__file__).resolve().parents[1] / "staging" / "unified_sub_verify.py",
)
_VERIFY = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(_VERIFY)


def _make_agy_row(**result_overrides) -> dict:
    target = ExecutionTarget(
        id="hydrogen4",
        agent="agy",
        gateway="seatmux",
        model="gemini-4-hydrogen-medium",
        account_mode="auto",
        account_ref="antigravity",
        provider=None,
        capabilities=("native_task",),
        alias=None,
    ).to_dict()
    expected = {"marker": "acp-contract-marker-01", "total": 113}
    result = {
        "target_id": target["id"],
        "agent": target["agent"],
        "gateway": target["gateway"],
        "model": target["model"],
        "account": target["account"],
        "requested_model": target["model"],
        "status": "success",
        "error": None,
        "permission_denials": [],
        "seatmux_exit_code": 0,
        "selected_account": "synthetic-agy-account",
        "protocol": "acp",
        "stop_reason": "end_turn",
        "auth_method": "oauth-personal",
        "process_cleanup": "terminated",
        "native_exit_code": -signal.SIGTERM,
        "response": json.dumps(expected),
    }
    result.update(result_overrides)
    return {
        "target": target,
        "exit_code": 0,
        "result": result,
        "file_result_consumed": True,
        "expected": expected,
    }


def _make_claude_row(**result_overrides) -> dict:
    target = ExecutionTarget(
        id="cpa-luna",
        agent="claude_code",
        gateway="cpa",
        model="gpt-test",
        account_mode="auto",
        account_ref="cpa",
        provider="cpa",
        capabilities=("messages",),
        alias="agentos-target-cpa-luna",
    ).to_dict()
    expected = {"marker": "acp-contract-marker-02", "total": 113}
    result = {
        "target_id": target["id"],
        "agent": target["agent"],
        "gateway": target["gateway"],
        "model": target["model"],
        "account": target["account"],
        "requested_model": target["model"],
        "status": "success",
        "subtype": "success",
        "is_error": False,
        "permission_denials": [],
        "native_exit_code": 0,
        "response": json.dumps(expected),
    }
    result.update(result_overrides)
    return {
        "target": target,
        "exit_code": 0,
        "result": result,
        "file_result_consumed": True,
        "expected": expected,
    }


@pytest.mark.parametrize(
    ("process_cleanup", "native_exit_code"),
    [
        ("terminated", -15),
        ("exited", 0),
    ],
)
def test_agy_acp_positive_cases(process_cleanup: str, native_exit_code: int) -> None:
    row = _make_agy_row(process_cleanup=process_cleanup, native_exit_code=native_exit_code)
    assert _VERIFY._valid_case(row) is True


@pytest.mark.parametrize(
    "missing_key",
    ["stop_reason", "auth_method", "process_cleanup", "native_exit_code"],
)
def test_agy_acp_missing_fields_rejected(missing_key: str) -> None:
    row = _make_agy_row()
    row["result"].pop(missing_key)
    assert _VERIFY._valid_case(row) is False


@pytest.mark.parametrize(
    "override",
    [
        {"auth_method": "api-key"},
        {"auth_method": None},
        {"auth_method": ""},
        {"error": {"code": "auth_required", "message": "oauth-personal required"}},
        {"stop_reason": "cancelled"},
        {"stop_reason": "max_tokens"},
        {"stop_reason": None},
        {"protocol": "legacy"},
        {"protocol": ""},
    ],
)
def test_agy_acp_auth_and_protocol_errors_rejected(override: dict) -> None:
    row = _make_agy_row(**override)
    assert _VERIFY._valid_case(row) is False


@pytest.mark.parametrize("native_exit_code", [-1, -2, -9, -11, -14, -137, False])
@pytest.mark.parametrize("process_cleanup", ["terminated", "exited"])
def test_agy_acp_arbitrary_negative_exit_rejected(
    native_exit_code: int | bool, process_cleanup: str
) -> None:
    row = _make_agy_row(process_cleanup=process_cleanup, native_exit_code=native_exit_code)
    assert _VERIFY._valid_case(row) is False


@pytest.mark.parametrize(
    ("process_cleanup", "native_exit_code"),
    [
        ("terminated", 0),
        ("exited", -15),
        ("killed", -15),
        ("killed", 0),
        (None, -15),
        (None, 0),
    ],
)
def test_agy_acp_cleanup_mismatch_rejected(
    process_cleanup: str | None, native_exit_code: int
) -> None:
    row = _make_agy_row(process_cleanup=process_cleanup, native_exit_code=native_exit_code)
    assert _VERIFY._valid_case(row) is False


def test_agy_legacy_without_protocol_only_accepts_zero() -> None:
    legacy_ok = _make_agy_row(native_exit_code=0)
    for key in ("protocol", "stop_reason", "auth_method", "process_cleanup"):
        legacy_ok["result"].pop(key)
    assert _VERIFY._valid_case(legacy_ok) is True

    legacy_neg = _make_agy_row(native_exit_code=-15)
    for key in ("protocol", "stop_reason", "auth_method", "process_cleanup"):
        legacy_neg["result"].pop(key)
    assert _VERIFY._valid_case(legacy_neg) is False


def test_claude_code_cannot_use_acp_evidence_to_accept_sigterm() -> None:
    baseline = _make_claude_row()
    assert _VERIFY._valid_case(baseline) is True

    acp_spoofed = _make_claude_row(
        protocol="acp",
        stop_reason="end_turn",
        auth_method="oauth-personal",
        process_cleanup="terminated",
        native_exit_code=-15,
    )
    assert _VERIFY._valid_case(acp_spoofed) is False
