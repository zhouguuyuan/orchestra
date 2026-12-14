"""Local external Sub contract: fake SeatMux, no sign-in, networking, or real model quota use."""
import asyncio
import json
import signal
import sqlite3
import subprocess
import sys
from dataclasses import replace

import httpx
import pytest
import yaml
from orchestra.app import create_app
from orchestra.config import ConfigError, GatewayConfig
from orchestra.external_sub import (
    MODEL,
    ExternalSub,
    external_status,
    parse_external_sub,
    run_external_sub,
)


@pytest.fixture
def fake(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    executable = tmp_path / "seatmux"
    result = {
        "agent": "antigravity", "account": "synthetic-account", "model": MODEL,
        "status": "success", "response": "Independent task completed", "native_exit_code": 0,
        "usage": {"input_tokens": 11, "output_tokens": 7}, "error": None,
        "duration_seconds": 0.1,
    }
    executable.write_text(
        f"#!{sys.executable}\nimport json,sys,pathlib\n"
        "p=pathlib.Path.cwd()\n"
        "(p/'argv.json').write_text(json.dumps(sys.argv[1:]))\n"
        "(p/'prompt.txt').write_text(sys.stdin.read())\n"
        "print((p/'result.json').read_text())\n"
        "print('synthetic diagnostic',file=sys.stderr)\n"
        "sys.exit(int((p/'exit.txt').read_text()) if (p/'exit.txt').exists() else 0)\n"
    )
    executable.chmod(0o700)
    (workspace / "result.json").write_text(json.dumps(result))
    spec = ExternalSub(str(executable), str(tmp_path / "state"), 1)
    return spec, workspace, result


def test_fixed_argv_stdin_and_honest_receipt(fake):
    spec, cwd, original = fake
    prompt = "Independent task; never put the body in argv"
    result, code, diagnostic = run_external_sub(spec, prompt, str(cwd))
    assert code == 0 and result["status"] == "success"
    assert result["requested_model"] == MODEL and result["served_model"] is None
    assert result["native_cli"] == "agy" and result["channel"] == "seatmux"
    assert result["usage"] == original["usage"]
    assert result["seatmux_exit_code"] == 0 and result["duration_seconds"] == 0.1
    assert diagnostic == "synthetic diagnostic\n"
    assert (cwd / "prompt.txt").read_text() == prompt
    assert json.loads((cwd / "argv.json").read_text()) == [
        "--home", spec.home, "run", "--agent", "antigravity", "--account", "auto",
        "--model", MODEL, "--cwd", str(cwd), "--timeout", "1", "--json",
    ]


def test_native_reported_served_model_survives_gateway_metadata(fake):
    spec, cwd, original = fake
    native = {**original, "served_model": "reported-native-model"}
    (cwd / "result.json").write_text(json.dumps(native))
    result, code, _ = run_external_sub(spec, "Keep only model evidence explicitly returned by the native client", str(cwd))
    assert code == 0 and result["status"] == "success"
    assert result["requested_model"] == MODEL
    assert result["served_model"] == native["served_model"]
    assert result["usage"] == native["usage"]
    assert result["account"] == native["account"]
    assert result["native_exit_code"] == native["native_exit_code"]


def test_explicit_tool_permissions_reach_seatmux_without_changing_default(fake):
    spec, cwd, _ = fake
    granted = replace(spec, allowed_tools=("run_shell_command", "view_file"))
    result, code, _ = run_external_sub(granted, "Task", str(cwd))
    assert code == 0 and result["status"] == "success"
    argv = json.loads((cwd / "argv.json").read_text())
    assert argv[-4:] == ["--allow-tool", "run_shell_command", "--allow-tool", "view_file"]
    assert spec.allowed_tools == ()
    result, code, _ = run_external_sub(spec, "Task", str(cwd))
    assert code == 0 and "--allow-tool" not in json.loads((cwd / "argv.json").read_text())


@pytest.mark.parametrize("tools", [("",), ("tool[12]",), ("run_*",), ("tool?",), ("--all",),
    ("run_shell_command --all",), (None,), (True,), "run_shell_command"])
def test_invalid_tool_grants_fail_before_spawning(fake, monkeypatch, tools):
    spec, cwd, _ = fake

    def forbidden(*args, **kwargs):
        pytest.fail("Invalid grants must not start a task")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    result, code, _ = run_external_sub(replace(spec, allowed_tools=tools), "Task", str(cwd))
    assert code == 2 and result["error"]["code"] == "invalid_allowed_tools"
    assert result["native_started"] is False


@pytest.mark.parametrize("change", [
    {"status": "error", "error": {"code": "auth_required", "message": "Sign-in required"}},
    {"model": "not-hydrogen"}, {"agent": "wrong"}, {"native_exit_code": 1}, {"native_exit_code": False},
    {"response": " "}, {"account": None},
])
def test_invalid_success_never_passes_or_replays(fake, change):
    spec, cwd, original = fake
    (cwd / "result.json").write_text(json.dumps({**original, **change}))
    result, code, _ = run_external_sub(spec, "Task", str(cwd))
    assert code == 1 and result["status"] == "error"
    assert result["error"]["code"] == change.get("error", {}).get("code", "external_sub_failed")


@pytest.mark.parametrize("body", ["not json", "[]", "null"])
def test_bad_json_is_failure(fake, body):
    spec, cwd, _ = fake
    (cwd / "result.json").write_text(body)
    result, code, _ = run_external_sub(spec, "Task", str(cwd))
    assert code == 1 and result["error"]["code"] == "invalid_result"


def test_nonzero_exit_is_failure_even_if_json_says_success(fake):
    spec, cwd, _ = fake
    (cwd / "exit.txt").write_text("9")
    result, code, _ = run_external_sub(spec, "Task", str(cwd))
    assert code == 1 and result["seatmux_exit_code"] == 9
    assert result["status"] == "error"


def test_missing_executable_config_prompt_and_workspace(fake):
    spec, cwd, _ = fake
    for target in ("/", str(cwd.parent), spec.home):
        result, code, _ = run_external_sub(spec, "Task", target)
        assert code == 2 and result["error"]["code"] == "invalid_cwd"
    missing = run_external_sub(None, "Task", str(cwd))[0]
    assert missing["error"]["code"] == "not_configured" and missing["native_started"] is False
    assert run_external_sub(spec, "", str(cwd))[1] == 2
    unavailable = run_external_sub(replace(spec, executable="/missing/seatmux"), "Task", str(cwd))[0]
    assert unavailable["error"]["code"] == "seatmux_unavailable" and unavailable["native_started"] is False
    assert not (cwd / "argv.json").exists()


def test_spawn_permission_denial_is_not_target_unavailability(fake, monkeypatch):
    spec, cwd, _ = fake

    def denied(*args, **kwargs):
        raise PermissionError("Execution not authorized")

    monkeypatch.setattr(subprocess, "Popen", denied)
    result, code, _ = run_external_sub(spec, "Task", str(cwd))
    assert code == 1 and result["native_started"] is False
    assert result["error"]["code"] == "permission_denied"


def test_timeout_stops_only_owned_process_and_does_not_replay(fake, monkeypatch):
    spec, cwd, _ = fake
    calls, signals = [], []

    class Process:
        pid = 987654
        returncode = None

        def communicate(self, *args, **kwargs):
            calls.append((args, kwargs))
            if len(calls) == 1:
                raise subprocess.TimeoutExpired("synthetic", 1)
            self.returncode = -signal.SIGTERM
            return b"", b""

        def poll(self):
            return None

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: Process())
    monkeypatch.setattr("orchestra.external_sub.os.killpg", lambda pid, sig: signals.append((pid, sig)))
    result, code, _ = run_external_sub(spec, "Task", str(cwd))
    assert code == 124 and result["error"]["code"] == "timeout"
    assert result["seatmux_exit_code"] == -signal.SIGTERM
    assert len(calls) == 2 and signals == [(987654, signal.SIGTERM), (987654, signal.SIGKILL)]


