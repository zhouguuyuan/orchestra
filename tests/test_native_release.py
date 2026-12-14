"""Same-configuration native bridge release: scope/tool receipts isolated from default gates."""
import hashlib
import json
import shlex
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "staging"))
import cpa_release as cr
import unified_sub_release as release
import verify_native_messages as native
from test_cpa_release import make_evidence, make_receipt, write_world
from test_staging_promote import promote, stage_code_sha
from test_staging_promote import staging as staging  # noqa: PLC0414 - Explicit pytest fixture reexport.
from test_workbuddy_removal import world as world  # noqa: PLC0414 - Explicit pytest fixture reexport.


def receipt():
    return {"scope": "native-client-seatmux", "status": "success", "exit_code": 0,
            "descendants_at_exit": False,
            "subtype": "success", "is_error": False, "permission_denials": [],
            "file_exact_match": True, "candidate_sha256": "candidate", "code_sha256": "code",
            "requests": [{"model": "agentos-subordinate", "status": 200, "provider": "seatmux",
                          "account": "synthetic-account", "target": "canonical-native:hydrogen4"}
                         for _ in range(3)]}


def test_native_scope_requires_exact_live_config(world):
    _, candidate, live = world
    live.write_bytes(candidate.read_bytes())
    release.assert_native_messages(candidate, live)
    candidate.write_text(candidate.read_text() + "\n")
    with pytest.raises(ValueError, match="byte-identical"):
        release.assert_native_messages(candidate, live)


@pytest.mark.parametrize("defect", ["status", "binding", "permission", "file", "failed_child", "stream_error", "cleanup_error", "cleanup_unknown", "descendant", "target", "short"])
def test_native_receipt_rejects_bad_or_incomplete_results(tmp_path, defect):
    data = receipt()
    if defect == "status": data["status"] = "error"
    elif defect == "binding": data["code_sha256"] = "old"
    elif defect == "permission": data["permission_denials"] = [{"tool": "Read"}]
    elif defect == "file": data["file_exact_match"] = False
    elif defect == "failed_child": data["requests"].append({"model": "agentos-subordinate", "status": 503})
    elif defect == "stream_error": data["requests"][0]["stream_errors"] = ["upstream_sse_error"]
    elif defect == "cleanup_error": data["cleanup_error"] = "synthetic incomplete cleanup"
    elif defect == "cleanup_unknown": data.pop("descendants_at_exit")
    elif defect == "descendant": data["descendants_at_exit"] = True
    elif defect == "target": data["requests"][0]["target"] = "canonical-native:cpa-luna"
    elif defect == "short": data["requests"].pop()
    path = tmp_path / "native.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        native.check(path, candidate_sha="candidate", code_sha="code")


def test_native_receipt_success_and_remote_url_rejected(tmp_path):
    path = tmp_path / "native.json"
    path.write_text(json.dumps(receipt()))
    native.check(path, candidate_sha="candidate", code_sha="code")
    with pytest.raises(ValueError, match="loopback"):
        native.run(tmp_path / "unused.yaml", path, "https://example.com")


def test_existing_gateway_is_not_started_or_terminated_on_failure(tmp_path, monkeypatch):
    from types import SimpleNamespace

    def no_spawn(*args, **kwargs):
        pytest.fail("Existing-gateway mode must not start or take over services")

    def client(*args, **kwargs):
        kwargs["receipt"]["descendants_at_exit"] = False
        workspace = kwargs["cwd"]
        (workspace / "output.txt").write_bytes((workspace / "input.txt").read_bytes())
        result = {"subtype": "success", "is_error": False, "permission_denials": []}
        return SimpleNamespace(returncode=0, stdout=json.dumps(result), stderr="")

    monkeypatch.setattr(native.shutil, "which", lambda _: "/synthetic/claude")
    monkeypatch.setattr(native.subprocess, "Popen", no_spawn)
    monkeypatch.setattr(native, "_run_client", client)
    monkeypatch.setattr(native.httpx, "get", lambda *a, **k: SimpleNamespace(status_code=200))
    output = tmp_path / "failed.json"
    with pytest.raises(ValueError, match="acceptance did not pass"):
        native.run(tmp_path / "unused", output, "http://127.0.0.1:8999")
    data = json.loads(output.read_text())
    assert data["status"] == "error" and data["file_exact_match"] is True
    assert "gateway_exit_code" not in data


def test_native_codex_binding_does_not_weaken_default(tmp_path):
    w = write_world(tmp_path, manifest_google={})
    manifest = json.loads(w["manifest"].read_text())
    manifest["codex"]["accounts"]["unused"] = "unused-codex.json"
    w["manifest"].write_text(json.dumps(manifest))
    evidence = make_evidence(w)
    r = make_receipt(w, evidence)
    r.write_text(r.read_text().replace("RESULT=PASS", "scope=native-messages\nbinding_scope=codex\nRESULT=PASS"))
    cr.check_receipt(w["candidate"], r, binding_scope="codex")
    with pytest.raises(cr.BindingError):
        cr.check_receipt(w["candidate"], r)


