"""cpa_ops 的假值测试：候选 CAS/锁复用/身份不变，以及 serve 的清理语义。

⛔ 不调真实服务/LLM/密钥；所有 manifest、binary、env 均为临时目录里的假值。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest

GATEWAY_ROOT = Path(__file__).resolve().parents[1]
if str(GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(GATEWAY_ROOT))

_spec = importlib.util.spec_from_file_location(
    "cpa_ops_under_test", GATEWAY_ROOT / "staging" / "cpa_ops.py"
)
assert _spec is not None and _spec.loader is not None
cpa_ops = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = cpa_ops
_spec.loader.exec_module(cpa_ops)


CONFIG_TEMPLATE = """settings:
  env_files:
    - __ENV_FILE__
control:
  drain_headroom: 0.0
  recover_headroom: 0.01
providers:
  cliproxy_codex:
    adapter: openai_compatible
    base_url: http://127.0.0.1:8317
    api_key_env: CPA_KEY
    proxy: none
    cache_domain: cliproxy_codex
    quota_key: cliproxy_codex_oauth
    billing: plan
    tier: 1
    priority: 4000
    timeout_s: 600
    windows:
      - {name: 5h, seconds: 18000, limit: 100, mode: rolling}
      - {name: 7d, seconds: 604800, limit: 100, mode: rolling}
    usage:
      format: cpa_management
      path: /v0/management/auth-files
      auth_file: /old/.management-key
      window_map: {primary: 5h, secondary: 7d}
    models:
      gpt-6.1-sol: {capabilities: [tool_calling, vision], context: 272000}
  cliproxy_codex_anthropic:
    adapter: anthropic
    base_url: http://127.0.0.1:8317
    api_key_env: CPA_KEY
    proxy: none
    cache_domain: cliproxy_codex_anthropic
    quota_key: cliproxy_codex_oauth
    billing: plan
    tier: 1
    priority: 4000
    timeout_s: 600
    windows:
      - {name: 5h, seconds: 18000, limit: 100, mode: rolling}
      - {name: 7d, seconds: 604800, limit: 100, mode: rolling}
    usage:
      format: cpa_management
      path: /v0/management/auth-files
      auth_file: /old/.management-key
      window_map: {primary: 5h, secondary: 7d}
    models:
      gpt-6.1-sol: {capabilities: [tool_calling, vision], context: 272000}
  antigravity_opus:
    adapter: anthropic
    base_url: http://127.0.0.1:8080
    api_key_env: API_KEY
    proxy: none
    headers:
      x-gateway-session: "{session_id}"
    cache_domain: antigravity_opus46
    supports_inline_tool_additions: false
    billing: plan
    tier: 3
    priority: 0
    timeout_s: 600
    windows:
      - {name: quota, seconds: 1800, limit: 100.0, mode: rolling}
    usage:
      path: /account-limits
      format: antigravity_limits
      auth: webui-password
      auth_env: WEBUI_PASSWORD
      live_readout: true
      window_map: {quota: quota}
    models:
      claude-opus-4-6-thinking: {capabilities: [tool_calling], context: 200000}
  deepseek:
    adapter: openai_compatible
    base_url: https://api.deepseek.com
    api_key_env: DS_KEY
    proxy: none
    cache_domain: ds_official_fallback
    billing: payg
    last_resort: true
    tier: 3
    priority: 0
    timeout_s: 600
    windows: []
    models:
      deepseek-flash: {capabilities: [tool_calling], context: 1048576}
model_aliases:
  smart-cc:
    - cliproxy_codex_anthropic/gpt-6.1-sol
    - antigravity_opus/claude-opus-4-6-thinking
  smart:
    - cliproxy_codex/gpt-6.1-sol
    - deepseek/deepseek-flash
