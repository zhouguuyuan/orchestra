"""Unified task verification for the existing staging gate: the real entry reads a private temporary file and consumes the result."""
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
    # The agent may add explanation before or after the JSON; accept only a JSON object that contains the real file readings.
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
        raise ValueError("distinct targets from the unified Sub pool must be selected")
    scratch = ROOT / "tmp"
    scratch.mkdir(mode=0o700, exist_ok=True)
    results = []
    for target_id in ids:
        target = cfg.execution_targets[target_id]
        # The temporary workspace holds only verification inputs; it does not copy credentials or other session content.
        with tempfile.TemporaryDirectory(prefix="unified-task-", dir=scratch) as folder:
            workspace = Path(folder)
            marker = secrets.token_hex(12)
            numbers = [13, 29, 71]
            fixture = workspace / "input.json"
            fixture.write_text(json.dumps({"marker": marker, "numbers": numbers}))
            fixture.chmod(0o600)
            prompt = (f"Use the file-read tool to read {fixture}. Return only a JSON object with exactly two fields: "
                      "marker is the marker value in the file, and total is the sum of the numbers in the numbers array. Do not modify files or run a shell.")
            command = [sys.executable, "-m", "orchestra.cli", "sub", "--config", str(candidate),
                       "--cwd", str(workspace), "--timeout", "240", "--gateway-url", gateway_url]
            if not (pool_first and target_id == pool[0]):
                command.extend(["--model", target_id])
            # The CLI dispatcher owns the timeout and process-group cleanup; host safety flags are not cleaned up.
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
        raise ValueError("unified task evidence did not pass")
    rows = evidence.get("cases")
    if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
        raise ValueError("unified task evidence is missing")
    ids = [row.get("target", {}).get("id") for row in rows]
    if len(set(ids)) != len(ids):
        raise ValueError("unified task targets are duplicated")
    pool = cfg.model_pools.get("agentos-subordinate", ())
    agents = set()
    for row in rows:
        target_id = row.get("target", {}).get("id")
        target = cfg.execution_targets.get(target_id)
        if target_id not in pool or target is None or row["target"] != target.to_dict() or not _valid_case(row):
            raise ValueError("unified task target or consumed result does not match the current candidate")
        agents.add(target.agent)
    required_agents = {cfg.execution_targets[item].agent for item in pool}
    if agents != required_agents:
        raise ValueError("unified task evidence does not cover every execution backend")
    if require_pool:
        first = next((row for row in rows if row["target"]["id"] == pool[0]), {})
        selection = first.get("result", {}).get("selection", {})
        if selection.get("pool") != "agentos-subordinate" or selection.get("order") != list(pool):
            raise ValueError("missing real-task evidence that the default full-pool entry consumed the current order")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["verify", "check"])
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--gateway-url", default="http://127.0.0.1:8010")
    parser.add_argument("--targets", nargs="+", default=["cpa-luna", "hydrogen4"])
    parser.add_argument("--pool-first", action="store_true", help="the first item must run through the default full-pool entry")
    args = parser.parse_args()
    try:
        if args.action == "verify":
            result = verify(args.candidate.resolve(), args.gateway_url, args.evidence, args.targets,
                            pool_first=args.pool_first)
            if result["result"] != "PASS":
                print("unified task verification failed; raw result preserved", file=sys.stderr)
                return 1
        check(args.candidate, args.evidence, require_pool=args.pool_first)
    except (ValueError, OSError) as exc:
        print(f"unified task gate failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print("unified_sub_tasks=PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
