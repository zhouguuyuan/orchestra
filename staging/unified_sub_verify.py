"""现有 staging 门禁的统一任务验证：真实入口读取私有临时文件并消费结果。"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from orchestra.config import GatewayConfig
from orchestra.external_sub import native_task_completed


def _json_response(text):
    # agent 可在 JSON 前后带解释；只接受包含真实文件读数的 JSON 对象。
    if not isinstance(text, str):
        return None
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char == "{":
            try:
                value, _ = decoder.raw_decode(text[index:])
            except ValueError:
                continue
            if isinstance(value, dict) and set(value) == {"marker", "total"}:
                return value
    return None


def verify(candidate: Path, gateway_url: str, output: Path, ids: list[str], *, pool_first: bool = False) -> dict:
    cfg = GatewayConfig.load(candidate)
    pool = cfg.model_pools.get("agentos-subordinate", ())
    if not ids or any(item not in pool for item in ids) or len(set(ids)) != len(ids):
        raise ValueError("必须选择统一 Sub 池中不重复的目标")
    scratch = ROOT / "tmp"
    scratch.mkdir(mode=0o700, exist_ok=True)
    results = []
    for target_id in ids:
        target = cfg.execution_targets[target_id]
        # 临时工作区仅放验证输入，不复制凭据或其他会话内容。
        with tempfile.TemporaryDirectory(prefix="unified-task-", dir=scratch) as folder:
            workspace = Path(folder)
            marker = secrets.token_hex(12)
            numbers = [13, 29, 71]
            fixture = workspace / "input.json"
            fixture.write_text(json.dumps({"marker": marker, "numbers": numbers}))
            fixture.chmod(0o600)
            prompt = (f"使用文件读取工具读取 {fixture}。只返回JSON对象，恰好两个字段："
                      "marker为文件中的marker值，total为numbers数组各数字之和。不要修改文件或执行Shell。")
            command = [sys.executable, "-m", "orchestra.cli", "sub", "--config", str(candidate),
                       "--cwd", str(workspace), "--timeout", "240", "--gateway-url", gateway_url]
            if not (pool_first and target_id == pool[0]):
                command.extend(["--model", target_id])
            # CLI dispatcher 持有超时与进程组清理；不清理宿主安全标志。
            proc = subprocess.run(command, input=prompt, text=True, capture_output=True,
                                  cwd=ROOT, env=os.environ.copy(), check=False)
            diagnostic = output.with_name(output.stem + f".{target_id}.stderr.log")
            diagnostic.write_text(proc.stderr)
            diagnostic.chmod(0o600)
            try:
                result = json.loads(proc.stdout)
            except ValueError:
                result = {"status": "error", "error": {"code": "invalid_result"}}
            observed = _json_response(result.get("response"))
            consumed = observed == {"marker": marker, "total": sum(numbers)}
            results.append({"target": target.to_dict(), "exit_code": proc.returncode,
                            "result": result, "file_result_consumed": consumed,
                            "expected": {"marker": marker, "total": sum(numbers)}})
    evidence = {"scope": "unified-sub-tasks", "cases": results}
    evidence["result"] = "PASS" if all(_valid_case(row) for row in results) else "FAIL"
    output.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n")
    output.chmod(0o600)
    return evidence


def _valid_case(row: dict) -> bool:
    target, result = row.get("target", {}), row.get("result", {})
    expected = row.get("expected")
    if not isinstance(target, dict) or not isinstance(result, dict):
        return False
    if target.get("agent") == "agy":
        if (not native_task_completed(result) or result.get("seatmux_exit_code") != 0
                or not result.get("selected_account")):
            return False
    elif target.get("agent") == "claude_code":
        if (result.get("native_exit_code") != 0 or result.get("subtype") != "success"
                or result.get("is_error") is not False or result.get("permission_denials")):
            return False
    else:
        return False
    return (row.get("exit_code") == 0 and result.get("status") == "success"
            and row.get("file_result_consumed") is True
            and isinstance(expected, dict) and set(expected) == {"marker", "total"}
            and _json_response(result.get("response")) == expected
            and result.get("target_id") == target.get("id")
            and all(result.get(key) == target.get(key) for key in ("agent", "gateway", "model", "account"))
            and result.get("requested_model") == target.get("model"))


def check(candidate: Path, evidence_path: Path, *, require_pool: bool = False) -> None:
    cfg = GatewayConfig.load(candidate)
    evidence = json.loads(evidence_path.read_text())
    if evidence.get("scope") != "unified-sub-tasks" or evidence.get("result") != "PASS":
        raise ValueError("统一任务证据未通过")
    rows = evidence.get("cases")
    if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
        raise ValueError("统一任务证据缺失")
    ids = [row.get("target", {}).get("id") for row in rows]
    if len(set(ids)) != len(ids):
        raise ValueError("统一任务目标重复")
    pool = cfg.model_pools.get("agentos-subordinate", ())
    agents = set()
    for row in rows:
        target_id = row.get("target", {}).get("id")
        target = cfg.execution_targets.get(target_id)
        if target_id not in pool or target is None or row["target"] != target.to_dict() or not _valid_case(row):
            raise ValueError("统一任务目标或消费结果不匹配当前候选")
        agents.add(target.agent)
    required_agents = {cfg.execution_targets[item].agent for item in pool}
    if agents != required_agents:
        raise ValueError("统一任务证据未覆盖每种执行后端")
    if require_pool:
        first = next((row for row in rows if row["target"]["id"] == pool[0]), {})
        selection = first.get("result", {}).get("selection", {})
        if selection.get("pool") != "agentos-subordinate" or selection.get("order") != list(pool):
            raise ValueError("缺少默认完整池入口消费当前顺序的真实任务证据")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["verify", "check"])
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--gateway-url", default="http://127.0.0.1:8010")
    parser.add_argument("--targets", nargs="+", default=["cpa-luna", "hydrogen4"])
    parser.add_argument("--pool-first", action="store_true", help="首项必须通过默认完整池入口执行")
    args = parser.parse_args()
    try:
        if args.action == "verify":
            result = verify(args.candidate.resolve(), args.gateway_url, args.evidence, args.targets,
                            pool_first=args.pool_first)
            if result["result"] != "PASS":
                print("统一任务验证失败；保留原始结果", file=sys.stderr)
                return 1
        check(args.candidate, args.evidence, require_pool=args.pool_first)
    except (ValueError, OSError) as exc:
        print(f"统一任务门禁失败：{type(exc).__name__}", file=sys.stderr)
        return 1
    print("unified_sub_tasks=PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
