"""Isolated promotion gates: degraded approval preserves failures; missing evidence still rejects."""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import sys
from pathlib import Path
import subprocess

import pytest


def stage_code_sha(script):
    """Execute only the source’s pure fingerprint function; never source the publisher or touch real configuration."""
    text = Path(script).read_text()
    assert text.count("code_sha() {\n") == 1
    body = text.split("code_sha() {\n", 1)[1].split("\n}\n", 1)[0]
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c",
         'REPO=$1\ncode_sha() {\n' + body + '\n}\ncode_sha',
         "fingerprint", str(Path(script).parent.parent)],
        env={"PATH": os.environ["PATH"], "LC_ALL": "C"},
        capture_output=True, text=True, timeout=10, check=True,
    )
    digest = result.stdout.strip()
    assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
    return digest


def refresh_code_receipts(staging):
    # Use the current producer only while constructing fixtures; negative controls must not refresh old evidence afterward.
    script, results, *_ = staging
    digest = stage_code_sha(script)
    for kind in ("accept", "verify"):
        for receipt in results.glob(f"{kind}-*.txt"):
            receipt.write_text("\n".join(
                f"code_sha256={digest}" if line.startswith("code_sha256=") else line
                for line in receipt.read_text().splitlines()
            ) + "\n")
    return digest


@pytest.fixture
def staging(tmp_path):
    # Offline failure regression for the historical release protocol, not Orchestra’s current release gate.
    source = Path(__file__).resolve().parents[1] / "docs/archive/legacy-stage.sh.txt"
    stage_dir = tmp_path / "staging"
    results = stage_dir / "results"
    results.mkdir(parents=True)
    script = stage_dir / "stage.sh"
    script.write_bytes(source.read_bytes())
    candidate = stage_dir / "providers.candidate.yaml"
    candidate.write_text("candidate\n", encoding="utf-8")
    live = tmp_path / "config" / "providers.live.yaml"
    live.parent.mkdir()
    live.write_text("original\n", encoding="utf-8")
    code = tmp_path / "orchestra" / "stub.py"
    code.parent.mkdir()
    code.write_text("# stub\n", encoding="utf-8")
    gw = tmp_path / "gw.sh"
    gw.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    gw.chmod(0o700)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    curl.chmod(0o700)
    code_sha = stage_code_sha(script)
    candidate_sha = hashlib.sha256(candidate.read_bytes()).hexdigest()
    for kind, result in (("accept", "PASS"), ("verify", "FAIL")):
        (results / f"{kind}-20261031-000000.txt").write_text(
            f"candidate_sha256={candidate_sha}\ncode_sha256={code_sha}\nRESULT={result}\n",
            encoding="utf-8",
        )
    return script, results, live, gw, {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}


def promote(staging, *args):
    script, _, _, _, env = staging
    return subprocess.run(
        ["bash", str(script), "promote", *args],
        env=env, capture_output=True, text=True, timeout=15,
    )


def test_failed_verify_requires_explicit_approved_degraded(staging):
    result = promote(staging)
    assert result.returncode == 3
    assert staging[2].read_text() == "original\n"
    assert not list(staging[1].glob("promotion-*.txt"))


def test_canonical_pool_cannot_promote_without_full_task_evidence(staging):
    script, results, live, _, _ = staging
    candidate = script.parent / "providers.candidate.yaml"
    candidate.write_text("execution_targets: {}\nproviders: {}\n")
    current = hashlib.sha256(candidate.read_bytes()).hexdigest()
    for kind in ("accept", "verify"):
        path = results / f"{kind}-20261031-000000.txt"
        lines = path.read_text().splitlines()
        path.write_text("\n".join(
            f"candidate_sha256={current}" if line.startswith("candidate_sha256=")
            else "RESULT=PASS" if line.startswith("RESULT=") else line for line in lines
        ) + "\n")
    result = promote(staging)
    assert result.returncode == 3
    assert "Unified pool full-task evidence missing" in result.stderr
    assert live.read_text() == "original\n"