"""


def _write_config(tmp_path: Path, name: str = "providers.candidate.yaml") -> Path:
    env_file = tmp_path / "gateway.env"
    env_file.write_text("DS_KEY=fake-ds\nCPA_KEY=fake-cpa\nAPI_KEY=fake-api\n")
    path = tmp_path / name
    path.write_text(CONFIG_TEMPLATE.replace("__ENV_FILE__", str(env_file)))
    return path


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _manifest_bundle(
    tmp_path: Path,
    *,
    port: int = 18317,
    codex_mode: str = "access_only",
    binary_sha: str | None = None,
    runtime_dir: Path | None = None,
) -> dict:
    runtime = runtime_dir if runtime_dir is not None else tmp_path / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "management.key").write_text("fake-management-key\n")
    (runtime / "client.env").write_text("CPA_V8_KEY=fake-client-key\n")
    config = runtime / "config.yaml"
    config.write_text("port: 18317\n")
    binary = tmp_path / "cpa-bin"
    binary.write_bytes(b"fake-binary")
    binary.chmod(0o700)
    manifest = {
        "binary_path": str(binary),
        "binary_sha256": binary_sha or _sha(binary.read_bytes()),
        "config_path": str(config),
        "config_sha256": _sha(config.read_bytes()),
        "runtime_dir": str(runtime),
        "port": port,
        "google": {
            "group": "google",
            "accounts": {"acct": "auth-acct.json"},
            "model_exclusions": {"acct": []},
        },
        "codex_mode": codex_mode,
        "auth_identity_sha256": "a" * 64,
        "created_at": "2026-11-07T00:00:00Z",
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    return {
        "manifest": manifest,
        "manifest_path": manifest_path,
        "runtime": runtime,
        "binary": binary,
        "config": config,
    }


@pytest.fixture()
def bundle(tmp_path: Path) -> dict:
    return _manifest_bundle(tmp_path)


# --------------------------------------------------------------------------- candidate


def test_candidate_rewrites_only_three_legs_and_never_touches_live(
    tmp_path: Path, bundle: dict
) -> None:
    live = _write_config(tmp_path, "providers.live.yaml")
    candidate_path = _write_config(tmp_path, "providers.candidate.yaml")
    live_before = live.read_bytes()
    before = cpa_ops.yaml.safe_load(candidate_path.read_text(encoding="utf-8"))

    result = cpa_ops.candidate(
        bundle["manifest_path"],
        candidate_path,
        _sha(candidate_path.read_bytes()),
    )

    assert live.read_bytes() == live_before
    after = cpa_ops.yaml.safe_load(candidate_path.read_text(encoding="utf-8"))
    assert result["providers"] == 3
    assert result["settings"] == 1
    assert result["sha256"] == _sha(candidate_path.read_bytes())

    assert set(after["providers"]) == set(before["providers"])
    for pid in ("deepseek",):
        assert after["providers"][pid] == before["providers"][pid]
    assert after["model_aliases"] == before["model_aliases"]
    assert after["control"] == before["control"]
    assert after["settings"]["env_files"][0] == before["settings"]["env_files"][0]

    for pid in cpa_ops.CODEX_PROVIDERS:
        prov = after["providers"][pid]
        assert prov["base_url"] == "http://127.0.0.1:18317"
        assert prov["api_key_env"] == cpa_ops.CPA_CLIENT_KEY_ENV
        assert prov["usage"]["format"] == "cpa_management"
        assert prov["usage"]["path"] == "/v0/management/auth-files"
        assert prov["usage"]["auth_file"] == str(bundle["runtime"] / "management.key")
        # models / tier / windows 等公开身份不变
        assert prov["models"] == before["providers"][pid]["models"]
        assert prov["windows"] == before["providers"][pid]["windows"]
        assert prov["tier"] == before["providers"][pid]["tier"]

    for pid in cpa_ops.GOOGLE_PROVIDERS:
        prov = after["providers"][pid]
        assert prov["base_url"] == "http://127.0.0.1:18317"
        assert prov["api_key_env"] == cpa_ops.CPA_CLIENT_KEY_ENV
        # 资格只以 accounts 进入每腿；model_exclusions 留在 manifest，不塞进候选。
        model = next(iter(before["providers"][pid]["models"]))
        assert prov["cliproxy"] == {
            "group": f"google:{model}",
            "accounts": bundle["manifest"]["google"]["accounts"],
        }
        usage = prov["usage"]
        assert usage["format"] == "cpa_antigravity"
        assert usage["path"] == "/v8/management/credentials"
        assert usage["auth_file"] == str(bundle["runtime"] / "management.key")
        assert usage["live_readout"] is True
        assert usage["window_map"] == {"quota": "quota"}
        assert "auth" not in usage and "auth_env" not in usage
        assert prov["models"] == before["providers"][pid]["models"]
        assert prov["windows"] == before["providers"][pid]["windows"]

    assert after["settings"]["env_files"][-1] == str(bundle["runtime"] / "client.env")


def _eligible_bundle(tmp_path: Path, bundle: dict, google: dict) -> Path:
    """用显式资格映射覆盖 fixture 的 manifest，返回新 manifest 路径。"""
    manifest = json.loads(json.dumps(bundle["manifest"]))
    manifest["google"] = google
    path = tmp_path / "eligibility-manifest.json"
    path.write_text(json.dumps(manifest))
    return path


def test_candidate_filters_accounts_per_google_leg_model(
    tmp_path: Path, bundle: dict
) -> None:
    """opus 排除账号只从 opus 腿消失；Gemini 已不在 CPA。"""
    manifest_path = _eligible_bundle(tmp_path, bundle, {
        "group": "google",
        "accounts": {"g-a": "a.json", "g-b": "b.json", "g-c": "c.json"},
        "model_exclusions": {
            "g-a": ["gemini-3.8-flash-high"],
            "g-b": ["claude-opus-4-6-thinking"],
            "g-c": [],
        },
    })
    candidate_path = _write_config(tmp_path)

    result = cpa_ops.candidate(
        manifest_path, candidate_path, _sha(candidate_path.read_bytes()),
    )

    after = cpa_ops.yaml.safe_load(candidate_path.read_text(encoding="utf-8"))
    # 每条 Google 腿一个独立组命名空间，避开「同组必须同映射」的 schema 约束。
    assert after["providers"]["antigravity_opus"]["cliproxy"] == {
        "group": "google:claude-opus-4-6-thinking",
        "accounts": {"g-a": "a.json", "g-c": "c.json"},
    }
    assert result["providers"] == 3
    for pid in cpa_ops.CODEX_PROVIDERS:
        assert "cliproxy" not in after["providers"][pid]


@pytest.mark.parametrize("model", ["claude-opus-4-6-thinking"])
def test_candidate_fails_when_google_leg_has_no_eligible_account(
    tmp_path: Path, bundle: dict, model: str
) -> None:
    """某腿过滤后为空必须明确失败，候选一个字节不动。"""
    manifest_path = _eligible_bundle(tmp_path, bundle, {
        "group": "google",
        "accounts": {"g-a": "a.json"},
        "model_exclusions": {"g-a": [model]},
    })
    candidate_path = _write_config(tmp_path)
    before = candidate_path.read_bytes()

    with pytest.raises(cpa_ops.OpsError, match="无可用账号"):
        cpa_ops.candidate(manifest_path, candidate_path, _sha(before))

    assert candidate_path.read_bytes() == before


def test_candidate_rejects_retired_cpa_gemini_provider(
    tmp_path: Path, bundle: dict
) -> None:
    candidate_path = _write_config(tmp_path)
    data = cpa_ops.yaml.safe_load(candidate_path.read_text(encoding="utf-8"))
    data["providers"]["antigravity_gemini"] = {
        "models": {"gemini-3.8-flash-high": {}},
    }
    candidate_path.write_text(cpa_ops.yaml.safe_dump(data, sort_keys=False))
    before = candidate_path.read_bytes()

    with pytest.raises(cpa_ops.OpsError, match="退役"):
        cpa_ops.candidate(
            bundle["manifest_path"], candidate_path, _sha(before),
        )

    assert candidate_path.read_bytes() == before


@pytest.mark.parametrize("mutation", ["missing", "extra-prefix", "bad-list"])
def test_candidate_rejects_manifest_without_valid_model_exclusions(
    tmp_path: Path, bundle: dict, mutation: str
) -> None:
    """资格未显式表达时拒绝，不退回「全部账号都可用」的旧行为。"""
    google = {
        "group": "google",
        "accounts": {"g-a": "a.json"},
        "model_exclusions": {"g-a": []},
    }
    if mutation == "missing":
        del google["model_exclusions"]
    elif mutation == "extra-prefix":
        google["model_exclusions"] = {"g-a": [], "g-disabled": []}
    else:
        google["model_exclusions"] = {"g-a": [123]}
    manifest_path = _eligible_bundle(tmp_path, bundle, google)
    candidate_path = _write_config(tmp_path)
    before = candidate_path.read_bytes()

    with pytest.raises(cpa_ops.OpsError, match="model_exclusions"):
        cpa_ops.candidate(manifest_path, candidate_path, _sha(before))

    assert candidate_path.read_bytes() == before


def test_candidate_cas_mismatch_leaves_every_byte_untouched(
    tmp_path: Path, bundle: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate_path = _write_config(tmp_path)
    before = candidate_path.read_bytes()

    def _must_not_validate(_path):
        raise AssertionError("CAS 失败时不应进入校验")

    monkeypatch.setattr(cpa_ops, "_validate_candidate_with_loader", _must_not_validate)
    with pytest.raises(cpa_ops.OpsError, match="CAS"):
        cpa_ops.candidate(bundle["manifest_path"], candidate_path, "0" * 64)
    assert candidate_path.read_bytes() == before


def test_candidate_reuses_model_management_lock() -> None:
    from orchestra import model_management

    assert cpa_ops.candidate_lock is model_management.candidate_lock


def test_candidate_without_arguments_never_writes(
    tmp_path: Path, bundle: dict
) -> None:
    candidate_path = _write_config(tmp_path)
    before = candidate_path.read_bytes()

    with pytest.raises(SystemExit) as exc:
        cpa_ops.main(["candidate", "--candidate", str(candidate_path)])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        cpa_ops.main([])
    assert exc.value.code == 2
    assert candidate_path.read_bytes() == before


def test_candidate_cli_output_is_only_sha_and_counts(
    tmp_path: Path, bundle: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    candidate_path = _write_config(tmp_path)
    rc = cpa_ops.main(
        [
            "candidate",
            "--manifest",
            str(bundle["manifest_path"]),
            "--candidate",
            str(candidate_path),
            "--expected-sha",
            _sha(candidate_path.read_bytes()),
        ]
    )
    out, err = capsys.readouterr()
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 3
    assert lines[0].startswith("sha256=") and len(lines[0]) == len("sha256=") + 64
    assert lines[1] == "changed_providers=3"
    assert lines[2] == "changed_settings=1"
    assert "fake-client-key" not in out + err
    assert "fake-management-key" not in out + err

    new_sha = lines[0].split("=", 1)[1]
    rc = cpa_ops.main(
        [
            "candidate",
            "--manifest",
            str(bundle["manifest_path"]),
            "--candidate",
            str(candidate_path),
            "--expected-sha",
            new_sha,
        ]
    )
    out, _ = capsys.readouterr()
    assert rc == 0
    assert out.strip().splitlines()[1:] == [
        "changed_providers=0",
        "changed_settings=0",
    ]


# --------------------------------------------------------------------------- serve


class FakeChild:
    def __init__(self, polls: int = 2, exit_code: int = 0, ignore_term: bool = False):
        self.pid = 987654
        self.returncode: int | None = None
        self._polls = polls
        self._exit_code = exit_code
        self._ignore_term = ignore_term
        self.terminate_calls = 0
        self.kill_calls = 0
        self.waits: list[float | None] = []
        self.send_signals: list[int] = []

    def poll(self) -> int | None:
        if self.returncode is not None:
            return self.returncode
        if self._polls > 0:
            self._polls -= 1
            return None
        self.returncode = self._exit_code
        return self.returncode

    def terminate(self) -> None:
        self.terminate_calls += 1
        if not self._ignore_term:
            self.returncode = -signal.SIGTERM

    def kill(self) -> None:
        self.kill_calls += 1
        self.returncode = -signal.SIGKILL

    def send_signal(self, sig: int) -> None:
        self.send_signals.append(sig)
        if sig == signal.SIGTERM:
            self.terminate()
        else:
            self.kill()

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        if self.returncode is not None:
            return self.returncode
        if self._ignore_term and self.kill_calls == 0:
            raise subprocess.TimeoutExpired("fake", timeout)
        return self.returncode if self.returncode is not None else 0


@pytest.fixture()
def fake_runtime(tmp_path: Path, bundle: dict, monkeypatch: pytest.MonkeyPatch) -> dict:
    summary = {
        "vault_path": "fake-vault",
        "google_accounts": 0,
        "codex_accounts": 0,
        "management_hash_saved": False,
    }
    state: dict = {
        "actions": [],
        "outputs": [],
        "checkpoint_fail": False,
        "manifest_mutate": False,
        "manifest_paths": [],
        "spawn": None,
        "child": None,
    }

    def fake_helper(action, _vault, _runtime, output, *, manifest_path=None):
        state["actions"].append(action)
        state["outputs"].append((action, Path(output)))
        state["manifest_paths"].append(manifest_path)
        if action == "materialize":
            Path(output).write_text(json.dumps(bundle["manifest"]))
        if action == "checkpoint":
            if state["checkpoint_fail"]:
                raise cpa_ops.OpsError("checkpoint failed")
            # 模拟 cpa_runtime.checkpoint：摘要写到 --output（0600）。
            Path(output).write_text(json.dumps(summary))
            os.chmod(output, 0o600)
            if state["manifest_mutate"]:
                # 模拟旧缺陷/错误 helper：把摘要写回 manifest。
                Path(manifest_path).write_text(json.dumps(summary))

    monkeypatch.setattr(cpa_ops, "_run_helper", fake_helper)
    # FakeChild 不是本测试启动的真实进程组，不探测任意固定 PID。
    monkeypatch.setattr(cpa_ops, "_owned_group_exists", lambda _pid: False)
    return state


def _use_child(
    monkeypatch: pytest.MonkeyPatch,
    state: dict,
    child: FakeChild,
    *,
    capture_spawn: bool = True,
) -> FakeChild:
    def fake_spawn(binary, config, env):
        if capture_spawn:
            state["spawn"] = {"binary": binary, "config": config, "env": env}
        return child

    monkeypatch.setattr(cpa_ops, "_spawn", fake_spawn)
    state["child"] = child
    return child


def test_serve_normal_exit_runs_checkpoint_and_cleans(
    tmp_path: Path,
    bundle: dict,
    fake_runtime: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = _use_child(monkeypatch, fake_runtime, FakeChild(polls=0))
    rc = cpa_ops.serve(
        bundle["manifest_path"],
        tmp_path / "vault",
        bundle["runtime"],
        checkpoint_interval=0.01,
    )
    assert rc == 0
    assert fake_runtime["actions"] == ["materialize", "checkpoint"]
    assert fake_runtime["spawn"]["binary"] == bundle["binary"]
    assert fake_runtime["spawn"]["config"] == bundle["config"]
    env = fake_runtime["spawn"]["env"]
    assert env["HOME"].startswith(str(bundle["runtime"]))
    assert env["TMPDIR"].startswith(str(bundle["runtime"]))
    assert "PGSTORE" not in env and "GITSTORE" not in env
    assert "OBJECTSTORE" not in env and "MANAGEMENT_PASSWORD" not in env
    assert child.terminate_calls == 0 and child.kill_calls == 0


def test_serve_checkpoint_failure_stops_cpa_and_fails(
    tmp_path: Path,
    bundle: dict,
    fake_runtime: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = _use_child(
        monkeypatch, fake_runtime, FakeChild(polls=10**9, ignore_term=True)
    )
    signals: list[int] = []

    def fake_signal(_child, sig):
        signals.append(sig)
        _child.terminate() if sig == signal.SIGTERM else _child.kill()

    monkeypatch.setattr(cpa_ops, "_signal_owned_child", fake_signal)
    fake_runtime["checkpoint_fail"] = True

    with pytest.raises(cpa_ops.OpsError, match="checkpoint failed"):
        cpa_ops.serve(
            bundle["manifest_path"],
            tmp_path / "vault",
            bundle["runtime"],
            checkpoint_interval=0.01,
            terminate_timeout=0.01,
        )
    assert signals[:1] == [signal.SIGTERM]
    assert child.terminate_calls == 1


def test_serve_checkpoint_summary_lands_in_runtime_and_manifest_is_byte_identical(
    tmp_path: Path,
    bundle: dict,
    fake_runtime: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归：checkpoint 摘要写到 runtime/checkpoint.json，manifest 一字节不动。

    旧实现把 manifest 作为 checkpoint 的 --output，摘要会覆盖 manifest；本用例
    在旧实现上必然失败。
    """
    manifest_before = bundle["manifest_path"].read_bytes()
    _use_child(monkeypatch, fake_runtime, FakeChild(polls=2))

    rc = cpa_ops.serve(
        bundle["manifest_path"],
        tmp_path / "vault",
        bundle["runtime"],
        checkpoint_interval=0.01,
    )

    assert rc == 0
    assert bundle["manifest_path"].read_bytes() == manifest_before
    # 关键字段仍可解析（不被摘要 JSON 覆盖）。
    assert cpa_ops.load_manifest(bundle["manifest_path"])["port"] == 18317

    checkpoint_path = bundle["runtime"] / cpa_ops.CHECKPOINT_FILENAME
    assert checkpoint_path.is_file()
    assert json.loads(checkpoint_path.read_text())["vault_path"] == "fake-vault"
    assert stat.S_IMODE(checkpoint_path.stat().st_mode) == 0o600

    checkpoint_outputs = [
        path
        for action, path in fake_runtime["outputs"]
        if action == "checkpoint"
    ]
    assert checkpoint_outputs  # 至少一轮周期 checkpoint + 退出前一次
    assert all(path == checkpoint_path for path in checkpoint_outputs)
    assert all(
        path.resolve() != bundle["manifest_path"].resolve()
        for path in checkpoint_outputs
    )
    # 实现把 manifest 路径显式传给 helper，便于防御性拒绝。
    assert all(
        manifest_path == bundle["manifest_path"].resolve()
        for action, manifest_path in zip(
            fake_runtime["actions"], fake_runtime["manifest_paths"]
        )
        if action == "checkpoint"
    )