def test_strict_config_and_loader(fake, tmp_path):
    spec, _, _ = fake
    raw = {"executable": spec.executable, "home": spec.home, "model": MODEL, "timeout": 300}
    assert parse_external_sub(raw) == replace(spec, timeout=300)
    assert parse_external_sub(None) is None
    for change in ({"model": "hy4-preview-f"}, {"timeout": True}, {"timeout": float("nan")}, {"timeout": 0}, {"home": "relative"}, {"extra": 1}):
        with pytest.raises(ValueError):
            parse_external_sub({**raw, **change})
    config = tmp_path / "cfg.yaml"
    data = {"external_sub": raw, "providers": {"fake": {
        "adapter": "anthropic", "base_url": "http://127.0.0.1:9", "api_key_env": "SYNTHETIC_KEY",
        "cache_domain": "fake", "models": {"fake": {}},
    }}, "model_aliases": {"smart": ["fake/fake"]}}
    config.write_text(yaml.safe_dump(data))
    assert GatewayConfig.load(config).external_sub == replace(spec, timeout=300)
    data["external_sub"]["model"] = "wrong"
    config.write_text(yaml.safe_dump(data))
    with pytest.raises(ConfigError, match="external_sub.model"):
        GatewayConfig.load(config)


@pytest.mark.parametrize("grant", ["run_command", "*"])
def test_configured_permissions_reach_native_argv_without_cli_grants(fake, grant):
    spec, cwd, _ = fake
    raw = {"executable": spec.executable, "home": spec.home, "model": MODEL,
           "timeout": 1, "allowed_tools": [grant]}
    configured = parse_external_sub(raw)
    assert configured.allowed_tools == (grant,)
    result, code, _ = run_external_sub(configured, "New source-search task", str(cwd))
    assert code == 0 and result["status"] == "success"
    assert json.loads((cwd / "argv.json").read_text())[-2:] == ["--allow-tool", grant]
    assert raw["allowed_tools"] == [grant]