def test_approved_degraded_preserves_failed_verify(staging):
    verify = staging[1] / "verify-20261031-000000.txt"
    original = verify.read_text()
    result = promote(staging, "--approved-degraded")
    assert result.returncode == 0, result.stdout + result.stderr
    assert staging[2].read_text() == "candidate\n"
    assert verify.read_text() == original
    receipt, = staging[1].glob("promotion-*.txt")
    text = receipt.read_text()
    assert "verify_result=RESULT=FAIL" in text
    assert text.endswith("RESULT=DEPLOYED_APPROVED_DEGRADED\n")
    assert sum(line.startswith("RESULT=") for line in text.splitlines()) == 1


@pytest.mark.parametrize("defect", ["missing_verify", "stale_verify", "failed_accept"])
def test_approval_cannot_override_missing_stale_or_failed_accept(staging, defect):
    results = staging[1]
    if defect == "missing_verify":
        (results / "verify-20261031-000000.txt").unlink()
    else:
        path = results / ("verify-20261031-000000.txt" if defect == "stale_verify" else "accept-20261031-000000.txt")
        text = path.read_text()
        if defect == "stale_verify":
            text = text.replace("candidate_sha256=", "candidate_sha256=stale-")
        else:
            text = text.replace("RESULT=PASS", "RESULT=FAIL")
        path.write_text(text, encoding="utf-8")
    assert promote(staging, "--approved-degraded").returncode == 3
    assert staging[2].read_text() == "original\n"


def test_approved_degraded_rolls_back_when_restart_fails(staging):
    # First restart fails; only a successful second restart after restoring old configuration completes rollback.
    counter = staging[3].with_name("restart-count")
    staging[3].write_text(
        f'#!/bin/sh\nif [ ! -f {shlex.quote(str(counter))} ]; then\n'
        f'  touch {shlex.quote(str(counter))}; exit 1\nfi\nexit 0\n',
        encoding="utf-8",
    )
    refresh_code_receipts(staging)
    assert promote(staging, "--approved-degraded").returncode == 4
    assert staging[2].read_text() == "original\n"
    receipt, = staging[1].glob("promotion-*.txt")
    assert receipt.read_text().endswith("RESULT=ROLLED_BACK\n")


def external_staging(staging):
    """Synthetic only: inspect existing promote writes/rollback inside tmp directories."""
    import yaml

    script, results, live, _, _ = staging
    root = script.parent.parent
    source = Path(__file__).resolve().parents[1] / "staging" / "external_sub_release.py"
    (script.parent / source.name).write_bytes(source.read_bytes())
    python = root / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o700)
    # Include cliproxy to prove external scope never calls an unavailable CPA helper.
    raw = {"settings": {"synthetic": True}, "providers": {"cpa": {"cliproxy": {"group": "synthetic"}}}}
    live.write_text(yaml.safe_dump(raw))
    raw["external_sub"] = {
        "executable": str(root / "synthetic-seatmux"), "home": str(root / "synthetic-state"),
        "model": "gemini-4-hydrogen-medium", "timeout": 300,
    }
    candidate = script.parent / "providers.candidate.yaml"
    candidate.write_text(yaml.safe_dump(raw))
    refresh_code_receipts(staging)
    cand_sha = hashlib.sha256(candidate.read_bytes()).hexdigest()
    code_sha = (results / "accept-20261031-000000.txt").read_text().split("code_sha256=", 1)[1].splitlines()[0]
    (results / "accept-20261031-000000.txt").write_text(
        f"candidate_sha256={cand_sha}\ncode_sha256={code_sha}\nRESULT=PASS\n"
    )
    evidence = results / "synthetic-external.json"
    evidence.write_text(json.dumps({
        "scope": "external-sub", "candidate_sha256": cand_sha, "code_sha256": code_sha,
        "result": {"status": "success", "agent": "antigravity", "model": "gemini-4-hydrogen-medium",
                   "requested_model": "gemini-4-hydrogen-medium", "channel": "seatmux", "native_cli": "agy",
                   "native_exit_code": 0, "seatmux_exit_code": 0, "response": "SEATMUX_EXTERNAL_SUB_OK",
                   "served_model": None},
    }))
    verify = results / "verify-20261031-000001.txt"
    verify.write_text(
        f"candidate_sha256={cand_sha}\ncode_sha256={code_sha}\nscope=external-sub\n"
        f"external_sub_contract=PASS\nexternal_sub_verify=PASS\nexternal_sub_evidence={evidence}\n"
        f"external_sub_evidence_sha256={hashlib.sha256(evidence.read_bytes()).hexdigest()}\nRESULT=PASS\n"
    )
    return candidate, evidence, verify