def test_serve_stops_and_fails_when_checkpoint_rewrites_manifest(
    tmp_path: Path,
    bundle: dict,
    fake_runtime: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归：即使 helper 错误地改写 manifest，serve 也必须停子进程并非零退出。"""
    manifest_before = bundle["manifest_path"].read_bytes()
    child = _use_child(monkeypatch, fake_runtime, FakeChild(polls=10**9))

    def fake_signal(_child, sig):
        _child.terminate() if sig == signal.SIGTERM else _child.kill()

    monkeypatch.setattr(cpa_ops, "_signal_owned_child", fake_signal)
    fake_runtime["manifest_mutate"] = True

    with pytest.raises(cpa_ops.OpsError, match="manifest"):
        cpa_ops.serve(
            bundle["manifest_path"],
            tmp_path / "vault",
            bundle["runtime"],
            checkpoint_interval=0.01,
            terminate_timeout=0.01,
        )

    assert bundle["manifest_path"].read_bytes() != manifest_before
    assert child.returncode is not None or child.terminate_calls >= 1
    # 摘要仍落在 runtime，而不是 manifest（帮助定位故障）。
    assert (bundle["runtime"] / cpa_ops.CHECKPOINT_FILENAME).is_file()


def test_run_helper_rejects_manifest_or_foreign_path_as_checkpoint_output(
    bundle: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """实现层面拒绝把 checkpoint 的 --output 指回 manifest 或其他路径。"""
    spawned: list[tuple] = []
    monkeypatch.setattr(
        cpa_ops.subprocess, "run", lambda *args, **kwargs: spawned.append(args)
    )

    with pytest.raises(cpa_ops.OpsError, match="摘要"):
        cpa_ops._run_helper(
            "checkpoint",
            bundle["runtime"],
            bundle["runtime"],
            bundle["manifest_path"],
            manifest_path=bundle["manifest_path"],
        )
    with pytest.raises(cpa_ops.OpsError, match="摘要"):
        cpa_ops._run_helper(
            "checkpoint",
            bundle["runtime"],
            bundle["runtime"],
            bundle["runtime"] / "other.json",
            manifest_path=bundle["manifest_path"],
        )
    with pytest.raises(cpa_ops.OpsError, match="manifest"):
        cpa_ops._run_helper(
            "checkpoint", bundle["runtime"], bundle["runtime"], bundle["runtime"]
        )
    assert spawned == []


def test_run_helper_checkpoint_passes_manifest_next_to_private_output(
    bundle: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回归：checkpoint 的 argv 必须同时带 --output 摘要与 --manifest。

    旧实现只传 --vault-root/--runtime-root/--output，helper 收不到 public
    manifest，CPA 把管理密钥行改写成 bcrypt 后 config_sha256 永远无法刷新；
    本用例在旧实现上必然失败。
    """
    calls: list[list[str]] = []

    class _Proc:
        returncode = 0

    def fake_run(command, **_kwargs):
        calls.append(list(command))
        return _Proc()

    monkeypatch.setattr(cpa_ops.subprocess, "run", fake_run)
    output = bundle["runtime"] / cpa_ops.CHECKPOINT_FILENAME
    manifest_abs = str(bundle["manifest_path"].resolve())

    cpa_ops._run_helper(
        "checkpoint",
        bundle["runtime"],
        bundle["runtime"],
        output,
        manifest_path=bundle["manifest_path"],
    )

    assert len(calls) == 1
    command = calls[0]
    assert command[0] == sys.executable
    assert command[1].endswith("cpa_runtime.py")
    assert command[2] == "checkpoint"
    assert "--adopt-new-codex" in command
    # manifest 必须以绝对路径作为 --manifest 的值，且只出现一次。
    assert command.count("--manifest") == 1
    assert command[command.index("--manifest") + 1] == manifest_abs
    # 私有摘要仍是 --output 的值，manifest 绝不能被当成 --output。
    assert command[command.index("--output") + 1] == str(output)
    assert command[command.index("--output") + 1] != manifest_abs
    assert command.index("--manifest") > command.index("--output")


def test_run_helper_materialize_never_passes_manifest_flag(
    bundle: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """materialize 行为不变：仍只用 --output 承载 manifest 路径。"""
    calls: list[list[str]] = []

    class _Proc:
        returncode = 0

    def fake_run(command, **_kwargs):
        calls.append(list(command))
        return _Proc()

    monkeypatch.setattr(cpa_ops.subprocess, "run", fake_run)
    cpa_ops._run_helper(
        "materialize", bundle["runtime"], bundle["runtime"], bundle["manifest_path"]
    )

    assert len(calls) == 1
    command = calls[0]
    assert command[2] == "materialize"
    assert "--manifest" not in command
    assert command[command.index("--output") + 1] == str(bundle["manifest_path"])


def test_checkpoint_output_never_collides_with_manifest(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    colliding = runtime / cpa_ops.CHECKPOINT_FILENAME
    with pytest.raises(cpa_ops.OpsError, match="manifest"):
        cpa_ops._checkpoint_output(runtime, colliding)
    assert cpa_ops._checkpoint_output(runtime, tmp_path / "manifest.json") == colliding


def test_serve_rejects_manifest_missing_fields_after_materialize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _manifest_bundle(tmp_path)
    broken = {key: value for key, value in bundle["manifest"].items() if key != "port"}
    spawned: list[tuple] = []

    def fake_helper(action, _vault, _runtime, output, *, manifest_path=None):
        if action == "materialize":
            Path(output).write_text(json.dumps(broken))

    monkeypatch.setattr(cpa_ops, "_run_helper", fake_helper)
    monkeypatch.setattr(cpa_ops, "_spawn", lambda *args, **kwargs: spawned.append(args))

    with pytest.raises(cpa_ops.OpsError, match="port"):
        cpa_ops.serve(bundle["manifest_path"], tmp_path / "vault", bundle["runtime"])
    assert spawned == []


def test_serve_refuses_binary_sha_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _manifest_bundle(tmp_path, binary_sha="0" * 64)
    state: dict = {"actions": [], "spawn": None}

    def fake_helper(action, _vault, _runtime, output, *, manifest_path=None):
        state["actions"].append(action)
        if action == "materialize":
            Path(output).write_text(json.dumps(bundle["manifest"]))

    monkeypatch.setattr(cpa_ops, "_run_helper", fake_helper)
    monkeypatch.setattr(
        cpa_ops,
        "_spawn",
        lambda *args, **kwargs: state.__setitem__("spawn", args),
    )
    with pytest.raises(cpa_ops.OpsError, match="sha256"):
        cpa_ops.serve(bundle["manifest_path"], tmp_path / "vault", bundle["runtime"])
    assert state["spawn"] is None


@pytest.mark.parametrize(
    "overrides",
    [{"port": 9999}, {"codex_mode": "full_refresh"}],
)
def test_serve_refuses_bad_port_or_refresh_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overrides: dict
) -> None:
    bundle = _manifest_bundle(tmp_path, **overrides)

    def fake_helper(action, _vault, _runtime, output, *, manifest_path=None):
        if action == "materialize":
            Path(output).write_text(json.dumps(bundle["manifest"]))

    monkeypatch.setattr(cpa_ops, "_run_helper", fake_helper)
    with pytest.raises(cpa_ops.OpsError):
        cpa_ops.serve(bundle["manifest_path"], tmp_path / "vault", bundle["runtime"])


def test_serve_refuses_runtime_root_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _manifest_bundle(tmp_path)
    other = tmp_path / "other-runtime"
    other.mkdir()

    def fake_helper(action, _vault, _runtime, output, *, manifest_path=None):
        if action == "materialize":
            Path(output).write_text(json.dumps(bundle["manifest"]))

    monkeypatch.setattr(cpa_ops, "_run_helper", fake_helper)
    with pytest.raises(cpa_ops.OpsError, match="runtime"):
        cpa_ops.serve(bundle["manifest_path"], tmp_path / "vault", other)


@pytest.mark.parametrize("codex_mode", ["access_only", "full"])
def test_verify_manifest_accepts_both_codex_modes(
    tmp_path: Path, codex_mode: str
) -> None:
    """交接后 codex_mode 合法变为 full；两种模式都必须通过 manifest 校验。"""
    bundle = _manifest_bundle(tmp_path, codex_mode=codex_mode)
    binary, config = cpa_ops._verify_manifest(bundle["manifest"], bundle["runtime"])
    assert binary == bundle["binary"]
    assert config == bundle["config"]


def test_serve_accepts_codex_only_runtime(
    tmp_path: Path, bundle: dict, fake_runtime: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """主动删除全部 Google 账号后，合法 Codex-only runtime 仍能受管启动。"""
    bundle["manifest"]["google"]["accounts"] = {}
    bundle["manifest"]["google"]["model_exclusions"] = {}
    bundle["manifest"]["codex"] = {
        "accounts": {f"c-{i}": f"codex-{i}.json" for i in range(4)},
    }
    _use_child(monkeypatch, fake_runtime, FakeChild(polls=0))
    assert cpa_ops.serve(
        bundle["manifest_path"], tmp_path / "vault", bundle["runtime"],
    ) == 0
    assert fake_runtime["actions"] == ["materialize", "checkpoint"]
    assert fake_runtime["spawn"]["binary"] == bundle["binary"]


def test_google_candidate_validation_still_rejects_empty_accounts(bundle: dict) -> None:
    bundle["manifest"]["google"]["accounts"] = {}
    bundle["manifest"]["google"]["model_exclusions"] = {}
    with pytest.raises(cpa_ops.OpsError, match="accounts"):
        cpa_ops._manifest_google(bundle["manifest"])


@pytest.mark.parametrize("exclusions", [None, {"removed-account": []}])
def test_codex_only_runtime_still_requires_matching_google_exclusions(
    bundle: dict, exclusions,
) -> None:
    bundle["manifest"]["google"]["accounts"] = {}
    bundle["manifest"]["google"]["model_exclusions"] = exclusions
    with pytest.raises(cpa_ops.OpsError, match="model_exclusions"):
        cpa_ops._verify_manifest(bundle["manifest"], bundle["runtime"])


@pytest.mark.parametrize("codex_mode", ["bogus", None])
def test_verify_manifest_rejects_unknown_codex_mode(
    tmp_path: Path, codex_mode: str | None
) -> None:
    """负控：非法/None 的 codex_mode 仍须抛错，且不得再声称只能是 access_only。"""
    bundle = _manifest_bundle(tmp_path, codex_mode=codex_mode)
    with pytest.raises(cpa_ops.OpsError) as excinfo:
        cpa_ops._verify_manifest(bundle["manifest"], bundle["runtime"])
    message = str(excinfo.value)
    assert "codex_mode" in message
    assert "必须是 access_only" not in message


def test_verify_manifest_rejects_missing_codex_mode(tmp_path: Path) -> None:
    """负控：缺 codex_mode 字段同样失败，不能被 get() 的默认值放过。"""
    bundle = _manifest_bundle(tmp_path)
    del bundle["manifest"]["codex_mode"]
    with pytest.raises(cpa_ops.OpsError) as excinfo:
        cpa_ops._verify_manifest(bundle["manifest"], bundle["runtime"])
    assert "codex_mode" in str(excinfo.value)


def test_verify_manifest_still_rejects_runtime_dir_mismatch(tmp_path: Path) -> None:
    """放行 full 不得顺带放宽 runtime_dir 校验。"""
    bundle = _manifest_bundle(tmp_path, codex_mode="full")
    other = tmp_path / "other-runtime"
    other.mkdir()
    with pytest.raises(cpa_ops.OpsError, match="runtime_dir"):
        cpa_ops._verify_manifest(bundle["manifest"], other)


def test_verify_manifest_still_rejects_binary_sha_mismatch(tmp_path: Path) -> None:
    """放行 full 不得顺带放宽 binary sha 校验。"""
    bundle = _manifest_bundle(tmp_path, codex_mode="full", binary_sha="0" * 64)
    with pytest.raises(cpa_ops.OpsError, match="sha256"):
        cpa_ops._verify_manifest(bundle["manifest"], bundle["runtime"])


def test_terminate_child_escalates_after_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = FakeChild(polls=10**9, ignore_term=True)
    signals: list[int] = []

    def fake_signal(_child, sig):
        signals.append(sig)
        if sig == signal.SIGTERM:
            _child.terminate_calls += 1  # 第一次 SIGTERM 不生效
        else:
            _child.kill()

    monkeypatch.setattr(cpa_ops, "_signal_owned_child", fake_signal)
    monkeypatch.setattr(cpa_ops, "_owned_group_exists", lambda _pid: False)
    cpa_ops._terminate_child(child, timeout=0.01)
    assert signals == [signal.SIGTERM, signal.SIGKILL]
    assert child.kill_calls == 1


def test_spawn_source_contract_keeps_child_logs_off_journal() -> None:
    import inspect

    source = inspect.getsource(cpa_ops._spawn)
    assert "stdout=subprocess.DEVNULL" in source
    assert "stderr=subprocess.DEVNULL" in source
    assert "start_new_session=True" in source
    assert "--config" in source and "--local-model" in source


# --------------------------------------------------------------------------- gw.sh


GW_NEW_CONFIG = """settings: {}
providers:
  antigravity_gemini:
    cliproxy:
      group: google
      accounts: {acct: auth-acct.json}
"""

GW_OLD_CONFIG = """settings: {}
providers:
  antigravity_gemini:
    base_url: http://127.0.0.1:8080
"""


def _gw_env(tmp_path: Path, config_text: str) -> tuple[dict, Path, Path]:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text('{"env": {}}')
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    systemctl_log = tmp_path / "systemctl.log"
    curl_log = tmp_path / "curl.log"
    (fake_bin / "systemctl").write_text(
        "#!/usr/bin/env bash\n"
        'printf \'%s\\n\' "$*" >> "$GW_SYSTEMCTL_LOG"\n'
        'case "$*" in *is-active*) echo inactive ;; esac\n'
    )
    (fake_bin / "curl").write_text(
        "#!/usr/bin/env bash\n"
        'printf \'%s\\n\' "$*" >> "$GW_CURL_LOG"\n'
        "printf '%s\\n' '{\"content\":[{\"type\":\"text\",\"text\":\"OK\"}]}' '200'\n"
    )
    for name in ("systemctl", "curl"):
        (fake_bin / name).chmod(0o755)
    config = tmp_path / "providers.live.yaml"
    config.write_text(config_text)
    env = dict(os.environ)
    env.update(
        HOME=str(home),
        GW_CONFIG=str(config),
        GW_SYSTEMCTL_LOG=str(systemctl_log),
        GW_CURL_LOG=str(curl_log),
        PATH=f"{fake_bin}:{env.get('PATH', '/usr/bin:/bin')}",
    )
    return env, systemctl_log, curl_log


def _run_gw(tmp_path: Path, config_text: str, *args: str):
    if shutil.which("jq") is None:
        pytest.skip("gw.sh 依赖 jq")
    env, systemctl_log, curl_log = _gw_env(tmp_path, config_text)
    proc = subprocess.run(
        ["bash", str(GATEWAY_ROOT / "gw.sh"), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return proc, systemctl_log, curl_log


@pytest.mark.parametrize("previous_force", [None, "0", "1"])
def test_gw_on_switches_live_settings_and_preserves_role_isolation(tmp_path: Path, previous_force) -> None:
    env, log, _ = _gw_env(tmp_path, GW_NEW_CONFIG)
    settings = Path(env["HOME"]) / ".claude" / "settings.json"
    original = {"model": "sonnet", "language": "zh-CN", "env": {
        "UNRELATED": "keep", "ANTHROPIC_API_KEY": "fake-key",
        "ANTHROPIC_BASE_URL": "http://previous.invalid",
        "CLAUDE_CODE_SUBAGENT_MODEL": "agentos-subordinate",
    }}
    if previous_force is not None:
        original["env"]["CLAUDE_CODE_SUBAGENT_MODEL_FORCE"] = previous_force
    settings.write_text(json.dumps(original))
    # 模拟有活跃会话；切换不得因此拒绝或结束会话。
    fake_bin = Path(env["PATH"].split(":")[0])
    (fake_bin / "pgrep").write_text("#!/bin/sh\nprintf '12345\\n'\n")
    (fake_bin / "pgrep").chmod(0o755)
    for command in ("on", "on", "off"):
        proc = subprocess.run(
            ["bash", str(GATEWAY_ROOT / "gw.sh"), command], env=env,
            capture_output=True, text=True, timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        current = json.loads(settings.read_text())
        if command == "on":
            assert current["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "agentos-subordinate"
            for role in ("SONNET", "OPUS", "FABLE"):
                assert current["env"][f"ANTHROPIC_DEFAULT_{role}_MODEL"] == "agentos-superior"
            assert current["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] == "agentos-subordinate"
            assert current["env"]["CLAUDE_CODE_SUBAGENT_MODEL_FORCE"] == "1"
            assert current["language"] == "zh-CN"
            assert current["env"]["UNRELATED"] == "keep"
            assert current["env"]["ANTHROPIC_API_KEY"] == "fake-key"
        else:
            assert current == original
    assert "restart" not in log.read_text()
    assert "stop" not in log.read_text()


def test_gw_on_extends_old_restore_record_without_losing_existing_sub_model(tmp_path):
    env, _, _ = _gw_env(tmp_path, GW_NEW_CONFIG)
    config_dir = Path(env["HOME"]) / ".claude"
    settings = config_dir / "settings.json"
    settings.write_text(json.dumps({"env": {
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:8000",
        "CLAUDE_CODE_SUBAGENT_MODEL": "previous-sub",
    }}))
    (config_dir / ".gw-launcher.json").write_text(json.dumps({
        "written": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8000"},
        "prev": {"ANTHROPIC_BASE_URL": "http://previous.invalid"},
    }))
    for command in ("on", "off"):
        proc = subprocess.run(
            ["bash", str(GATEWAY_ROOT / "gw.sh"), command], env=env,
            capture_output=True, text=True, timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
    result = json.loads(settings.read_text())["env"]
    assert result["CLAUDE_CODE_SUBAGENT_MODEL"] == "previous-sub"
    assert result["ANTHROPIC_BASE_URL"] == "http://previous.invalid"


@pytest.mark.parametrize("mode, main, sub", [
    ("new", "agentos-superior", "agentos-subordinate"),
    ("old", "smart-cc", "smart-cc"),
])
def test_switcher_updates_role_and_fresh_sub_settings(tmp_path, monkeypatch, mode, main, sub):
    from orchestra import switcher
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"language": "zh-CN", "env": {"UNRELATED": "keep"}}))
    monkeypatch.setattr(switcher, "SETTINGS_FILE", str(settings))
    monkeypatch.setattr(switcher, "BACKUP_DIR", str(tmp_path / "backups"))
    assert switcher.update_claude_settings(mode) is True
    result = json.loads(settings.read_text())
    assert result["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"] == main
    assert result["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] == sub
    assert result["env"]["CLAUDE_CODE_SUBAGENT_MODEL_FORCE"] == "1"
    assert result["env"]["UNRELATED"] == "keep"
    assert result["language"] == "zh-CN"


@pytest.mark.parametrize("settings_ok, expected", [(True, 0), (False, 4)])
def test_switcher_same_target_updates_live_bindings_without_service_restart(
    tmp_path, monkeypatch, settings_ok, expected,
):
    from orchestra import switcher
    updates = []
    monkeypatch.setattr(switcher, "get_active_gateway_mode", lambda: ("new", str(tmp_path)))
    monkeypatch.setattr(switcher, "preflight_check", lambda _: (True, "test"))
    monkeypatch.setattr(switcher, "health_check", lambda **_: True)
    def update(mode):
        updates.append(mode)
        return settings_ok
    monkeypatch.setattr(switcher, "update_claude_settings", update)
    def forbidden(*args, **kwargs):
        pytest.fail("热更新不应重启服务、同步账本或重写服务单元")
    monkeypatch.setattr(switcher.subprocess, "run", forbidden)
    monkeypatch.setattr(switcher, "sync_ledger", forbidden)
    monkeypatch.setattr(switcher, "generate_service_unit", forbidden)
    assert switcher.switch_gateway("new") == expected
    assert updates == ["new"]


def test_switcher_settings_failure_is_not_reported_as_success(tmp_path, monkeypatch, capsys):
    from orchestra import switcher
    monkeypatch.setattr(switcher, "SERVICE_FILE", str(tmp_path / "service"))
    state = tmp_path / "state.json"
    monkeypatch.setattr(switcher, "ACTIVE_GATEWAY_STATE", str(state))
    monkeypatch.setattr(switcher, "get_active_gateway_mode", lambda: ("unknown", ""))
    monkeypatch.setattr(switcher, "preflight_check", lambda _: (True, "test"))
    monkeypatch.setattr(switcher, "health_check", lambda **_: True)
    monkeypatch.setattr(switcher, "update_claude_settings", lambda _: False)
    monkeypatch.setattr(switcher.subprocess, "run", lambda *a, **kw: None)
    assert switcher.switch_gateway("new") == 4
    assert not state.exists()
    out = capsys.readouterr()
    assert "成功切换" not in out.out
    assert "配置未写入" in out.err


def test_gw_ds_keeps_fresh_sub_on_the_same_endpoint(tmp_path: Path) -> None:
    env, _, _ = _gw_env(tmp_path, GW_NEW_CONFIG)
    config_dir = Path(env["HOME"]) / ".claude"
    settings = config_dir / "settings.json"
    settings.write_text(json.dumps({"env": {"KEEP": "1"}}))
    mapping = {"haiku": "deepseek-flash", "sonnet": "deepseek-flash",
               "opus": "deepseek-flash", "fable": "deepseek-flash"}
    (config_dir / "schemes.json").write_text(json.dumps({"schemes": {"cc": {
        "api_key": "fake-key", "base_url": "https://api.deepseek.com/anthropic",
        "mapping": mapping,
    }}}))
    (config_dir / "scheme.py").write_text(
        "import json, os, sys\n"
        "s = json.load(open(os.path.expanduser('~/.claude/settings.json')))\n"
        "m = json.load(open(os.path.expanduser('~/.claude/schemes.json')))['schemes']['cc']\n"
        "names = {'haiku': 'HAIKU', 'sonnet': 'SONNET', 'opus': 'OPUS', 'fable': 'FABLE'}\n"
        "for role, model in m['mapping'].items():\n"
        "    s.setdefault('env', {})['ANTHROPIC_DEFAULT_%s_MODEL' % names[role]] = model\n"
        "json.dump(s, open(os.path.expanduser('~/.claude/settings.json'), 'w'))\n"
        "raise SystemExit(0)\n"
    )
    proc = subprocess.run(
        ["bash", str(GATEWAY_ROOT / "gw.sh"), "ds"], env=env,
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    result = json.loads(settings.read_text())
    assert result["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] == "deepseek-flash"
    for role in ("HAIKU", "SONNET", "OPUS", "FABLE"):
        assert result["env"][f"ANTHROPIC_DEFAULT_{role}_MODEL"] == "deepseek-flash"
    assert result["env"]["KEEP"] == "1"


def test_gw_units_choose_cpa_v8_only_from_live_config(tmp_path: Path) -> None:
    proc, log, _ = _run_gw(tmp_path, GW_NEW_CONFIG, "status")
    text = log.read_text()
    assert "is-active cpa-v8" in text
    assert "is-active orchestra" in text
    assert "is-active cpa\n" not in text

    old_dir = tmp_path / "old"
    old_dir.mkdir()
    proc, log, _ = _run_gw(old_dir, GW_OLD_CONFIG, "status")
    text = log.read_text()
    assert "is-active cpa\n" in text
    assert "cpa-v8" not in text


def test_gw_google_status_is_retired_and_points_to_unified_sub(tmp_path: Path) -> None:
    proc, _, curl_log = _run_gw(tmp_path, GW_NEW_CONFIG, "google-status")
    assert proc.returncode == 2
    combined = proc.stderr + proc.stdout
    assert "退役" in combined
    assert "sub --model hydrogen4" in combined
    assert not curl_log.exists() or not curl_log.read_text().strip()


def test_gw_google_login_new_mode_never_restarts_old_node(tmp_path: Path) -> None:
    proc, log, _ = _run_gw(tmp_path, GW_NEW_CONFIG, "google-login")
    assert proc.returncode == 2
    assert "OAuth" in proc.stderr + proc.stdout
    logged = log.read_text() if log.exists() else ""
    assert "antigravity-claude-proxy" not in logged


def test_gw_source_contract_old_mode_still_present() -> None:
    source = (GATEWAY_ROOT / "gw.sh").read_text(encoding="utf-8")
    assert "UNITS=(cpa-v8 orchestra)" in source
    assert "UNITS=(cpa orchestra)" in source
    assert "cliproxy:" in source
    assert "127.0.0.1:8080" in source
    assert "antigravity-claude-proxy.service" in source
    assert "$GW_URL/v1/messages" in source
    assert "gemini-cc" in source


def test_serve_recovers_existing_runtime_before_materialize(tmp_path, bundle, fake_runtime, monkeypatch):
    (bundle["runtime"] / "auth").mkdir()
    _use_child(monkeypatch, fake_runtime, FakeChild(polls=0))
    assert cpa_ops.serve(bundle["manifest_path"], tmp_path / "vault", bundle["runtime"]) == 0
    assert fake_runtime["actions"] == ["checkpoint", "materialize", "checkpoint"]


def test_serve_recovery_failure_never_materializes(tmp_path, bundle, fake_runtime, monkeypatch):
    (bundle["runtime"] / "auth").mkdir()
    fake_runtime["checkpoint_fail"] = True
    with pytest.raises(cpa_ops.OpsError):
        cpa_ops.serve(bundle["manifest_path"], tmp_path / "vault", bundle["runtime"])
    assert fake_runtime["actions"] == ["checkpoint"]
    assert fake_runtime["spawn"] is None


def test_serve_holds_runtime_lock_until_final_checkpoint(tmp_path, bundle, fake_runtime, monkeypatch):
    original = cpa_ops._run_helper
    def helper(action, *args, **kwargs):
        with pytest.raises(cpa_ops.OpsError, match="runtime is serving"):
            with cpa_ops.runtime_lock(bundle["runtime"], cpa_ops.OpsError):
                pass
        return original(action, *args, **kwargs)
    monkeypatch.setattr(cpa_ops, "_run_helper", helper)
    _use_child(monkeypatch, fake_runtime, FakeChild(polls=0))
    assert cpa_ops.serve(bundle["manifest_path"], tmp_path / "vault", bundle["runtime"]) == 0
    with cpa_ops.runtime_lock(bundle["runtime"], cpa_ops.OpsError):
        pass  # 正常退出后释放锁。


def test_checkpoint_accepts_only_documented_manifest_updates(bundle, monkeypatch):
    def helper(_action, _vault, _runtime, output, *, manifest_path):
        current = json.loads(Path(manifest_path).read_text())
        current["auth_identity_sha256"] = "b" * 64
        Path(manifest_path).write_text(json.dumps(current))
        Path(output).write_text(json.dumps({"manifest_refreshed": True,
            "adopted_codex": 1, "adopted_google": 0}))
    monkeypatch.setattr(cpa_ops, "_run_helper", helper)
    cpa_ops._checkpoint_once(bundle["manifest_path"], bundle["runtime"], bundle["runtime"])
    assert json.loads(bundle["manifest_path"].read_text())["auth_identity_sha256"] == "b" * 64


def test_checkpoint_accepts_verified_bcrypt_manifest_refresh(bundle, monkeypatch):
    def helper(_action, _vault, _runtime, output, *, manifest_path):
        current = json.loads(Path(manifest_path).read_text())
        bundle["config"].write_text("port: 18317\nsecret-key: synthetic-bcrypt\n")
        current["config_sha256"] = _sha(bundle["config"].read_bytes())
        current["config_secret_rotated"] = True
        current["config_refreshed_at"] = "2026-11-09T15:00:00Z"
        Path(manifest_path).write_text(json.dumps(current))
        Path(output).write_text(json.dumps({"manifest_refreshed": True}))
    monkeypatch.setattr(cpa_ops, "_run_helper", helper)
    cpa_ops._checkpoint_once(bundle["manifest_path"], bundle["runtime"], bundle["runtime"])


@pytest.mark.parametrize("key,value", [("binary_path", "/tmp/other"), ("port", 1),
    ("google", {}), ("codex_mode", "full"), ("runtime_dir", "/tmp/other")])
def test_checkpoint_rejects_fixed_manifest_mutations(bundle, monkeypatch, key, value):
    def helper(_action, _vault, _runtime, output, *, manifest_path):
        current = json.loads(Path(manifest_path).read_text())
        current[key] = value
        Path(manifest_path).write_text(json.dumps(current))
        Path(output).write_text(json.dumps({"manifest_refreshed": True, "adopted_codex": 1}))
    monkeypatch.setattr(cpa_ops, "_run_helper", helper)
    with pytest.raises(cpa_ops.OpsError):
        cpa_ops._checkpoint_once(bundle["manifest_path"], bundle["runtime"], bundle["runtime"])


@pytest.mark.parametrize("code,expected", [(75, 1), (-9, 1), (1, 2)])
def test_helper_exit_classification_reaches_wrapper_cli(bundle, monkeypatch, code, expected):
    monkeypatch.setattr(cpa_ops.subprocess, "run", lambda *a, **k: type("Proc", (), {"returncode": code})())
    assert cpa_ops.main(["serve", "--manifest", str(bundle["manifest_path"]),
        "--vault-root", str(bundle["runtime"] / "vault"), "--runtime-root", str(bundle["runtime"])]) == expected


@pytest.mark.parametrize("failure", ["timeout", "spawn"])
def test_helper_transient_exceptions_are_retryable(bundle, monkeypatch, failure):
    def run(*_args, **_kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired("synthetic", 1)
        raise OSError("synthetic")
    monkeypatch.setattr(cpa_ops.subprocess, "run", run)
    assert cpa_ops.main(["serve", "--manifest", str(bundle["manifest_path"]),
        "--vault-root", str(bundle["runtime"] / "vault"), "--runtime-root", str(bundle["runtime"])]) == 1


def test_unit_template_limits_retry_and_preserves_deterministic_stop():
    unit = (GATEWAY_ROOT / "staging" / "systemd" / "cpa-v8.service").read_text()
    assert "Restart=on-failure" in unit
    assert "RestartPreventExitStatus=2" in unit
    assert "StartLimitIntervalSec=300" in unit
    assert "StartLimitBurst=5" in unit


def test_serve_child_exit_two_is_retryable(tmp_path, bundle, fake_runtime, monkeypatch):
    _use_child(monkeypatch, fake_runtime, FakeChild(polls=0, exit_code=2))
    assert cpa_ops.serve(bundle["manifest_path"], tmp_path / "vault", bundle["runtime"]) == 1