@pytest.mark.parametrize("names", [None, "run_command", ["run_*"], [""],
    ["--all"], ["run_command --all"], [True]])
def test_invalid_persistent_permissions_fail_config_load(fake, tmp_path, names):
    spec, _, _ = fake
    data = {"external_sub": {"executable": spec.executable, "home": spec.home,
            "model": MODEL, "timeout": 30, "allowed_tools": names}}
    path = tmp_path / "invalid-grants.yaml"
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ConfigError, match="external_sub.allowed_tools"):
        GatewayConfig.load(path)


@pytest.mark.parametrize("names", [[], ["run_command"], ["*"]])
def test_persistent_permissions_roundtrip_loader(fake, tmp_path, names):
    spec, _, _ = fake
    data = {"external_sub": {"executable": spec.executable, "home": spec.home,
            "model": MODEL, "timeout": 30, "allowed_tools": names},
            "providers": {"fake": {"adapter": "anthropic", "base_url": "http://127.0.0.1:9",
                "api_key_env": "SYNTHETIC_KEY", "cache_domain": "fake", "models": {"fake": {}}}},
            "model_aliases": {"smart": ["fake/fake"]}}
    path = tmp_path / "persistent-grants.yaml"
    path.write_text(yaml.safe_dump(data))
    assert GatewayConfig.load(path).external_sub.allowed_tools == tuple(names)


def test_readonly_status_uses_seatmux_history_and_never_creates_state(fake):
    spec, _, _ = fake
    assert external_status(None)["error"] == "not_configured"
    assert external_status(spec)["error"] == "seatmux_state_unavailable"
    from pathlib import Path

    home = Path(spec.home)
    assert not home.exists()
    home.mkdir()
    db = sqlite3.connect(home / "state.sqlite3")
    db.executescript("CREATE TABLE accounts(name TEXT,agent TEXT, enabled INTEGER,max_parallel INTEGER);"
                      "CREATE TABLE runs(account TEXT,agent TEXT,model TEXT,status TEXT,native_exit_code INTEGER,duration REAL,finished REAL);")
    db.execute("INSERT INTO accounts VALUES(?,?,1,1)", ("fake", "antigravity"))
    db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?)", ("fake", "antigravity", MODEL, "success", 0, 0.2, 100))
    db.commit()
    db.close()
    status = external_status(spec)
    assert status["ready"] and status["served_model"] is None
    assert status["generation_verified"] is False
    assert status["recent_runs"][0]["status"] == "success"
    assert "all entry points" in status["history_source"]
    assert "executable" not in status and "home" not in status