def test_external_sub_promotes_without_cpa_and_keeps_old_failure(staging):
    candidate, _, _ = external_staging(staging)
    old_failure = (staging[1] / "verify-20261031-000000.txt").read_bytes()
    result = promote(staging, "--external-sub")
    assert result.returncode == 0, result.stdout + result.stderr
    assert staging[2].read_bytes() == candidate.read_bytes()
    assert (staging[1] / "verify-20261031-000000.txt").read_bytes() == old_failure
    assert "Per-leg CPA" not in result.stdout


def test_default_promote_rejects_external_scope(staging):
    external_staging(staging)
    assert promote(staging).returncode == 3


@pytest.mark.parametrize("defect", ["missing_evidence", "changed_evidence", "failed_result", "stale_evidence", "http_change", "missing_scope", "failed_contract", "mixed_mode"])
def test_external_sub_scope_cannot_bypass_checks(staging, defect):
    import yaml

    candidate, evidence, verify = external_staging(staging)
    before = staging[2].read_bytes()
    if defect == "missing_evidence":
        evidence.unlink()
    elif defect == "changed_evidence":
        evidence.write_text("{}")
    elif defect in ("failed_result", "stale_evidence"):
        data = json.loads(evidence.read_text())
        if defect == "failed_result":
            data["result"]["status"] = "error"
        else:
            data["code_sha256"] = "stale"
        evidence.write_text(json.dumps(data))
        lines = verify.read_text().splitlines()
        verify.write_text("\n".join(
            "external_sub_evidence_sha256=" + hashlib.sha256(evidence.read_bytes()).hexdigest()
            if x.startswith("external_sub_evidence_sha256=") else x for x in lines
        ) + "\n")
    elif defect == "http_change":
        data = yaml.safe_load(staging[2].read_text())
        data["settings"]["synthetic"] = False
        staging[2].write_text(yaml.safe_dump(data))
        before = staging[2].read_bytes()
    elif defect == "missing_scope":
        verify.write_text(verify.read_text().replace("scope=external-sub\n", ""))
    elif defect == "failed_contract":
        verify.write_text(verify.read_text().replace("external_sub_contract=PASS", "external_sub_contract=FAIL"))
    args = ("--external-sub", "--approved-degraded") if defect == "mixed_mode" else ("--external-sub",)
    result = promote(staging, *args)
    assert result.returncode == (2 if defect == "mixed_mode" else 3), result.stdout + result.stderr
    assert staging[2].read_bytes() == before


def test_external_sub_rolls_back_when_restart_fails(staging):
    staging[3].write_text("#!/bin/sh\nexit 1\n")
    external_staging(staging)
    before = staging[2].read_bytes()
    result = promote(staging, "--external-sub")
    assert result.returncode == 4, result.stdout + result.stderr
    assert staging[2].read_bytes() == before


def copy_faults(staging, fault="none", *, restart_fails=False):
    """Inject copy failure only into owned temporary copies; service/health commands remain local fakes."""
    script, _, _, gw, env = staging
    root = script.parent.parent
    events = root / "operation-events"
    env.update(COPY_FAULT=fault, OP_EVENTS=str(events),
               RESTART_FAIL="1" if restart_fails else "0")
    cp = root / "bin" / "cp"
    cp.write_text('''#!/bin/sh
src= dest=
for arg in "$@"; do src=$dest; dest=$arg; done
case "$dest" in
  *.bak-*) phase=backup ;;
  *) case "$src" in *.bak-*) phase=restore ;; *) phase=write ;; esac ;;
esac
printf 'copy:%s\\n' "$phase" >> "$OP_EVENTS"
if [ "$COPY_FAULT" = "$phase" ] ||
   { [ "$COPY_FAULT" = write_restore ] && [ "$phase" != backup ]; }; then
  if [ "$phase" = write ]; then printf 'partial write\\n' > "$dest"; fi
  exit 9
fi
exec /bin/cp "$@"
''')
    cp.chmod(0o700)
    gw.write_text('''#!/bin/sh
printf 'restart\\n' >> "$OP_EVENTS"
exit "$RESTART_FAIL"
''')
    curl = root / "bin" / "curl"
    curl.write_text('''#!/bin/sh
printf 'health\\n' >> "$OP_EVENTS"
exit 0
''')
    refresh_code_receipts(staging)
    return events


