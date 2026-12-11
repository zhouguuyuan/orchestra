"""`staging/cpa_native_matrix.py` 的聚焦契约测试。

真实矩阵用例会**实际执行**固定官方 CPA binary（tag v8.0.57，
SHA256 ``047e...c985``），配合本机 Landlock 与 literal loopback 假 CloudCode
上游；不 skip、不 mock 掉 binary。其余用例是纯负控，只调用现有公开函数接口。
全部凭据仍是 ``fake-`` 前缀合成值，不接触 Google / 真实账户。
"""
from __future__ import annotations

import hashlib
import json
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "staging"))

import cpa_native_matrix as matrix  # noqa: E402  （必须在 sys.path 调整之后导入）


# --------------------------------------------------------------------------- 夹具


@pytest.fixture(scope="module")
def real_run(tmp_path_factory: pytest.TempPathFactory):
    """真实跑一次矩阵；证据写进 pytest 的 tmp_path，失败也必须落盘。"""
    output = tmp_path_factory.mktemp("cpa-native-matrix") / "evidence.json"
    exit_code = matrix.run_matrix(output, timeout=5.0)
    assert output.exists(), "run_matrix 失败时也必须写证据"
    evidence = json.loads(output.read_text(encoding="utf-8"))
    return exit_code, evidence, output


def _cases(evidence: dict) -> dict[str, dict]:
    return {item["name"]: item for item in evidence["cases"]}


# --------------------------------------------------------------------------- 真实矩阵


def test_real_matrix_executes_binary_and_covers_all_required_cases(real_run):
    exit_code, evidence, output = real_run

    # 真实跑通：不允许 skip/mock；退出码、证据与 0600 落盘都必须是绿灯。
    assert exit_code == 0, evidence.get("error") or evidence.get("cpa_log_tail")
    assert evidence["ok"] is True
    assert stat.S_IMODE(output.stat().st_mode) == 0o600

    names = [item["name"] for item in evidence["cases"]]
    assert len(matrix.REQUIRED_CASES) == 10
    assert len(names) == len(set(names)) == 10
    assert set(names) == set(matrix.REQUIRED_CASES)
    assert all(item["ok"] for item in evidence["cases"]), [
        (item["name"], item.get("error"))
        for item in evidence["cases"]
        if not item["ok"]
    ]

    # 固定官方 binary + SHA：测试自己重算，不信证据自报。
    binary = Path(evidence["binary"])
    assert binary == matrix.cpa.DEFAULT_BINARY
    assert evidence["expected_sha256"] == matrix.cpa.EXPECTED_SHA256
    actual_sha = hashlib.sha256(binary.read_bytes()).hexdigest()
    assert actual_sha == evidence["binary_sha256"] == matrix.cpa.EXPECTED_SHA256

    # 隔离边界：Landlock 生效、端口不碰生产、无真实凭据。
    assert evidence["landlock_abi"] >= 4
    assert evidence["mock_port"] != evidence["cpa_port"]
    assert evidence["mock_port"] not in matrix.cpa.PROTECTED_PORTS
    assert evidence["cpa_port"] not in matrix.cpa.PROTECTED_PORTS
    assert evidence["zero_real_credentials"] is True
    assert "not issued or verified by Google" in evidence["synthetic_signature_note"]


def test_upstream_paths_tools_roundtrip_and_failure_rejections(real_run):
    _, evidence, _ = real_run
    cases = _cases(evidence)
    requests = evidence["mock_requests"]

    generate = [r for r in requests
                if r["path"] == "/v1internal:generateContent"]
    stream = [r for r in requests
              if r["path"] == "/v1internal:streamGenerateContent"]
    assert generate and stream
    assert any(
        r["project"] == matrix.PROJECT_A
        and r["requestType"] == "agent"
        and r["userAgent"] == "antigravity"
        for r in generate
    )

    # 真实上游路径：非流式 / SSE 各自的固定 CPA 路由。
    assert cases["native_google_to_anthropic_nonstream"]["upstream_path"] == (
        "POST /v1internal:generateContent"
    )
    assert cases["native_google_to_anthropic_sse"]["upstream_path"] == (
        "POST /v1internal:streamGenerateContent?alt=sse"
    )

    # 双 tool 往返：上游记录与 functionResponse 一一对应。
    tools = cases["two_tool_use_and_tool_result_roundtrip"]["detail"]
    assert [c["name"] for c in tools["mock_function_calls"]] == [
        "lookup_alpha", "lookup_beta",
    ]
    assert [c["id"] for c in tools["mock_function_calls"]] == [
        r["id"] for r in tools["mock_function_responses"]
    ]
    assert [r["result"] for r in tools["mock_function_responses"]] == [
        "alpha=42", "beta=43",
    ]
    assert tools["second_text"] == "tools complete"

    # 坏 prefix：本地 400 拒绝，且没有新增任何上游 generateContent 请求。
    wrong = cases["wrong_prefix_rejected_without_upstream"]["detail"]
    assert wrong["client_status"] == 400
    assert wrong["upstream_untouched"] is True
    assert (
        wrong["mock_generate_requests_before"]
        == wrong["mock_generate_requests_after"]
    )

    # 截断 SSE：没有 message_stop，必须显式 error，不能被当成干净结束。
    cut = cases["truncated_sse_not_success"]["detail"]
    assert cut["saw_message_stop"] is False
    assert cut["saw_error"] is True
    assert cut["upstream_request_observed"] is True

    # 401/429/500：上游错误不能伪装成成功或被本地吞掉。
    for name in (
        "upstream_401_not_success",
        "upstream_429_not_success",
        "upstream_500_not_success",
    ):
        detail = cases[name]["detail"]
        assert detail["client_status"] >= 400
        assert detail["upstream_request_observed"] is True


