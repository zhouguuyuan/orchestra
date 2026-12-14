"""Release scope check for the SeatMux external Sub; does not touch CPA and does not write production or restart."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

from orchestra.external_sub import MODEL, native_task_completed, parse_external_sub, run_external_sub

PROMPT = "This is the native headless Sub connectivity acceptance. Do not use tools and do not read or modify files. Reply only with SEATMUX_EXTERNAL_SUB_OK and add nothing else."
MARKER = "SEATMUX_EXTERNAL_SUB_OK"


def check_scope(candidate: Path, live: Path):
    candidate_data = yaml.safe_load(Path(candidate).read_text())
    live_data = yaml.safe_load(Path(live).read_text())
    if not isinstance(candidate_data, dict) or not isinstance(live_data, dict):
        raise ValueError("candidate and production must be YAML objects")
    if {k: v for k, v in candidate_data.items() if k != "external_sub"} != {
        k: v for k, v in live_data.items() if k != "external_sub"
    }:
        raise ValueError("the external-sub scope must not change the HTTP provider, aliases, settings or any other configuration")
    spec = parse_external_sub(candidate_data.get("external_sub"))
    if spec is None:
        raise ValueError("the candidate must configure external_sub")
    return spec


def _check_result(result):
    if not isinstance(result, dict):
        raise ValueError("external Sub evidence lacks a task result")
    expected = {
        "status": "success", "agent": "antigravity", "model": MODEL,
        "requested_model": MODEL, "channel": "seatmux", "native_cli": "agy",
    }
    if any(result.get(k) != v for k, v in expected.items()):
        raise ValueError("external Sub result failed or the model/execution channel does not match")
    if (not native_task_completed(result)
            or type(result.get("seatmux_exit_code")) is not int or result["seatmux_exit_code"] != 0):
        raise ValueError("external Sub protocol/process did not complete successfully or controlled reclamation is not confirmed")
    if not isinstance(result.get("response"), str) or result["response"].strip() != MARKER:
        raise ValueError("external Sub response does not meet this connectivity acceptance requirement")


def verify(candidate, live, evidence, candidate_sha, code_sha):
    spec = check_scope(candidate, live)
    result, code, diagnostic = run_external_sub(
        spec, PROMPT, str(Path(__file__).resolve().parents[1])
    )
    if diagnostic:
        print(diagnostic, file=sys.stderr, end="" if diagnostic.endswith("\n") else "\n")
    Path(evidence).write_text(json.dumps({
        "scope": "external-sub", "candidate_sha256": candidate_sha,
        "code_sha256": code_sha, "result": result,
    }, ensure_ascii=False, indent=2) + "\n")
    if code != 0:
        raise ValueError("the actual SeatMux task failed; evidence is preserved and is not replayed automatically")
    _check_result(result)
    return result


def check_evidence(candidate, live, evidence, candidate_sha, code_sha):
    check_scope(candidate, live)
    data = json.loads(Path(evidence).read_text())
    if not isinstance(data, dict) or data.get("scope") != "external-sub":
        raise ValueError("external Sub evidence scope does not match")
    if data.get("candidate_sha256") != candidate_sha or data.get("code_sha256") != code_sha:
        raise ValueError("external Sub evidence does not belong to the current candidate/code")
    _check_result(data.get("result"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("verify", "check"))
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--live", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--candidate-sha", required=True)
    parser.add_argument("--code-sha", required=True)
    args = parser.parse_args(argv)
    try:
        action = verify if args.action == "verify" else check_evidence
        action(args.candidate, args.live, args.evidence, args.candidate_sha, args.code_sha)
    except (ValueError, OSError, yaml.YAMLError) as exc:
        print(f"external Sub release validation failed: {exc}", file=sys.stderr)
        return 1
    print("external-sub=PASS; HTTP/CPA configuration unchanged")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