def invoke_stage(staging, command):
    args = ["bash", str(staging[0]), command]
    if command == "promote":
        args.append("--approved-degraded")
    return subprocess.run(args, env=staging[4], capture_output=True, text=True, timeout=15)


@pytest.mark.parametrize("command", ["reset", "promote"])
def test_copy_backup_failure_stops_before_overwrite_or_restart(staging, command):
    events = copy_faults(staging, "backup")
    candidate = staging[0].parent / "providers.candidate.yaml"
    old = candidate.read_bytes(), staging[2].read_bytes()
    result = invoke_stage(staging, command)
    assert result.returncode != 0
    assert (candidate.read_bytes(), staging[2].read_bytes()) == old
    assert events.read_text().splitlines() == ["copy:backup"]
    assert "backup failed" in result.stderr


@pytest.mark.parametrize("command", ["reset", "promote"])
def test_partial_copy_is_restored_without_restart(staging, command):
    events = copy_faults(staging, "write")
    candidate = staging[0].parent / "providers.candidate.yaml"
    old = candidate.read_bytes(), staging[2].read_bytes()
    result = invoke_stage(staging, command)
    assert result.returncode != 0
    assert (candidate.read_bytes(), staging[2].read_bytes()) == old
    assert events.read_text().splitlines() == ["copy:backup", "copy:write", "copy:restore"]
    assert "write failed" in result.stderr
    if command == "promote":
        receipt, = staging[1].glob("promotion-*.txt")
        assert receipt.read_text().endswith("RESULT=CONFIG_RESTORED_NO_RESTART\n")


@pytest.mark.parametrize("command", ["reset", "promote"])
def test_partial_copy_restore_failure_is_explicit_and_never_restarts(staging, command):
    events = copy_faults(staging, "write_restore")
    result = invoke_stage(staging, command)
    assert result.returncode != 0
    target = staging[2] if command == "promote" else staging[0].parent / "providers.candidate.yaml"
    assert target.read_text() == "partial write\n"
    assert events.read_text().splitlines() == ["copy:backup", "copy:write", "copy:restore"]
    assert "restore failed" in result.stderr
    assert "state unknown" in result.stderr
    if command == "promote":
        receipt, = staging[1].glob("promotion-*.txt")
        assert receipt.read_text().endswith("RESULT=ROLLBACK_FAILED\n")


def test_automatic_restore_copy_failure_never_restarts_unknown_config(staging):
    events = copy_faults(staging, "restore", restart_fails=True)
    result = invoke_stage(staging, "promote")
    assert result.returncode != 0
    assert staging[2].read_text() == "candidate\n"
    assert events.read_text().splitlines() == [
        "copy:backup", "copy:write", "restart", "copy:restore",
    ]
    assert "restore failed" in result.stderr
    receipt, = staging[1].glob("promotion-*.txt")
    assert receipt.read_text().endswith("RESULT=ROLLBACK_FAILED\n")


def test_automatic_restart_failure_is_not_a_completed_rollback(staging):
    events = copy_faults(staging, restart_fails=True)
    result = invoke_stage(staging, "promote")
    assert result.returncode != 0
    assert staging[2].read_text() == "original\n"
    receipt, = staging[1].glob("promotion-*.txt")
    assert receipt.read_text().endswith("RESULT=ROLLBACK_FAILED\n")
    assert events.read_text().splitlines().count("restart") == 2
    assert "health" not in events.read_text().splitlines()


@pytest.mark.parametrize("failure", ["copy", "restart", None])
def test_manual_rollback_requires_copy_and_restart_success(staging, failure):
    events = copy_faults(staging, "restore" if failure == "copy" else "none",
                         restart_fails=failure == "restart")
    staging[2].with_name(staging[2].name + ".bak-20000101-000000").write_text("older\n")
    result = invoke_stage(staging, "rollback")
    calls = events.read_text().splitlines()
    if failure == "copy":
        assert result.returncode != 0
        assert staging[2].read_text() == "original\n"
        assert calls == ["copy:restore"]
        assert "restore failed" in result.stderr
    elif failure == "restart":
        assert result.returncode != 0
        assert staging[2].read_text() == "older\n"
        assert calls == ["copy:restore", "restart"]
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert staging[2].read_text() == "older\n"
        assert calls == ["copy:restore", "restart", "health"]