def test_admin_status_is_readonly_and_dashboard_distinguishes_http(fake, tmp_path):
    from orchestra.dashboard import get_dashboard_html

    async def check():
        spec, _, _ = fake
        app = create_app(GatewayConfig(external_sub=spec), tmp_path / "ledger.db")
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
                response = await client.get("/admin/external-sub")
                assert response.status_code == 200
                assert response.headers["cache-control"] == "no-store"
                for path in ("/dashboard", "/", "/admin/health"):
                    assert (await client.get(path)).headers["cache-control"] == "no-store"
                assert response.json()["requested_model"] == MODEL
                assert response.json()["error"] == "seatmux_state_unavailable"
                assert (await client.post("/admin/external-sub", json={"prompt": "HTTP execution is not allowed"})).status_code == 405
        finally:
            await app.state.gateway.aclose()

    asyncio.run(check())
    html = get_dashboard_html()
    assert "Each target explicitly records agent, gateway, model, and account" in html
    assert "fetch('/admin/external-sub', { cache: 'no-store' })" in html
    assert "box.textContent" in html


@pytest.mark.parametrize("defect,expected", [
    (None, "fresh"), ("expired", "stale"), ("reset", "stale"),
    ("missing", "unknown"), ("broken", "unknown"), ("future", "unknown"),
    ("error", "unknown"), ("boolean", "unknown"), ("source", "unknown"),
    ("empty", "unknown"), ("nan", "unknown"),
])
def test_official_quota_snapshots_are_readonly_and_honest(fake, monkeypatch, defect, expected):
    from pathlib import Path

    spec, _, _ = fake
    home = Path(spec.home)
    home.mkdir()
    db_path = home / "state.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.executescript(
            "CREATE TABLE accounts(name TEXT,agent TEXT,enabled INTEGER,max_parallel INTEGER);"
            "CREATE TABLE quotas(account TEXT,group_name TEXT,data TEXT);"
            "CREATE TABLE runs(account TEXT,agent TEXT,model TEXT,status TEXT,native_exit_code INTEGER,duration REAL,finished REAL);"
            "CREATE TABLE leases(account TEXT);"
        )
        db.executemany("INSERT INTO accounts VALUES(?,?,?,1)", [
            ("a", "antigravity", 1), ("disabled", "antigravity", 0), ("other", "other-agent", 1),
        ])
        db.execute("INSERT INTO leases VALUES('a')")
        snapshot = {"source": "official-cli", "observed_at": 950, "ttl": 120,
                    "windows": [{"name": "week", "remaining": 0.6, "resets_at": 1100}], "error": None}
        if defect == "expired":
            snapshot["observed_at"] = 800
        if defect == "reset":
            snapshot["windows"][0]["resets_at"] = 999
        if defect == "future":
            snapshot["observed_at"] = 1001
        if defect == "error":
            snapshot["error"] = "quota_unavailable"
        if defect == "boolean":
            snapshot["windows"][0]["remaining"] = True
        if defect == "source":
            snapshot["source"] = "local-estimate"
        if defect == "empty":
            snapshot["windows"] = []
        if defect == "nan":
            snapshot["windows"][0]["remaining"] = float("nan")
        if defect != "missing":
            db.execute("INSERT INTO quotas VALUES('a','gemini',?)", ("{broken" if defect == "broken" else json.dumps(snapshot),))
        # A full-quota snapshot from a disabled account must not make the actual account pool appear healthy.
        db.execute("INSERT INTO quotas VALUES('disabled','gemini',?)", (json.dumps(snapshot),))
    before = db_path.read_bytes()
    monkeypatch.setattr("orchestra.external_sub.time.time", lambda: 1000)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("status must never invoke CLI"))
    status = external_status(spec)
    assert status["ready"] and status["enabled_accounts"] == 1
    assert status["accounts"][0]["name"] == "a"
    assert status["accounts"][0]["quota"]["status"] == expected
    assert status["quota"][expected + "_accounts"] == 1
    assert status["quota"]["best_headroom"] == (0.6 if expected == "fresh" else None)
    assert status["recent_runs"] == [] and status["served_model"] is None
    assert "active" not in status  # A lease without a model is not evidence of Hydrogen activity.
    assert db_path.read_bytes() == before
