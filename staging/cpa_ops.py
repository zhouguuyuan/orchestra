#!/usr/bin/env python3
"""CPA v8 运行接线的最小工具：候选配置 CAS 改写 + 受管 runtime serve。

边界（⛔ 不要扩写成通用发布框架）：

  · `candidate` 只做一件事：在既有候选 YAML 上把四条迁移 provider 指到
    manifest 声明的私有 CPA runtime，并复用
    `orchestra.model_management.candidate_lock` 的跨进程 flock 做
    「读 → CAS → 改 → GatewayConfig 校验 → 原子替换」。不改 live，不打印秘密。
  · `serve` 是 systemd 直接管理的 wrapper：先调用 staging/cpa_runtime.py 的
    `materialize`（CLI 是稳定边界），再校验 manifest 的固定端口与二进制 SHA，
    然后用**最小环境**启动 CPA binary。每 60s 与退出时调用 `checkpoint`，
    full 模式下自动校验收编新 Codex；残留 runtime 在 materialize 前先回收。
    摘要只写 `<runtime-root>/checkpoint.json`；manifest 仅允许 helper 归因过的
    配置哈希/轮换标记及新 Codex 身份摘要变化。checkpoint 失败先停子进程再非零退出。
  · 不实现 OAuth 刷新、不清理未知 runtime 文件、不按端口杀别的服务。
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import json
import math
from dataclasses import dataclass
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

# 校验必须复用**本仓库**的 loader；显式插入 repo root，不依赖旧 venv 的
# editable 映射（那可能指向另一份代码）。插入要在 import orchestra 之前。
_GATEWAY_ROOT = Path(__file__).resolve().parents[1]
if str(_GATEWAY_ROOT) not in sys.path:
    sys.path.insert(0, str(_GATEWAY_ROOT))

import yaml  # noqa: E402

from orchestra.model_management import (  # noqa: E402
    ModelConfigError,
    _validate_candidate_with_loader,
    candidate_lock,
)

from staging.cpa_runtime import runtime_lock  # noqa: E402

FIXED_PORT = 18317
# runtime client.env 提供的 CPA client key 变量名；helper 最终定名后在此对齐。
CPA_CLIENT_KEY_ENV = "CPA_V8_KEY"
CODEX_PROVIDERS = ("cliproxy_codex", "cliproxy_codex_anthropic")
# CPA keeps only the Google Opus leg.  Gemini 4 Hydrogen belongs to SeatMux,
# not this runtime, so a legacy Gemini provider is rejected before CAS writes.
GOOGLE_PROVIDERS = ("antigravity_opus",)
RETIRED_GEMINI_PROVIDER = "antigravity_gemini"
TARGET_PROVIDERS = CODEX_PROVIDERS + GOOGLE_PROVIDERS


@dataclass(frozen=True)
class RouteIdentity:
    """Stable route classification: agent, gateway, model and account."""

    agent: str
    gateway: str
    model: str
    account: str


CODEX_USAGE_PATH = "/v0/management/auth-files"
GOOGLE_USAGE_PATH = "/v8/management/credentials"
CODEX_GROUP = "codex"
GOOGLE_GROUP = "google"

CHECKPOINT_INTERVAL_S = 60.0
TERMINATE_TIMEOUT_S = 30.0
HELPER_TIMEOUT_S = 120.0
# checkpoint 摘要的固定私有落点（相对 --runtime-root）。绝不能指向 manifest。
CHECKPOINT_FILENAME = "checkpoint.json"

_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_CLIPROXY_PREFIX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")
_MANIFEST_FIELDS = (
    "binary_path",
    "binary_sha256",
    "config_path",
    "config_sha256",
    "runtime_dir",
    "port",
    "google",
    "codex_mode",
    "auth_identity_sha256",
    "created_at",
)


class OpsError(RuntimeError):
    """可安全打印到 stderr 的确定性失败，CLI 返回 2。"""


class OpsTransientError(OpsError):
    """超时、进程启动或 vault 暂不可用；CLI 返回 1，允许 systemd 重试。"""


# --------------------------------------------------------------------------- 基础工具


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _expect_sha(value: object, label: str) -> str:
    if not isinstance(value, str) or not _HEX64.fullmatch(value):
        raise OpsError(f"{label} 必须是 64 位小写十六进制 sha256")
    return value


def _normalize_path(value: str) -> str:
    return str(Path(value).expanduser().resolve())


def load_manifest(path: str | Path) -> dict:
    """读取并做字段存在性检查；不打印任何凭据内容。"""
    manifest_path = Path(path)
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise OpsError(f"manifest 不存在：{manifest_path}") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise OpsError("manifest 无法读取或不是合法 JSON") from None
    if not isinstance(raw, dict):
        raise OpsError("manifest 顶层必须是 object")
    missing = [name for name in _MANIFEST_FIELDS if name not in raw]
    if missing:
        raise OpsError(f"manifest 缺字段：{', '.join(missing)}")
    return raw


def _runtime_dir(manifest: dict) -> Path:
    value = manifest.get("runtime_dir")
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise OpsError("manifest.runtime_dir 必须是非空绝对路径")
    return Path(value).expanduser().resolve()


def _manifest_port(manifest: dict) -> int:
    value = manifest.get("port")
    if isinstance(value, bool) or not isinstance(value, int) or value != FIXED_PORT:
        raise OpsError(f"manifest.port 必须是固定端口 {FIXED_PORT}")
    return value


def _manifest_google(manifest: dict, *, allow_empty: bool = False) -> dict:
    """校验并返回资格映射：enabled accounts + 每账号的模型排除。

    ``model_exclusions`` 必须显式存在且与 ``accounts`` 同键；缺失即失败，
    绝不把「manifest 没写排除」解释成「没有排除」。
    """
    google = manifest.get("google")
    if not isinstance(google, dict):
        raise OpsError("manifest.google 必须是 object")
    if google.get("group") != GOOGLE_GROUP:
        raise OpsError(f"manifest.google.group 必须是 {GOOGLE_GROUP!r}")
    accounts = google.get("accounts")
    if not isinstance(accounts, dict) or (not accounts and not allow_empty):
        raise OpsError("manifest.google.accounts 必须是非空映射")
    for prefix, filename in accounts.items():
        if not isinstance(prefix, str) or not prefix:
            raise OpsError("manifest.google.accounts 的 prefix 必须是非空字符串")
        if not isinstance(filename, str) or not filename:
            raise OpsError("manifest.google.accounts 的 filename 必须是非空字符串")
    exclusions = google.get("model_exclusions")
    if not isinstance(exclusions, dict):
        raise OpsError(
            "manifest.google.model_exclusions 必须显式给出（可为空列表）；未修改"
        )
    if set(exclusions) != set(accounts):
        raise OpsError(
            "manifest.google.model_exclusions 的 prefix 必须与 enabled accounts 完全一致；未修改"
        )
    for prefix, models in exclusions.items():
        if not isinstance(models, list) or any(
            not isinstance(model, str) or not model for model in models
        ):
            raise OpsError(
                f"manifest.google.model_exclusions[{prefix!r}] 必须是模型名列表；未修改"
            )
    return google


def _manifest_codex(manifest: dict, *, allow_empty: bool = False) -> dict | None:
    """校验可选的 ``manifest.codex`` 段；缺失时返回 None 以兼容旧 manifest。"""
    if "codex" not in manifest:
        return None
    codex = manifest.get("codex")
    if not isinstance(codex, dict):
        raise OpsError("manifest.codex 必须是 object")
    if "group" in codex and codex.get("group") != CODEX_GROUP:
        raise OpsError(f"manifest.codex.group 必须是 {CODEX_GROUP!r}")
    accounts = codex.get("accounts")
    if not isinstance(accounts, dict):
        raise OpsError("manifest.codex.accounts 必须是 mapping")
    if not allow_empty and not accounts:
        raise OpsError("manifest.codex.accounts 必须是非空映射；未修改")
    seen_files: set[str] = set()
    for prefix, filename in accounts.items():
        if not isinstance(prefix, str) or not _CLIPROXY_PREFIX_RE.fullmatch(prefix):
            raise OpsError("manifest.codex.accounts 的 prefix 不合法")
        if not isinstance(filename, str) or not filename \
                or filename in {".", ".."} or "/" in filename or "\\" in filename:
            raise OpsError("manifest.codex.accounts 的 filename 必须是非空 basename")
        if filename in seen_files:
            raise OpsError("manifest.codex.accounts 中多个 prefix 不得指向同一文件")
        seen_files.add(filename)
    return codex


def _single_google_model(spec: dict, pid: str) -> str:
    """Google 腿必须声明唯一模型，才能确定「该腿需要哪个账号」。"""
    models = spec.get("models")
    if not isinstance(models, dict) or len(models) != 1:
        raise OpsError(f"{pid}: Google provider 必须声明唯一模型；未修改")
    model = next(iter(models))
    if not isinstance(model, str) or not model:
        raise OpsError(f"{pid}: 模型名必须是非空字符串；未修改")
    return model


# --------------------------------------------------------------------------- candidate


def _apply_manifest(manifest: dict, raw: dict) -> tuple[int, int]:
    """就地改写四腿；返回 (provider 变更数, settings 变更数)。"""
    providers = raw.get("providers")
    if not isinstance(providers, dict):
        raise OpsError("候选缺少 providers mapping；未修改")
    if RETIRED_GEMINI_PROVIDER in providers:
        raise OpsError(
            f"候选仍声明 {RETIRED_GEMINI_PROVIDER}；CPA 已退役 Gemini，"
            "请把 Gemini 4 Hydrogen 放进 SeatMux 统一执行目标；未修改"
        )
    missing = [
        pid for pid in TARGET_PROVIDERS if not isinstance(providers.get(pid), dict)
    ]
    if missing:
        raise OpsError(f"候选缺少四迁移 provider：{', '.join(missing)}；未修改")

    runtime_dir = _runtime_dir(manifest)
    client_env = runtime_dir / "client.env"
    if not client_env.is_file():
        raise OpsError("runtime/client.env 不存在；请先 materialize；未修改")
    management_key = str(runtime_dir / "management.key")
    base_url = f"http://127.0.0.1:{_manifest_port(manifest)}"
    google = _manifest_google(manifest)
    google_accounts = google["accounts"]
    google_exclusions = google["model_exclusions"]
    codex = _manifest_codex(manifest, allow_empty=False)

    changed_providers = 0
    for pid in TARGET_PROVIDERS:
        spec = providers[pid]
        before = copy.deepcopy(spec)
        spec["base_url"] = base_url
        spec["api_key_env"] = CPA_CLIENT_KEY_ENV
        usage = spec.get("usage")
        if not isinstance(usage, dict):
            raise OpsError(f"{pid}: 缺少 usage mapping；未修改")
        if pid in CODEX_PROVIDERS:
            usage["format"] = "cpa_management"
            usage["path"] = CODEX_USAGE_PATH
            usage["auth_file"] = management_key
            if codex is not None:
                # 两条 Codex 协议腿共用同一 group="codex" 与 accounts 映射，
                # 共享账号观测与会话粘滞；旧 manifest 无 codex 段时不伪造 prefix。
                spec["cliproxy"] = {
                    "group": CODEX_GROUP,
                    "accounts": dict(codex["accounts"]),
                }
        else:
            window_map = usage.get("window_map")
            if not isinstance(window_map, dict) or not window_map:
                raise OpsError(f"{pid}: usage.window_map 缺失；未修改")
            model = _single_google_model(spec, pid)
            # 逐腿资格：enabled 且该账号没有排除本腿的唯一模型。
            leg_accounts = {
                prefix: filename
                for prefix, filename in google_accounts.items()
                if model not in google_exclusions[prefix]
            }
            if not leg_accounts:
                raise OpsError(
                    f"{pid}: 模型 {model} 被所有 Google 账号排除，该腿无可用账号；未修改"
                )
            replacement = {
                "format": "cpa_antigravity",
                "path": GOOGLE_USAGE_PATH,
                "auth_file": management_key,
                "live_readout": True,
                "window_map": copy.deepcopy(window_map),
            }
            if "stale_after_s" in usage:
                replacement["stale_after_s"] = usage["stale_after_s"]
            # 整体替换 usage，旧 webui-password 的 auth/auth_env 不保留 ——
            # 否则新 runtime 会拿旧 WebUI 凭据去串用管理端点。
            spec["usage"] = replacement
            # 网关 schema 要求**同组** provider 共享同一份 accounts；模型排除让
            # 两条 Google 腿的可用账号集合合法地不同，所以每条腿各用一个
            # 「组:模型」命名空间（group 只是本地 affinity/额度读数键，不发给上游）。
            spec["cliproxy"] = {
                "group": f"{GOOGLE_GROUP}:{model}",
                "accounts": dict(leg_accounts),
            }
        if spec != before:
            changed_providers += 1

    settings = raw.get("settings")
    if settings is None:
        settings = {}
        raw["settings"] = settings
    if not isinstance(settings, dict):
        raise OpsError("settings 必须是 mapping；未修改")
    env_files = settings.get("env_files")
    if env_files is None:
        legacy = settings.get("env_file")
        env_files = [] if not legacy else [legacy]
    if not isinstance(env_files, list) or any(
        not isinstance(item, str) or not item for item in env_files
    ):
        raise OpsError("settings.env_files 必须是路径列表；未修改")
    env_files = list(env_files)
    known = {_normalize_path(item) for item in env_files}
    changed_settings = 0
    if _normalize_path(str(client_env)) not in known:
        env_files.append(str(client_env))
        settings["env_files"] = env_files
        changed_settings = 1
    return changed_providers, changed_settings


def _atomic_replace(path: Path, text: str) -> None:
    """同目录临时文件 → GatewayConfig 校验 → os.replace。"""
    parent = path.parent
    tmp_path: Path | None = None
    try:
        parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".cpa-ops-", suffix=".yaml", dir=str(parent))
        tmp_path = Path(tmp)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        _validate_candidate_with_loader(tmp_path)
        os.replace(tmp_path, path)
        tmp_path = None
    except OSError:
        raise OpsError("候选写入失败；原候选未修改") from None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def candidate(
    manifest_path: str | Path,
    candidate_path: str | Path,
    expected_sha: str,
) -> dict:
    """显式 CAS 改写候选；返回值只含新 SHA 与计数。"""
    manifest = load_manifest(manifest_path)
    expected = _expect_sha(expected_sha, "--expected-sha")
    path = Path(candidate_path)

    with candidate_lock(path):
        try:
            data = path.read_bytes()
        except OSError:
            raise OpsError("候选文件不存在或不可读；未修改") from None
        current = _sha256_bytes(data)
        if current != expected:
            raise OpsError(
                f"候选 CAS 冲突：当前 sha256={current}，期望 {expected}；未修改"
            )
        try:
            raw = yaml.safe_load(data.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError):
            raise OpsError("候选不是合法 UTF-8 YAML；未修改") from None
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise OpsError("候选顶层必须是 mapping；未修改")

        changed_providers, changed_settings = _apply_manifest(manifest, raw)
        if changed_providers == 0 and changed_settings == 0:
            return {"sha256": current, "providers": 0, "settings": 0}

        text = yaml.safe_dump(
            raw,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
            width=120,
        )
        new_bytes = text.encode("utf-8")
        if new_bytes == data:
            return {"sha256": current, "providers": 0, "settings": 0}
        _atomic_replace(path, text)
        return {
            "sha256": _sha256_bytes(new_bytes),
            "providers": changed_providers,
            "settings": changed_settings,
        }

# --------------------------------------------------------------------------- serve


def _runtime_helper() -> Path:
    return Path(__file__).resolve().with_name("cpa_runtime.py")


def _checkpoint_output(runtime_root: str | Path, manifest_path: str | Path) -> Path:
    """checkpoint 摘要的固定私有落点，永不与 public manifest 重合。"""
    output = Path(runtime_root).expanduser().resolve() / CHECKPOINT_FILENAME
    if output == Path(manifest_path).expanduser().resolve():
        raise OpsError("checkpoint 的 --output 不得指向 manifest")
    return output


def _run_helper(
    action: str,
    vault_root: Path,
    runtime_root: Path,
    output: Path,
    *,
    manifest_path: Path | None = None,
) -> None:
    """调用 runtime helper 的稳定 CLI；stdout/stderr 一律不回显。

    `checkpoint` 的 `--output` 是摘要 JSON：调用方必须显式给出 manifest 路径，
    且输出只能是 `<runtime_root>/checkpoint.json`，防止摘要覆盖 public manifest。
    """
    manifest_argument: str | None = None
    if action == "checkpoint":
        if manifest_path is None:
            raise OpsError("checkpoint 必须显式区分 manifest 与摘要输出")
        expected = _checkpoint_output(runtime_root, manifest_path)
        if Path(output).expanduser().resolve() != expected:
            raise OpsError("checkpoint 的 --output 必须指向 runtime 私有摘要")
        # helper 需要 public manifest 才能在「仅管理密钥行被 CPA 改写成 bcrypt」
        # 时刷新 config_sha256；必须与私有摘要 --output 并列传递。
        manifest_argument = str(Path(manifest_path).expanduser().resolve())
    helper = _runtime_helper()
    if not helper.is_file():
        raise OpsError("runtime helper 不存在：staging/cpa_runtime.py")
    command = [
        sys.executable,
        str(helper),
        action,
        "--vault-root",
        str(vault_root),
        "--runtime-root",
        str(runtime_root),
        "--output",
        str(output),
    ]
    if manifest_argument is not None:
        command.extend(["--manifest", manifest_argument, "--adopt-new-codex"])
    try:
        proc = subprocess.run(
            command,
            cwd=str(_GATEWAY_ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=HELPER_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise OpsTransientError(f"runtime {action} 超时；systemd 可重试") from None
    except OSError:
        raise OpsTransientError(f"runtime {action} 无法启动；检查资源与权限后重试") from None
    if proc.returncode == 75 or proc.returncode < 0:
        raise OpsTransientError(f"runtime {action} 暂不可用（退出码 {proc.returncode}）；systemd 可重试")
    if proc.returncode != 0:
        raise OpsError(f"runtime {action} 失败（退出码 {proc.returncode}）；检查 runtime auth 与配置后再启动")


def _checkpoint_once(
    manifest_path: Path, vault_root: Path, runtime_root: Path
) -> None:
    """checkpoint 后只接受有摘要且受限的 manifest 更新；固定字段绝不漂移。

    摘要固定写到 `<runtime_root>/checkpoint.json`；缺字段/不可解析视为失败。
    配置合法性由 helper 对 vault 重建配置校验，本层再复核完整配置哈希。
    """
    output = _checkpoint_output(runtime_root, manifest_path)
    try:
        before = manifest_path.read_bytes()
    except OSError:
        raise OpsError("checkpoint 前无法读取 manifest") from None
    _run_helper(
        "checkpoint",
        vault_root,
        runtime_root,
        output,
        manifest_path=manifest_path,
    )
    try:
        after = manifest_path.read_bytes()
    except OSError:
        raise OpsError("checkpoint 后无法读取 manifest") from None
    current = load_manifest(manifest_path)
    if after != before:
        try:
            original = json.loads(before)
            summary = json.loads(output.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise OpsError("checkpoint manifest 变更缺少合法摘要；请检查 helper") from None
        allowed = {"config_sha256", "config_secret_rotated", "config_refreshed_at",
                   "auth_identity_sha256", "codex"}
        changed = {key for key in original.keys() | current.keys()
                   if original.get(key) != current.get(key)}
        if not changed <= allowed or summary.get("manifest_refreshed") is not True:
            raise OpsError("checkpoint 改写了 manifest 的固定字段；请恢复合法 manifest")
        if "auth_identity_sha256" in changed or "codex" in changed:
            if not summary.get("adopted_codex") or summary.get("adopted_google"):
                raise OpsError("checkpoint 身份变更不是 Codex 新登录；请检查新增 auth")
            if "auth_identity_sha256" in changed:
                _expect_sha(current["auth_identity_sha256"], "auth_identity_sha256")
            if "codex" in changed:
                _manifest_codex(current, allow_empty=True)
        _verify_file(current, "config_path", "config_sha256")
    if not output.is_file():
        raise OpsError("checkpoint 摘要未写入 runtime 私有目录")
    try:
        os.chmod(output, 0o600)
    except OSError:
        raise OpsError("无法收紧 checkpoint 摘要权限") from None


def _verify_file(manifest: dict, path_field: str, sha_field: str) -> Path:
    value = manifest.get(path_field)
    sha = _expect_sha(manifest.get(sha_field), f"manifest.{sha_field}")
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise OpsError(f"manifest.{path_field} 必须是绝对路径")
    path = Path(value)
    if not path.is_file():
        raise OpsError(f"manifest.{path_field} 指向的文件不存在")
    if _sha256_file(path) != sha:
        raise OpsError(f"{path_field} 的 sha256 与 manifest 不一致")
    return path


def _verify_manifest(manifest: dict, runtime_root: Path) -> tuple[Path, Path]:
    _manifest_port(manifest)
    if manifest.get("codex_mode") not in {"access_only", "full"}:
        raise OpsError("manifest.codex_mode 取值非法：允许 access_only 或 full")
    if _runtime_dir(manifest) != runtime_root:
        raise OpsError("manifest.runtime_dir 与 --runtime-root 不一致")
    _expect_sha(manifest.get("auth_identity_sha256"), "manifest.auth_identity_sha256")
    _manifest_google(manifest, allow_empty=True)
    _manifest_codex(manifest, allow_empty=True)

    binary = _verify_file(manifest, "binary_path", "binary_sha256")
    config = _verify_file(manifest, "config_path", "config_sha256")
    if not os.access(binary, os.X_OK):
        raise OpsError("manifest.binary_path 不可执行")
    return binary, config


def _private_env(runtime_root: Path) -> dict[str, str]:
    """从零重建最小环境；不继承 PGSTORE/GITSTORE/OBJECTSTORE 等隐式入口。"""
    directories = {
        "HOME": runtime_root / "home",
        "XDG_CONFIG_HOME": runtime_root / "xdg" / "config",
        "XDG_CACHE_HOME": runtime_root / "xdg" / "cache",
        "XDG_DATA_HOME": runtime_root / "xdg" / "data",
        "XDG_STATE_HOME": runtime_root / "xdg" / "state",
        "TMPDIR": runtime_root / "tmp",
    }
    try:
        for directory in directories.values():
            directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise OpsError("无法创建私有 runtime 目录") from None
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}
    env.update({name: str(path) for name, path in directories.items()})
    return env


def _spawn(binary: Path, config: Path, env: dict[str, str]) -> subprocess.Popen:
    try:
        return subprocess.Popen(
            [str(binary), "--config", str(config), "--local-model"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
    except OSError:
        raise OpsError("无法启动 CPA runtime binary") from None


def _signal_owned_child(child: subprocess.Popen, sig: int) -> None:
    """只向本 wrapper 启动的进程组发信号（start_new_session=True）。"""
    try:
        os.killpg(child.pid, sig)
    except (ProcessLookupError, PermissionError):
        with contextlib.suppress(OSError):
            child.kill() if sig == signal.SIGKILL else child.terminate()


def _owned_group_exists(pid: int) -> bool:
    """仅探测本次 start_new_session 的进程组；未知不能冒充回收完成。"""
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        raise OpsError("无法确认受管自有进程组状态；保持停用并检查进程权限") from None
    return True


def _wait_owned_group(child: subprocess.Popen, timeout: float) -> bool:
    started = time.monotonic()
    while True:
        # poll 同时回收组长；组长退出不等于同组后代退出。
        if child.poll() is not None and not _owned_group_exists(child.pid):
            return True
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            return False
        time.sleep(min(0.02, remaining))


def _terminate_child(child: subprocess.Popen, timeout: float) -> None:
    if not math.isfinite(timeout) or timeout < 0:
        raise OpsError("受管进程停止期限必须为有限非负秒数")
    if child.poll() is not None and not _owned_group_exists(child.pid):
        return
    _signal_owned_child(child, signal.SIGTERM)
    if _wait_owned_group(child, timeout):
        return
    _signal_owned_child(child, signal.SIGKILL)
    if not _wait_owned_group(child, 2.0):
        raise OpsError("受管自有进程组回收未完成；保持停用，核对进程后再启动")


def _install_stop_handlers(stop: threading.Event) -> dict[int, object]:
    previous: dict[int, object] = {}

    def handler(_signum, _frame):
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, handler)
        except (ValueError, OSError):
            previous.pop(sig, None)
    return previous


def _restore_handlers(previous: dict[int, object]) -> None:
    for sig, handler in previous.items():
        with contextlib.suppress(ValueError, OSError, TypeError):
            signal.signal(sig, handler)


def serve(
    manifest_path: str | Path,
    vault_root: str | Path,
    runtime_root: str | Path,
    *,
    checkpoint_interval: float = CHECKPOINT_INTERVAL_S,
    terminate_timeout: float = TERMINATE_TIMEOUT_S,
) -> int:
    """独占 runtime：恢复残留快照 → materialize → serve → checkpoint。"""
    with runtime_lock(Path(runtime_root).expanduser(), OpsError):
        return _serve_locked(
            manifest_path, vault_root, runtime_root,
            checkpoint_interval=checkpoint_interval, terminate_timeout=terminate_timeout,
        )


def _serve_locked(manifest_path, vault_root, runtime_root, *,
                  checkpoint_interval, terminate_timeout):
    manifest_path = Path(manifest_path).expanduser().resolve()
    vault = Path(vault_root).expanduser().resolve()
    runtime = Path(runtime_root).expanduser().resolve()
    interval = max(0.01, float(checkpoint_interval))

    # 崩溃后 auth 可能比 vault 更新；绝不能先 materialize 回滚 refresh_token。
    if (runtime / "auth").exists():
        _checkpoint_once(manifest_path, vault, runtime)
    _run_helper("materialize", vault, runtime, manifest_path)
    manifest = load_manifest(manifest_path)
    binary, config = _verify_manifest(manifest, runtime)
    env = _private_env(runtime)

    stop = threading.Event()
    previous = _install_stop_handlers(stop)
    child: subprocess.Popen | None = None
    stopped = False
    returncode: int | None = None
    try:
        child = _spawn(binary, config, env)
        last_checkpoint = time.monotonic()
        while True:
            returncode = child.poll()
            if returncode is not None:
                if _owned_group_exists(child.pid):
                    raise OpsTransientError("CPA 组长退出后仍有同组后代；尝试回收，不计成功")
                break
            if stop.is_set():
                stopped = True
                break
            if time.monotonic() - last_checkpoint >= interval:
                last_checkpoint = time.monotonic()
                # checkpoint 异常与受控停止共用 finally，确保只执行一轮回收。
                _checkpoint_once(manifest_path, vault, runtime)
            stop.wait(min(0.5, interval))
    finally:
        try:
            if child is not None and (child.poll() is None or _owned_group_exists(child.pid)):
                _terminate_child(child, terminate_timeout)
        finally:
            # 启动、轮询或终止异常都不能泄漏 wrapper 的宿主信号处理器。
            _restore_handlers(previous)

    # 正常退出（含 SIGTERM 受控停止）也必须落一次 checkpoint，并再次确认
    # public manifest 没有被摘要覆盖。
    _checkpoint_once(manifest_path, vault, runtime)
    if stopped:
        return 0
    # 子进程的 2 不是 wrapper 的确定性校验失败；非零子退出均允许重试。
    return 0 if returncode in (None, 0) else 1


# --------------------------------------------------------------------------- CLI


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cpa_ops.py", description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    cand = subparsers.add_parser("candidate", help="按显式 CAS 改写候选配置")
    cand.add_argument("--manifest", required=True)
    cand.add_argument("--candidate", required=True)
    cand.add_argument("--expected-sha", required=True)

    srv = subparsers.add_parser("serve", help="受管启动 CPA runtime")
    srv.add_argument("--manifest", required=True)
    srv.add_argument("--vault-root", required=True)
    srv.add_argument("--runtime-root", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "candidate":
            result = candidate(args.manifest, args.candidate, args.expected_sha)
            # 只输出新 SHA 与计数：不打印配置、路径或任何凭据。
            print(f"sha256={result['sha256']}")
            print(f"changed_providers={result['providers']}")
            print(f"changed_settings={result['settings']}")
            return 0
        return serve(args.manifest, args.vault_root, args.runtime_root)
    except ModelConfigError as exc:
        print(f"cpa_ops: {exc.detail}", file=sys.stderr)
        return 2
    except OpsTransientError as exc:
        print(f"cpa_ops: {exc}", file=sys.stderr)
        return 1
    except OpsError as exc:
        print(f"cpa_ops: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