def prepare_stage(staging, world):
    script, results, live, _, _ = staging
    candidate = script.parent / "providers.candidate.yaml"
    candidate.write_bytes(world[1].read_bytes())
    live.write_bytes(candidate.read_bytes())
    root = script.parent.parent
    python = root / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o700)
    source = Path(__file__).parents[1] / "staging"
    for name in ("unified_sub_release.py", "unified_sub_verify.py", "verify_native_messages.py"):
        (script.parent / name).symlink_to(source / name)
    # Real helper tests above cover CPA bindings; shell integration uses an explicit synthetic stub.
    (script.parent / "cpa_release.py").write_text('import sys\nassert "codex" in sys.argv\n')
    cfg = release.GatewayConfig.load(candidate)
    rows = []
    for target in cfg.execution_targets.values():
        if target.id not in cfg.model_pools[release.POOL]: continue
        t = target.to_dict()
        expected = {"marker": "synthetic-only", "total": 113}
        result = {k: t[k] for k in ("agent", "gateway", "model", "account")}
        result.update(target_id=target.id, requested_model=target.model, status="success", native_exit_code=0,
                      seatmux_exit_code=0, selected_account="synthetic-account", subtype="success", is_error=False,
                      permission_denials=[], response=json.dumps(expected), selection={"pool": release.POOL,
                      "order": list(cfg.model_pools[release.POOL])})
        rows.append({"target": t, "result": result, "expected": expected, "exit_code": 0, "file_result_consumed": True})
    tasks = results / "tasks.json"
    tasks.write_text(json.dumps({"scope": "unified-sub-tasks", "result": "PASS", "cases": rows}))
    cand_sha = hashlib.sha256(candidate.read_bytes()).hexdigest()
    accept = results / "accept-20261031-000000.txt"
    code_sha = stage_code_sha(script)
    accept.write_text(f"candidate_sha256={cand_sha}\ncode_sha256={code_sha}\nRESULT=PASS\n")
    data = receipt()
    data.update(candidate_sha256=cand_sha, code_sha256=code_sha)
    evidence = results / "native.json"
    evidence.write_text(json.dumps(data))
    search_data = receipt()
    search_data.update(scope="native-client-search", candidate_sha256=cand_sha, code_sha256=code_sha,
        client_received_sources=True)
    search_data["requests"] = [{**search_data["requests"][0], "tool_types": ["web_search_20250305"],
        "search_urls": ["https://example.com/docs"], "server_search_pair": True}]
    search_evidence = results / "search.json"
    search_evidence.write_text(json.dumps(search_data))
    verify = results / "verify-20261031-000001.txt"
    verify.write_text(f"candidate_sha256={cand_sha}\ncode_sha256={code_sha}\nscope=native-messages\n"
                     f"binding_scope=codex\nnative_messages=PASS\nnative_messages_evidence={evidence}\n"
                     f"native_messages_evidence_sha256={hashlib.sha256(evidence.read_bytes()).hexdigest()}\n"
                     f"native_search=PASS\nnative_search_evidence={search_evidence}\n"
                     f"native_search_evidence_sha256={hashlib.sha256(search_evidence.read_bytes()).hexdigest()}\n"
                     f"unified_sub_tasks=PASS\nunified_sub_evidence={tasks}\n"
                     f"unified_sub_evidence_sha256={hashlib.sha256(tasks.read_bytes()).hexdigest()}\n"
                     "cpa_evidence=synthetic-stub\nRESULT=PASS\n")
    return candidate, evidence, verify


def test_native_promote_consumes_all_scoped_evidence(staging, world):
    prepare_stage(staging, world)
    result = promote(staging, "--native-messages")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "retain configuration" in result.stdout


@pytest.mark.parametrize("defect", ["default", "mixed", "live_change", "missing", "tampered", "failed", "stale", "tasks"])
def test_native_promote_cannot_bypass_checks(staging, world, defect):
    _, evidence, verify = prepare_stage(staging, world)
    args = ["--native-messages"]
    if defect == "default": args = []
    elif defect == "mixed": args.append("--approved-degraded")
    elif defect == "live_change": staging[2].write_text(staging[2].read_text() + "\n")
    elif defect == "missing": evidence.unlink()
    elif defect == "tampered": evidence.write_text("{}")
    elif defect in {"failed", "stale"}:
        data = json.loads(evidence.read_text())
        data["status" if defect == "failed" else "code_sha256"] = "invalid"
        old = hashlib.sha256(evidence.read_bytes()).hexdigest()
        evidence.write_text(json.dumps(data))
        verify.write_text(verify.read_text().replace(old, hashlib.sha256(evidence.read_bytes()).hexdigest()))
    elif defect == "tasks": verify.write_text(verify.read_text().replace("unified_sub_tasks=PASS", "unified_sub_tasks=FAIL"))
    before = staging[2].read_bytes()
    result = promote(staging, *args)
    assert result.returncode == (2 if defect == "mixed" else 3), result.stdout + result.stderr
    assert staging[2].read_bytes() == before


@pytest.mark.parametrize("defect", ["missing", "failed", "no_sources", "stream_error", "cleanup_error", "cleanup_unknown", "descendant", "stale"])
def test_native_search_evidence_is_required(staging, world, defect):
    _, _, verify = prepare_stage(staging, world)
    path = verify.parent / "search.json"
    if defect == "missing":
        path.unlink()
    else:
        data = json.loads(path.read_text())
        old = hashlib.sha256(path.read_bytes()).hexdigest()
        if defect == "failed": data["status"] = "error"
        elif defect == "no_sources": data["client_received_sources"] = False
        elif defect == "stream_error": data["requests"][0]["stream_errors"] = [{"type": "native_failed"}]
        elif defect == "cleanup_error": data["cleanup_error"] = "synthetic incomplete cleanup"
        elif defect == "cleanup_unknown": data.pop("descendants_at_exit")
        elif defect == "descendant": data["descendants_at_exit"] = True
        elif defect == "stale": data["code_sha256"] = "old"
        path.write_text(json.dumps(data))
        verify.write_text(verify.read_text().replace(old, hashlib.sha256(path.read_bytes()).hexdigest()))
    before = staging[2].read_bytes()
    result = promote(staging, "--native-messages")
    assert result.returncode == 3, result.stdout + result.stderr
    assert staging[2].read_bytes() == before