# --------------------------------------------------------------------------- usage 契约


def test_usage_is_accounted_not_hidden_by_green_status(real_run):
    """首轮证据 ``cases[0].detail.usage`` 曾是 null，不能用绿灯掩盖记账缺失。

    根因是假上游非流式分支漏写 ``response.usageMetadata``，而非官方 binary
    不返 usage：``internal/translator/gemini/claude/gemini_claude_response.go``
    在 input/output 均为 0 且没有 ``usageMetadata`` 时删除 ``usage`` 字段。
    本用例只对合成上游的 usage 记账做断言，不声称是 Google 真实计费值。
    """
    _, evidence, _ = real_run
    cases = _cases(evidence)

    nonstream = cases["native_google_to_anthropic_nonstream"]["detail"]
    assert nonstream["usage"] is not None
    assert nonstream["usage_accounted"] is True
    assert nonstream["usage"]["input_tokens"] > 0
    assert nonstream["usage"]["output_tokens"] > 0

    sse = cases["native_google_to_anthropic_sse"]["detail"]
    assert sse["usage"] is not None
    assert sse["usage_accounted"] is True
    assert sse["usage"]["input_tokens"] > 0
    assert sse["usage"]["output_tokens"] > 0


def test_mock_usage_metadata_shape_is_explicit():
    """官方 executor/translator 期望显式 usageMetadata，不能靠字段缺省。"""
    usage = matrix._usage(prompt=7, candidates=3)
    wrapped = matrix._wrapped_response(
        [{"text": "x"}], response_id="resp-test", usage=usage
    )
    assert wrapped["response"]["usageMetadata"] == usage

    omitted = matrix._wrapped_response([{"text": "x"}], response_id="resp-test")
    assert "usageMetadata" not in omitted["response"]

    mock = matrix.CloudCodeMock()
    status, payload = mock._generate({
        "request": {
            "contents": [{
                "role": "user",
                "parts": [{"text": "[matrix:text:nonstream] ping"}],
            }],
        },
    })
    assert status == 200
    assert "usageMetadata" in payload["response"]


# --------------------------------------------------------------------------- 纯负控


def test_evidence_ok_rejects_missing_or_failed_cases():
    good = [{"name": name, "ok": True} for name in matrix.REQUIRED_CASES]
    assert matrix._evidence_ok(good) is True
    assert matrix._evidence_ok([]) is False
    assert matrix._evidence_ok(good[:-1]) is False

    failed = [dict(item) for item in good]
    failed[4]["ok"] = False
    assert matrix._evidence_ok(failed) is False

    # 顺序无关；额外用例也不能掩盖任何缺项。
    assert matrix._evidence_ok(list(reversed(good))) is True
    assert matrix._evidence_ok([*good, {"name": "extra", "ok": True}]) is True
    assert matrix._evidence_ok([*good[:-1], {"name": "extra", "ok": True}]) is False


def _sse(event: str, payload: dict) -> list[str]:
    return [f"event: {event}", "data: " + json.dumps(payload)]


def test_parse_anthropic_sse_complete_stream():
    lines = (
        _sse("message_start", {
            "type": "message_start",
            "message": {"usage": {"input_tokens": 5}},
        })
        + _sse("content_block_start", {
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "text", "text": ""},
        })
        + _sse("content_block_delta", {
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": "ok"},
        })
        + _sse("content_block_stop", {
            "type": "content_block_stop", "index": 0,
        })
        + _sse("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"input_tokens": 5, "output_tokens": 2},
        })
        + _sse("message_stop", {"type": "message_stop"})
    )
    parsed = matrix.parse_anthropic_sse(lines)
    assert parsed["saw_message_stop"] is True
    assert parsed["saw_error"] is False
    assert parsed["stop_reason"] == "end_turn"
    assert parsed["text"] == "ok"
    assert parsed["usage"] == {"input_tokens": 5, "output_tokens": 2}


def test_parse_anthropic_sse_without_message_stop_is_not_a_clean_end():
    lines = (
        _sse("content_block_start", {
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "text", "text": ""},
        })
        + _sse("content_block_delta", {
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": "partial"},
        })
        + _sse("content_block_stop", {
            "type": "content_block_stop", "index": 0,
        })
    )
    parsed = matrix.parse_anthropic_sse(lines)
    assert parsed["text"] == "partial"
    assert parsed["saw_message_stop"] is False
    assert parsed["saw_error"] is False


def test_parse_anthropic_sse_only_thinking_is_not_visible_text():
    lines = (
        _sse("content_block_start", {
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "thinking", "thinking": ""},
        })
        + _sse("content_block_delta", {
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "plan"},
        })
        + _sse("content_block_stop", {
            "type": "content_block_stop", "index": 0,
        })
        + _sse("message_stop", {"type": "message_stop"})
    )
    parsed = matrix.parse_anthropic_sse(lines)
    assert parsed["blocks"][0]["thinking"] == "plan"
    assert parsed["text"] == ""
    assert parsed["text"].strip() == ""


def test_parse_anthropic_sse_error_event_is_rejected():
    parsed = matrix.parse_anthropic_sse(_sse("error", {
        "type": "error",
        "error": {"type": "api_error", "message": "synthetic cut"},
    }))
    assert parsed["saw_error"] is True
    assert parsed["saw_message_stop"] is False
