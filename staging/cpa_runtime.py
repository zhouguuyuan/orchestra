#!/usr/bin/env python3
"""CPA vault -> 私有 runtime 的最小准备/物化/回收点切片。

本模块刻意只做三段（不 serve、不 systemd、不 promote/candidate、不刷新 OAuth）：

  prepare      读旧 Google/Codex 源，用纯转换 helper 生成 auth，随机生成
               client_key/management_key，整体 GPG 加密写入独立 vault。
  materialize  从 vault 派生 0700 私有 runtime（auth/、config.yaml、kv 路径、
               client.env、management.key），并写不含秘密的 public manifest。
  checkpoint   保存 runtime 中已有账号的最新 token 与 bcrypt management secret；
               --adopt-new-codex 在 full 模式下同时校验收编官方新登录的 Codex。
  adopt        停机收编新 auth，与 checkpoint 共用完整快照事务，拒绝运行中竞争。
  handover-codex
               在旧 CPA 单元已停止后，把源目录中的**完整** Codex auth
               （含 refresh_token）一次性写进 runtime 与 vault，并把
               codex_mode 切到 "full"；这是新 runtime 成为 refresh writer
               的唯一入口，本命令不做 OAuth 刷新、不启动任何服务。

安全边界：

  · 复用 toolbox/secret/secretctl.py 的 run_gpg/encrypt_roots/atomic_write，
    但每次调用都显式覆盖该模块的独立 ROOT/VAULT/RECIPIENT，绝不碰总 vault。
  · 没有 SECRETCTL_GPG_RECIPIENT 时，自动创建/复用本工具专用本机 GPG key
    （固定通用 UID、rsa2048/encr、永不过期、不上传）。该 key 只提供“密文被
    单独拷走时不可读”，不抵抗同一 Unix 用户或 root。
  · 令牌只经 stdin 进入 gpg，绝不进入 argv；异常文本不打印令牌或原始路径。
  · 只写指定私有 runtime/指定 output；不删除 runtime，不递归清理未知目录。
  · 明文只允许出现在 0600 的私有 runtime 文件与 0700 目录内。
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import functools
import hashlib
import importlib.util
import json
import math
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STAGING_DIR = REPO_ROOT / "staging"

DEFAULT_VAULT_ROOT = Path(os.environ.get(
    "CPA_VAULT_ROOT", str(Path.home() / ".local/share/agentos-secrets/cliproxyapi")))
VAULT_FILENAME = "root-accounts.json.gpg"
SECRETCTL_PATH = Path(os.environ.get(
    "CPA_SECRETCTL", str(DEFAULT_VAULT_ROOT.parent / "secretctl.py")))
GPG_UID = "CPA Runtime Vault <cpa-runtime-vault@localhost>"

DEFAULT_GOOGLE_SOURCE = Path.home() / ".config" / "antigravity-proxy" / "accounts.json"
DEFAULT_PORT = 18317
LOOPBACK_HOST = "127.0.0.1"
PROXY_URL = "http://127.0.0.1:7890"
# 网关 8000、旧 Node 8080、官方旧 CPA 8317、既有 18010：一律拒绝。
PROTECTED_PORTS = frozenset({8000, 8080, 8317, 18010})
CODEX_MIN_VALIDITY_S = 300
DEFAULT_SOURCE_PORT = 8317
SOURCE_PROBE_TIMEOUT_S = 1.0
CODEX_MODES = ("access_only", "full")
# 官方 v8 兼容的管理面板资产。materialize 每次启动把它投放到
# `<runtime>/static/management.html` —— 这正是官方 CPA 的默认读取路径
# （managementasset.FilePath），因此不需要环境变量。
# 缺失时不阻断 CPA 启动：面板降级为运行时按需拉取（需网络）。
PANEL_ASSET = STAGING_DIR / "panel" / "management.html"
PANEL_FILENAME = "management.html"

SCHEMA_VERSION = 1
_GOOGLE_TYPE = "antigravity"
_CODEX_TYPE = "codex"
_GOOGLE_AUTH_KEYS = (
    "type", "prefix", "refresh_token", "project_id", "proxy_url",
    "disabled", "access_token", "expired", "email", "excluded_models",
)
_BCRYPT_SECRET_RE = re.compile(r"^\$(2[aby])\$\d{2}\$.+$")
_CPA_SERVER_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")

_UNSET = object()
_MISSING = object()


class CpaRuntimeError(RuntimeError):
    """带安全类别与下一步提示的失败；CLI 不打印原始异常文本。"""

    category = "cpa_runtime_error"
    next_step = "检查参数与权限后重试"

    def __init__(self, message="", *, next_step=None):
        super().__init__(message)
        if next_step:
            self.next_step = next_step


class PrepareError(CpaRuntimeError):
    category = "prepare_failed"
    next_step = "确认源文件存在且为旧导出格式；已有 vault 时改用 checkpoint"


class MaterializeError(CpaRuntimeError):
    category = "materialize_failed"
    next_step = "确认 vault 可解密、binary 校验通过、runtime 路径为私有绝对路径"


class CheckpointError(CpaRuntimeError):
    category = "checkpoint_failed"
    next_step = "确认 runtime auth 仅含 vault 拥有的文件，然后重试 checkpoint"


class HandoverError(CpaRuntimeError):
    category = "handover_failed"
    next_step = "先停止旧 CPA 单元并确认源 auth 完整，再重试 handover-codex"


class AdoptError(CpaRuntimeError):
    category = "adopt_failed"
    next_step = "先停 CPA，确认 runtime auth 中是本 vault 该接管的账号，再重试 adopt"


class VaultError(CpaRuntimeError):
    category = "vault_failed"
    next_step = "检查本机 GPG keyring 与专用 recipient 后重试"


# ---------------------------------------------------------------------------
# 显式从本仓库加载 helper（不依赖 venv editable 映射）
# ---------------------------------------------------------------------------
def _load_module_from_path(module_name: str, path: Path):
    path = Path(path).resolve()
    if not path.is_file():
        raise CpaRuntimeError(f"helper missing: {path.name}")
    loaded = sys.modules.get(module_name)
    if loaded is not None and Path(getattr(loaded, "__file__", "")).resolve() == path:
        return loaded
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise CpaRuntimeError(f"helper unloadable: {path.name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _load_repo_helper(name: str):
    return _load_module_from_path(f"cpa_runtime_repo_{name}",
                                  STAGING_DIR / f"{name}.py")


def _load_secretctl():
    return _load_module_from_path("cpa_runtime_secretctl", SECRETCTL_PATH)


# ---------------------------------------------------------------------------
# 专用 GPG key（仅本机、仅加密）
# ---------------------------------------------------------------------------
def _ensure_gpg_key(uid: str) -> bool:
    """查询专用 key；不存在才生成。返回是否新建。"""
    listing = subprocess.run(
        ["gpg", "--batch", "--list-keys", "--with-colons", uid],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        check=False,
    )
    if listing.returncode == 0 and any(
        line.startswith("pub:") for line in listing.stdout.splitlines()
    ):
        return False
    subprocess.run(
        ["gpg", "--batch", "--pinentry-mode", "loopback", "--passphrase", "",
         "--quick-generate-key", uid, "rsa2048", "encr", "never"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
    )
    return True


class Vault:
    """独立加密 vault 封装；复用 secretctl 但每次覆盖其路径全局量。"""

    def __init__(self, root, *, secretctl=None, ensure_key=None,
                 recipient_uid: str = GPG_UID):
        self.root = Path(root)
        self.vault_path = self.root / VAULT_FILENAME
        self.secretctl = secretctl if secretctl is not None else _load_secretctl()
        self._ensure_key = ensure_key or _ensure_gpg_key
        self.recipient_uid = recipient_uid
        self._recipient_ready = False

    def exists(self) -> bool:
        return self.vault_path.is_file()

    def _bind(self) -> dict:
        saved: dict = {}
        for attr, value in (("ROOT", self.root), ("VAULT", self.vault_path),
                            ("RECIPIENT", self.recipient_uid)):
            saved[attr] = getattr(self.secretctl, attr, _MISSING)
            setattr(self.secretctl, attr, value)
        return saved

    def _restore(self, saved: dict) -> None:
        for attr, value in saved.items():
            if value is _MISSING:
                try:
                    delattr(self.secretctl, attr)
                except AttributeError:
                    pass
            else:
                setattr(self.secretctl, attr, value)

    def _recipient(self) -> None:
        if self._recipient_ready:
            return
        try:
            self._ensure_key(self.recipient_uid)
        except (OSError, subprocess.SubprocessError):
            raise VaultError("local gpg key unavailable",
                             next_step="确认 gpg 可用且可创建仅加密本机 key") from None
        self._recipient_ready = True

    def encrypt(self, data: dict) -> None:
        self._recipient()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        saved = self._bind()
        try:
            self.secretctl.encrypt_roots(data)
        except CpaRuntimeError:
            raise
        except Exception:
            raise VaultError("vault encrypt failed",
                             next_step="检查本机 GPG keyring 与磁盘权限；vault 未改动") from None
        finally:
            self._restore(saved)
        os.chmod(self.vault_path, 0o600)

    def decrypt(self) -> dict:
        saved = self._bind()
        try:
            payload = self.secretctl.decrypt_roots()
        except CpaRuntimeError:
            raise
        except Exception:
            raise VaultError("vault decrypt failed",
                             next_step="确认本机 GPG keyring 含专用私钥；vault 未改动") from None
        finally:
            self._restore(saved)
        if not isinstance(payload, dict):
            raise VaultError("vault payload invalid")
        return payload


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------
def _require_vault(*, vault, vault_root, error_type):
    if vault is not None:
        return vault
    if vault_root is None:
        raise error_type("vault root required")
    return Vault(vault_root)


def _default_runtime_root() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR")
    if base:
        return Path(base) / "cpa-v8"
    return Path(f"/run/user/{os.getuid()}") / "cpa-v8"


def _now_ts(now) -> float:
    if now is None:
        return time.time()
    if isinstance(now, bool) or not isinstance(now, (int, float)):
        raise CpaRuntimeError("now must be a number")
    return float(now)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _json_bytes(data) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _read_json(path: Path, error_type=PrepareError):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        raise error_type("json source unreadable",
                         next_step="确认源是完整 JSON 文件后重试") from None


def _read_auth_json(path, error_type):
    """文件描述符级拒绝 symlink/FIFO，避免目录检查和读取之间被替换。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise error_type("non-regular runtime auth")
            return json.load(handle)
    except (OSError, ValueError, UnicodeDecodeError):
        raise error_type("runtime auth unreadable",
                         next_step="确认官方写出的 auth 是完整普通 JSON 文件后重试") from None


def _atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path = Path(path)
    parent = path.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".cpa-", dir=str(parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def _ensure_private_dir(path: Path) -> Path:
    path = Path(path)
    if path.is_symlink():
        raise CpaRuntimeError("private path is a symlink")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.is_dir():
        raise CpaRuntimeError("private path is not a directory")
    os.chmod(path, 0o700)
    return path


def _validate_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int):
        raise MaterializeError("port must be an integer")
    if not 1 <= port <= 65535:
        raise MaterializeError("port out of range")
    if port in PROTECTED_PORTS:
        raise MaterializeError(
            "port is protected",
            next_step=f"避开受保护端口 {sorted(PROTECTED_PORTS)}，使用默认 18317",
        )
    return port


def _expiry_sort_key(value) -> float:
    if isinstance(value, bool):
        return float("-inf")
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return float("-inf")
    text = value.strip()
    if text[-1] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return float("-inf")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _validate_vault(payload: dict, error_type) -> None:
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise error_type("vault schema unsupported")
    if payload.get("kind") != "cpa_runtime_vault":
        raise error_type("vault kind unsupported")
    for key in ("client_key", "management_key"):
        value = payload.get(key)
        if not isinstance(value, str) or not value:
            raise error_type("vault key missing")
    auth_files = payload.get("auth_files")
    if not isinstance(auth_files, dict) or not auth_files:
        raise error_type("vault has no auth files")
    for name, item in auth_files.items():
        if not isinstance(name, str) or not name or "/" in name or name in {".", ".."}:
            raise error_type("vault auth filename invalid")
        if not isinstance(item, dict):
            raise error_type("vault auth payload invalid")


def _reject_unknown_entries(directory: Path, allowed: set[str], error_type) -> None:
    """只把未知的 ``*.json`` 当作多出来的凭据拒绝。

    官方 v8 会在 auth/ 下创建 ``logs/`` 等非 JSON 目录/文件；这些不携带凭据，
    materialize 与 checkpoint 共用本判据时一律忽略。vault 拥有的文件仍必须是
    普通文件（符号链接/目录照旧拒绝）。
    """
    for entry in sorted(directory.iterdir(), key=lambda item: item.name):
        if entry.name in allowed:
            if entry.is_symlink() or not entry.is_file():
                raise error_type("non-regular runtime entry")
            continue
        if entry.name.endswith(".json"):
            raise error_type("unknown runtime entry",
                             next_step="先人工移走 runtime auth 中不属于本 vault 的 JSON 凭据")


@contextlib.contextmanager
def runtime_lock(runtime, error_type=AdoptError):
    """serve 持有整个生命周期；离线 adopt 以同一把非阻塞锁拒绝竞争。"""
    root = Path(runtime)
    if root.is_symlink():
        raise error_type("runtime root is a symlink")
    root = _ensure_private_dir(root)
    fd = os.open(root / ".serve.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise error_type("runtime is serving；正常登录会自动持久化，离线操作请先停服务") from None
        yield
    finally:
        os.close(fd)


def _vault_transaction(function):
    """序列化 vault 的 read/validate/encrypt，避免两个快照相互覆盖。"""
    @functools.wraps(function)
    def locked(*args, **kwargs):
        vault = kwargs.get("vault")
        root = Path(vault.vault_path).parent if vault is not None else Path(
            kwargs.get("vault_root") or DEFAULT_VAULT_ROOT)
        _ensure_private_dir(root)
        fd = os.open(root / ".transaction.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            return function(*args, **kwargs)
        finally:
            os.close(fd)
    return locked


def _codex_filename_for_identity(identity: str) -> str:
    """prepare 与 handover 共用的 Codex 文件名派生，保证两边身份口径一致。"""
    digest = hashlib.sha256(identity.casefold().encode("utf-8")).hexdigest()
    return "c-" + digest[:16] + ".json"


def _codex_prefix_for_filename(filename: str) -> str:
    """从 Codex auth 文件名派生稳定、唯一且不暴露邮箱的 opaque prefix。"""
    digest = hashlib.sha256(filename.encode("utf-8")).hexdigest()
    return "c-" + digest[:16]


def _codex_identity(raw: dict):
    """按 prepare 的同一优先级取 Codex 身份：account_id 优先于 email。"""
    for key in ("account_id", "email"):
        if key not in raw:
            continue
        value = raw[key]
        if not isinstance(value, str):
            return None
        if not value.strip():
            continue
        return value.strip()
    return None


def _validate_codex_full_auth(raw, *, now_ts: float = 0.0,
                              require_fresh: bool = False,
                              require_identity: bool = True) -> dict:
    """校验完整 Codex auth；返回整份 auth 副本，绝不主动改写 refresh_token。"""
    if not isinstance(raw, dict) or raw.get("type") != _CODEX_TYPE:
        raise ValueError("codex auth type invalid")
    for key in ("access_token", "refresh_token"):
        value = raw.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"codex auth field invalid: {key}")
    if "expired" not in raw:
        raise ValueError("codex auth expiry missing")
    expiry = _expiry_sort_key(raw.get("expired"))
    if not math.isfinite(expiry):
        raise ValueError("codex auth expiry unparseable")
    if require_fresh and expiry <= now_ts:
        raise ValueError("codex auth already expired")
    if require_identity and _codex_identity(raw) is None:
        raise ValueError("codex auth identity missing")
    return dict(raw)


# ---------------------------------------------------------------------------
# prepare
# ---------------------------------------------------------------------------
def _collect_codex(source_dir, auth_module, now_ts: float) -> dict[str, dict]:
    directory = Path(source_dir)
    if not directory.is_dir():
        raise PrepareError("codex source directory missing",
                           next_step="传入包含平面 OAuth JSON 的 Codex 源目录")
    best: dict[str, tuple[float, dict]] = {}
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.suffix != ".json":
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(raw, dict) or raw.get("type") != _CODEX_TYPE:
            continue
        try:
            snapshot = auth_module.codex_access_snapshot(
                raw, now=now_ts, minimum_validity_s=CODEX_MIN_VALIDITY_S,
            )
        except ValueError:
            continue
        if any(key in snapshot for key in ("refresh_token", "refreshToken")):
            raise PrepareError("codex snapshot carried a renewal source")
        identity = str(snapshot.get("account_id") or snapshot.get("email")
                       or path.stem).casefold()
        expiry = _expiry_sort_key(snapshot.get("expired"))
        if identity not in best or expiry > best[identity][0]:
            best[identity] = (expiry, snapshot)
    files: dict[str, dict] = {}
    for identity in sorted(best):
        files[_codex_filename_for_identity(identity)] = best[identity][1]
    return files


@_vault_transaction
def prepare(*, vault_root=None, google_source=_UNSET, codex_source_dir=None,
            now=None, vault=None, auth_module=None) -> dict:
    vault = _require_vault(vault=vault, vault_root=vault_root,
                           error_type=PrepareError)
    if vault.exists():
        raise PrepareError(
            "vault already exists",
            next_step="已有 vault 绝不用旧源覆盖；请用 checkpoint 更新 token",
        )

    now_ts = _now_ts(now)
    auth_module = auth_module or _load_repo_helper("cpa_auth")

    google_files: dict[str, dict] = {}
    google_accounts: dict[str, str] = {}
    explicit_google = google_source is not _UNSET
    if not explicit_google:
        google_source = DEFAULT_GOOGLE_SOURCE
    if google_source is not None:
        google_path = Path(google_source)
        if google_path.is_file():
            bundle = auth_module.convert_google_accounts(
                _read_json(google_path), proxy_url=PROXY_URL,
            )
            google_files = dict(bundle.auth_files)
            google_accounts = dict(bundle.accounts)
        elif explicit_google:
            raise PrepareError("google source missing",
                               next_step="确认 --google-source 指向旧 accounts.json")
        # 默认路径不存在且显式给了 Codex 源时，允许只做 Codex 切片。

    codex_files: dict[str, dict] = {}
    if codex_source_dir is not None:
        codex_files = _collect_codex(codex_source_dir, auth_module, now_ts)

    if not google_files and not codex_files:
        raise PrepareError("no usable accounts",
                           next_step="提供有效的 Google 源或含有效 access-only 的 Codex 源")
    if set(google_files) & set(codex_files):
        raise PrepareError("auth filename collision")

    payload = {
        "schema_version": SCHEMA_VERSION,
        "kind": "cpa_runtime_vault",
        "client_key": "sk-cpa-" + secrets.token_urlsafe(32),
        "management_key": secrets.token_urlsafe(48),
        "management_secret_hash": None,
        "google_group": "google",
        "google_accounts": google_accounts,
        "codex_mode": "access_only",
        "auth_files": {**google_files, **codex_files},
        "created_at": _iso(now_ts),
    }
    vault.encrypt(payload)
    return {
        "vault_path": str(vault.vault_path),
        "google_accounts": len(google_accounts),
        "codex_accounts": len(codex_files),
    }


# ---------------------------------------------------------------------------
# materialize
# ---------------------------------------------------------------------------
def build_runtime_config(*, port: int, auth_dir: Path, kv_path: Path,
                         client_key: str, management_secret: str) -> str:
    """生成真实 v8 runtime 配置；不复用 mock-only builder，不触碰真 token。"""
    _validate_port(port)
    if not Path(auth_dir).is_absolute() or not Path(kv_path).is_absolute():
        raise MaterializeError("private paths must be absolute")
    if not client_key:
        raise MaterializeError("client key missing")
    if not management_secret:
        raise MaterializeError("management secret missing")
    return f"""# 由 staging/cpa_runtime.py 生成；仅用于本机私有 runtime。
# 不包含 mock 上游，也不接受手工替换后回写为公共 manifest。
config-version: 8
models:
  catalog: ""
  codex-catalog: ""
  devin-catalog: ""
server:
  host: "{LOOPBACK_HOST}"
  port: {port}
  response-compression:
    enabled: false
  discovery:
    enabled: false
  kv-store:
    disabled: false
    path: {json.dumps(str(kv_path))}
management:
  allow-remote: false
  secret-key: {json.dumps(management_secret)}
  # 本机管理面板：允许（仅 loopback，allow-remote 仍为 false）；自动更新保持关闭。
  disable-control-panel: false
  disable-auto-update-panel: true
access:
  api-keys:
    - {json.dumps(client_key)}
routing:
  strategy: "round-robin"
  force-model-prefix: true
  retry:
    request-retry: 0
    max-retry-credentials: 0
    max-retry-interval: 0
  cooldown:
    disable-cooling: true
oauth:
  auth-dir: {json.dumps(str(auth_dir))}
requests:
  proxy-url: {json.dumps(PROXY_URL)}
observability:
  logs:
    debug: false
    logging-to-file: false
    request-log: false
  usage:
    usage-statistics-enabled: false
  pprof:
    enable: false
plugins:
  enabled: false
"""


def _google_eligibility(
    auth_files: dict[str, dict],
    google_accounts: dict[str, str],
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """按 vault auth 的 ``disabled`` / ``excluded_models`` 派生 manifest 资格。

    * ``accounts`` 只含 **enabled** 账号（prefix → filename）；被禁用账号的
      auth 文件仍保留在 vault/runtime 中（checkpoint 需要继续刷新它），只是
      不再被 public manifest 引用。
    * ``model_exclusions`` 与 ``accounts`` 同键，值为该账号明确排除的模型
      列表；没有排除时是空列表。manifest 是唯一事实来源，网关不猜资格。

    两边都是确定性的：同一 vault 重复 materialize 得到同一映射。
    """
    if not isinstance(google_accounts, dict):
        raise MaterializeError("vault google accounts invalid")
    accounts: dict[str, str] = {}
    exclusions: dict[str, list[str]] = {}
    for prefix, filename in google_accounts.items():
        if not isinstance(prefix, str) or not prefix:
            raise MaterializeError("vault google account prefix invalid")
        if not isinstance(filename, str) or not filename:
            raise MaterializeError("vault google account filename invalid")
        item = auth_files.get(filename)
        if not isinstance(item, dict) or item.get("type") != _GOOGLE_TYPE:
            raise MaterializeError(
                "vault google account auth missing",
                next_step="用 checkpoint 重建 vault 后重试；manifest 未写入",
            )
        if item.get("prefix") != prefix:
            raise MaterializeError("vault google account prefix mismatch")
        disabled = item.get("disabled", False)
        if not isinstance(disabled, bool):
            raise MaterializeError("vault google account disabled flag invalid")
        if disabled:
            continue
        excluded = item.get("excluded_models", [])
        if not isinstance(excluded, list) or any(
            not isinstance(model, str) or not model for model in excluded
        ):
            raise MaterializeError("vault google account excluded_models invalid")
        accounts[prefix] = filename
        exclusions[prefix] = list(excluded)
    return accounts, exclusions


def _codex_eligibility(
    auth_files: dict[str, dict],
    *,
    forbidden_prefixes: set[str] | frozenset[str] = frozenset(),
    error_type=MaterializeError,
) -> dict[str, str]:
    """从 vault auth 派生 enabled Codex 的 ``prefix -> filename`` 映射。

    * 只包含 enabled Codex 账号（``disabled`` 不为 True）；被禁用账号仍保留
      在 vault 与 runtime/auth 中供 checkpoint 刷新，只是不再进入 public manifest。
    * prefix 由文件名确定性派生（``c-<sha256(filename)[:16]>``），不暴露邮箱或
      account_id，且保证在同一 runtime 内全局唯一。
    """
    accounts: dict[str, str] = {}
    for name in sorted(auth_files):
        item = auth_files[name]
        if not isinstance(item, dict) or item.get("type") != _CODEX_TYPE:
            continue
        disabled = item.get("disabled", False)
        if not isinstance(disabled, bool):
            raise error_type("vault codex account disabled flag invalid")
        if disabled:
            continue
        prefix = _codex_prefix_for_filename(name)
        if prefix in accounts or prefix in forbidden_prefixes:
            raise error_type(
                "codex account prefix collision",
                next_step="检查 vault auth 文件名与既有 prefix；manifest 未写入",
            )
        accounts[prefix] = name
    return accounts


def _auth_identity_sha256(auth_files: dict[str, dict],
                          google_accounts: dict[str, str],
                          codex_accounts: dict[str, str] | None = None) -> str:
    """身份摘要只覆盖 **enabled** Google 文件名与 **enabled** Codex 文件名。

    输入必须已经过 ``_google_eligibility`` 与 ``_codex_eligibility`` 过滤；
    这样摘要与 manifest 实际声明的身份集合一一对应，同一 vault 可复现，且不把
    disabled 账号算进去。
    """
    identifiers = set(google_accounts.values())
    if codex_accounts is not None:
        identifiers.update(codex_accounts.values())
    else:
        identifiers.update(
            name for name, item in auth_files.items()
            if isinstance(item, dict)
            and item.get("type") == _CODEX_TYPE
            and not item.get("disabled", False)
        )
    joined = "\n".join(sorted(identifiers))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def _client_key_env_name() -> str:
    """从同目录 cpa_ops 派生 client.env 变量名；导入失败绝不回退旧字面量。"""
    try:
        ops = _load_repo_helper("cpa_ops")
        name = getattr(ops, "CPA_CLIENT_KEY_ENV", None)
    except Exception:
        raise MaterializeError(
            "cpa_ops client key env unavailable",
            next_step="确认 staging/cpa_ops.py 可导入且提供 CPA_CLIENT_KEY_ENV；不要回退旧变量名",
        ) from None
    if not isinstance(name, str) or not name.isidentifier():
        raise MaterializeError(
            "cpa_ops client key env invalid",
            next_step="修正 staging/cpa_ops.py 的 CPA_CLIENT_KEY_ENV 后重试",
        )
    return name


@_vault_transaction
def materialize(*, vault_root=None, runtime_root=None, output,
                port: int = DEFAULT_PORT, binary_path=None, vault=None,
                cliproxy_module=None, binary_verifier=None,
                now=None) -> dict:
    if output is None:
        raise MaterializeError("output required",
                               next_step="用 --output 指定 public manifest 路径")
    vault = _require_vault(vault=vault, vault_root=vault_root,
                           error_type=MaterializeError)
    if not vault.exists():
        raise MaterializeError("vault missing",
                               next_step="先运行 prepare 生成 vault")
    payload = vault.decrypt()
    _validate_vault(payload, MaterializeError)
    codex_mode = payload.get("codex_mode", "access_only")
    if codex_mode not in CODEX_MODES:
        raise MaterializeError("vault codex mode unsupported")
    _validate_port(port)
    routing_mode = os.environ.get("CPA_CODEX_ACCOUNT_ROUTING", "1")
    if routing_mode not in {"0", "1"}:
        raise MaterializeError("CPA_CODEX_ACCOUNT_ROUTING must be 0 or 1")
    account_routing = routing_mode == "1"

    # 账号资格必须在任何 runtime/manifest 写入之前定稿；disabled 与模型排除
    # 只从这里进入 public manifest，下游（candidate/gate）不自行猜测。
    raw_google_accounts = payload.get("google_accounts") or {}
    google_accounts, google_exclusions = _google_eligibility(
        payload["auth_files"], raw_google_accounts,
    )
    codex_accounts = _codex_eligibility(
        payload["auth_files"],
        forbidden_prefixes=set(raw_google_accounts),
        error_type=MaterializeError,
    )

    cliproxy = cliproxy_module or _load_repo_helper("cliproxyapi")
    binary = Path(binary_path) if binary_path else Path(cliproxy.DEFAULT_BINARY)
    verifier = binary_verifier or cliproxy.verify_binary
    try:
        binary_sha = verifier(binary)
    except Exception:
        raise MaterializeError(
            "binary verification failed",
            next_step="确认固定 v8.0.57 binary 存在且 SHA256 匹配",
        ) from None
    if not isinstance(binary_sha, str) or len(binary_sha) != 64:
        raise MaterializeError("binary verifier returned invalid digest")

    runtime = Path(runtime_root) if runtime_root else _default_runtime_root()
    if not runtime.is_absolute():
        raise MaterializeError("runtime root must be absolute")
    _ensure_private_dir(runtime)
    auth_dir = _ensure_private_dir(runtime / "auth")

    auth_files = payload["auth_files"]
    for item in auth_files.values():
        if item.get("type") != _CODEX_TYPE:
            continue
        if codex_mode == "full":
            try:
                _validate_codex_full_auth(item, require_identity=False)
            except ValueError:
                raise MaterializeError(
                    "codex full auth invalid",
                    next_step="确认 handover-codex 已写入完整 Codex auth 后重试",
                ) from None
        elif any(key in item for key in ("refresh_token", "refreshToken")):
            raise MaterializeError("codex auth carried a renewal source")
    _reject_unknown_entries(auth_dir, set(auth_files), MaterializeError)
    for name in sorted(auth_files):
        runtime_item = auth_files[name]
        if account_routing and isinstance(runtime_item, dict) and runtime_item.get("type") == _CODEX_TYPE:
            # prefix 是派生的 runtime 路由 metadata，只在投放 runtime auth 时注入，
            # 不作为 OAuth credential 写回 vault。
            runtime_item = {
                **runtime_item,
                "prefix": _codex_prefix_for_filename(name),
            }
        _atomic_write(auth_dir / name, _json_bytes(runtime_item), 0o600)

    management_key = payload["management_key"]
    management_secret = payload.get("management_secret_hash") or management_key
    _atomic_write(runtime / "management.key",
                  (management_key + "\n").encode("utf-8"), 0o600)
    client_key_env = _client_key_env_name()
    _atomic_write(
        runtime / "client.env",
        (f"{client_key_env}={payload['client_key']}\n"
         f"CPA_RUNTIME_DIR={runtime}\n").encode("utf-8"),
        0o600,
    )

    kv_path = runtime / "kv.db"
    config_bytes = build_runtime_config(
        port=port, auth_dir=auth_dir, kv_path=kv_path,
        client_key=payload["client_key"],
        management_secret=management_secret,
    ).encode("utf-8")
    config_path = runtime / "config.yaml"
    _atomic_write(config_path, config_bytes, 0o600)

    # 面板资源单独投放：config_sha256 只覆盖 config.yaml，因此这里不改变
    # manifest；runtime 在 tmpfs 上，每次 serve 都会重新 materialize，不能
    # 依赖上一次的拷贝。
    if PANEL_ASSET.is_file():
        static_dir = _ensure_private_dir(runtime / "static")
        _atomic_write(static_dir / PANEL_FILENAME, PANEL_ASSET.read_bytes(), 0o600)

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "binary_path": str(binary),
        "binary_sha256": binary_sha,
        "runtime_dir": str(runtime),
        "config_path": str(config_path),
        "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
        "port": port,
        "google": {
            "group": "google",
            "accounts": dict(google_accounts),
            "model_exclusions": {
                prefix: list(models) for prefix, models in google_exclusions.items()
            },
        },
        "codex": {
            "accounts": dict(codex_accounts),
        },
        "codex_mode": codex_mode,
        "auth_identity_sha256": _auth_identity_sha256(
            auth_files, google_accounts, codex_accounts,
        ),
        "created_at": _iso(_now_ts(now)),
    }
    if not account_routing:
        # 回退旧网关时必须同时恢复 unprefixed Codex；仍由原 CPA 独占刷新。
        manifest.pop("codex", None)
    _atomic_write(Path(output), _json_bytes(manifest), 0o600)
    return manifest


# ---------------------------------------------------------------------------
# checkpoint
# ---------------------------------------------------------------------------
def _matches_bcrypt_secret(value) -> bool:
    return isinstance(value, str) and _BCRYPT_SECRET_RE.match(value) is not None


def _parse_yaml_mapping(text: str, error_type, *, what: str = "runtime config") -> dict:
    """严格解析 YAML mapping；解析失败一律按 checkpoint 错误失败关闭。"""
    try:
        import yaml
    except ImportError:
        raise error_type(f"{what} yaml parser unavailable",
                         next_step="在网关 venv 中运行 checkpoint；未改动") from None
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        raise error_type(f"{what} unparsable",
                         next_step="恢复 runtime config 或重新 materialize；未改动") from None
    if not isinstance(document, dict):
        raise error_type(f"{what} invalid",
                         next_step="恢复 runtime config 或重新 materialize；未改动")
    return document


def _config_secret(document: dict):
    management = document.get("management")
    if not isinstance(management, dict):
        return None
    secret = management.get("secret-key")
    return secret if isinstance(secret, str) and secret else None


def _config_except_secret(document: dict):
    if _config_secret(document) is None:
        return None
    clone = copy.deepcopy(document)
    del clone["management"]["secret-key"]
    return clone


def _matches_checkpoint_config(actual: dict, expected: dict) -> bool:
    """允许 CPA 写入实例 ID 及两个布尔日志开关，保留其余配置校验。"""
    actual_rest = _config_except_secret(actual)
    expected_rest = _config_except_secret(expected)
    if actual_rest is None or expected_rest is None:
        return False
    # CPA v8.1.27 persists its generated server UUID on startup.
    actual_server = actual_rest.get("server")
    expected_server = expected_rest.get("server")
    if isinstance(actual_server, dict) and isinstance(expected_server, dict) and "server-id" not in expected_server:
        server_id = actual_server.get("server-id")
        if isinstance(server_id, str) and _CPA_SERVER_ID_RE.fullmatch(server_id):
            del actual_server["server-id"]
    # Gemini 退役后，旧进程仍持有上一版生成器的精确身份规则。
    # 仅允许这一已知规则留到下一次 materialize；不写运行配置，也不恢复 Gemini 路由。
    # 其他 payload、更改规则或同时更改端口/认证等仍须拒绝，避免放宽完整性边界。
    actual_requests = actual_rest.get("requests")
    expected_requests = expected_rest.get("requests")
    if isinstance(actual_requests, dict) and isinstance(expected_requests, dict):
        if "payload" in actual_requests and "payload" not in expected_requests:
            old_identity = "You are a Claude agent, built on Anthropic's Claude Agent SDK."
            retired_payload = {"override": [{
                "models": [{"name": "gemini-3.8-flash-high", "protocol": "antigravity",
                            "from-protocol": "claude"}],
                "params": {
                    f"systemInstruction.parts.#(text=={json.dumps(old_identity)})#.text":
                        "You are an AI agent, built on Anthropic's Claude Agent SDK."
                },
            }]}
            if actual_requests["payload"] == retired_payload:
                del actual_requests["payload"]
    for document in (actual_rest, expected_rest):
        try:
            logs = document["observability"]["logs"]
        except (KeyError, TypeError):
            return False
        if not isinstance(logs, dict):
            return False
        for key in ("debug", "logging-to-file"):
            if type(logs.get(key)) is not bool:
                return False
            logs[key] = False
    return actual_rest == expected_rest


def _manifest_port(manifest: dict, error_type) -> int:
    value = manifest.get("port")
    if isinstance(value, bool) or not isinstance(value, int) \
            or not 1 <= value <= 65535:
        raise error_type("manifest port invalid",
                         next_step="用 materialize 重新生成 manifest；未改动")
    return value


def _bind_manifest(manifest: dict, *, runtime: Path, config_path: Path,
                   error_type) -> None:
    runtime_dir = manifest.get("runtime_dir")
    if not isinstance(runtime_dir, str) or Path(runtime_dir) != runtime:
        raise error_type("manifest runtime mismatch",
                         next_step="--manifest 必须指向该 runtime 的 public manifest；未改动")
    manifest_config = manifest.get("config_path")
    if not isinstance(manifest_config, str) or Path(manifest_config) != config_path:
        raise error_type("manifest config path mismatch",
                         next_step="--manifest 的 config_path 必须指向该 runtime/config.yaml；未改动")


def _build_expected_config(*, port: int, auth_dir: Path, kv_path: Path,
                           client_key: str, secret: str,
                           error_type) -> str:
    try:
        return build_runtime_config(
            port=port, auth_dir=auth_dir, kv_path=kv_path,
            client_key=client_key, management_secret=secret,
        )
    except MaterializeError:
        raise error_type("runtime config parameters invalid",
                         next_step="确认 manifest 端口与 runtime 路径合法；未改动") from None


def _strip_and_validate_codex_prefix(raw: dict, filename: str, *, error_type) -> dict:
    """校验并剥离 runtime Codex auth 上的派生 ``prefix``，避免把路由标签存进 vault。

    * 若 runtime JSON 带有 ``prefix``，必须是非空字符串且严格等于该文件名的派生值
      （``c-<sha256(filename)[:16]>``），否则按 ``error_type`` 失败关闭。
    * 若已有 refresh-writer 或旧 runtime 未写出 ``prefix``，保留兼容并继续处理。
    * ``prefix`` 是派生 runtime metadata，不属于 OAuth credential；剥离后不进入 vault。
    """
    cleaned = dict(raw)
    if "prefix" in cleaned:
        observed = cleaned.pop("prefix")
        expected = _codex_prefix_for_filename(filename)
        if not isinstance(observed, str) or observed != expected:
            raise error_type(
                "codex auth prefix mismatch",
                next_step="确认 runtime auth 来自本 vault 的同一账号；未改动",
            )
    return cleaned


def _sanitize_google_auth(raw: dict) -> dict:
    if raw.get("type") != _GOOGLE_TYPE:
        raise CheckpointError("google auth type invalid")
    result = {key: raw[key] for key in _GOOGLE_AUTH_KEYS if key in raw}
    for key in ("type", "prefix", "refresh_token"):
        value = result.get(key)
        if not isinstance(value, str) or not value:
            raise CheckpointError(f"google auth field invalid: {key}")
    return result


@_vault_transaction
def checkpoint(*, vault_root=None, runtime_root=None, output=None,
               vault=None, auth_module=None, now=None, manifest=None,
               adopt_new=False, _adopt_google=False, _require_new=False) -> dict:
    vault = _require_vault(vault=vault, vault_root=vault_root,
                           error_type=CheckpointError)
    if not vault.exists():
        raise CheckpointError("vault missing",
                              next_step="先运行 prepare 生成 vault")
    payload = vault.decrypt()
    _validate_vault(payload, CheckpointError)
    codex_mode = payload.get("codex_mode", "access_only")
    if codex_mode not in CODEX_MODES:
        raise CheckpointError("vault codex mode unsupported")

    runtime = Path(runtime_root) if runtime_root else _default_runtime_root()
    if not runtime.is_absolute():
        raise CheckpointError("runtime root must be absolute")
    auth_dir = runtime / "auth"
    if auth_dir.is_symlink() or not auth_dir.is_dir():
        raise CheckpointError("runtime auth directory missing",
                              next_step="先运行 materialize 并让官方 CPA 启动刷新 token")

    owned = set(payload["auth_files"])
    now_ts = _now_ts(now)
    adopted, adopted_google = ({}, {})
    if adopt_new:
        try:
            adopted, adopted_google = _collect_new_auth(
                payload, auth_dir, now_ts, allow_google=_adopt_google,
            )
        except AdoptError as exc:
            raise CheckpointError(str(exc), next_step=exc.next_step) from None
    else:
        _reject_unknown_entries(auth_dir, owned, CheckpointError)
    # 收编扫描只取一次目录快照；扫描后新落盘的登录留给下一轮，不能误判为未知。
    if _require_new and not adopted:
        raise CheckpointError("no new runtime auth to adopt")

    auth_module = auth_module or _load_repo_helper("cpa_auth")
    updated: dict[str, dict] = dict(adopted)
    for name in sorted(owned):
        path = auth_dir / name
        if not path.is_file():
            raise CheckpointError("owned auth file missing",
                                  next_step="不要删除 runtime 中 vault 拥有的 auth 文件")
        raw = _read_auth_json(path, CheckpointError)
        if not isinstance(raw, dict):
            raise CheckpointError("runtime auth payload invalid")
        expected_auth = payload["auth_files"][name]
        if raw.get("type") != expected_auth.get("type"):
            raise CheckpointError("owned auth type changed")
        if raw.get("type") == _CODEX_TYPE:
            expected_identity = _codex_identity(expected_auth)
            if expected_identity and _codex_identity(raw) != expected_identity:
                raise CheckpointError("owned codex identity changed")
        if raw.get("type") == _GOOGLE_TYPE:
            expected_prefix = expected_auth.get("prefix")
            if "prefix" not in raw and expected_prefix:
                raw = {**raw, "prefix": expected_prefix}
            sanitized = _sanitize_google_auth(raw)
            if expected_prefix and sanitized.get("prefix") != expected_prefix:
                raise CheckpointError(
                    "google auth prefix changed",
                    next_step="确认 runtime auth 来自本 vault 的同一账号",
                )
            updated[name] = sanitized
        elif raw.get("type") == _CODEX_TYPE:
            cleaned = _strip_and_validate_codex_prefix(
                raw, name, error_type=CheckpointError,
            )
            disabled = cleaned.get("disabled", False)
            if not isinstance(disabled, bool):
                raise CheckpointError("codex auth disabled flag invalid")
            if codex_mode == "full":
                try:
                    updated[name] = _validate_codex_full_auth(
                        cleaned, require_identity=False,
                    )
                except ValueError:
                    raise CheckpointError(
                        "codex full auth invalid",
                        next_step="确认官方 runtime 写出的 Codex auth 含 access/refresh/expired 后重试",
                    ) from None
            else:
                try:
                    snapshot = auth_module.codex_access_snapshot(
                        cleaned, now=now_ts, minimum_validity_s=0,
                    )
                except ValueError:
                    raise CheckpointError(
                        "codex access snapshot invalid",
                        next_step="等待官方刷新出仍有效的 access-only 快照后重试",
                    ) from None
                if "disabled" in cleaned:
                    snapshot["disabled"] = disabled
                updated[name] = snapshot
        else:
            raise CheckpointError("runtime auth type unknown")

    management_hash = payload.get("management_secret_hash")
    config_path = runtime / "config.yaml"
    manifest_path = Path(manifest) if manifest is not None else None
    manifest_doc = None
    manifest_updated = None
    config_secret_rotated = False
    if manifest_path is not None:
        manifest_doc = _read_json(manifest_path, CheckpointError)
        if not isinstance(manifest_doc, dict):
            raise CheckpointError(
                "manifest invalid",
                next_step="--manifest 必须是 materialize 生成的 JSON object；未改动",
            )
        _bind_manifest(manifest_doc, runtime=runtime, config_path=config_path,
                       error_type=CheckpointError)
    if config_path.is_symlink():
        raise CheckpointError(
            "runtime config is a symlink",
            next_step="把 config.yaml 恢复为私有普通文件；未改动",
        )
    if config_path.is_file():
        try:
            config_bytes = config_path.read_bytes()
            config_text = config_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            raise CheckpointError(
                "runtime config unreadable",
                next_step="恢复 runtime/config.yaml 的私有 0600 普通文件；未改动",
            ) from None
        actual_doc = _parse_yaml_mapping(config_text, CheckpointError)
        port = (_manifest_port(manifest_doc, CheckpointError)
                if manifest_doc is not None else DEFAULT_PORT)
        auth_config_dir = runtime / "auth"
        kv_path = runtime / "kv.db"
        effective_secret = (management_hash if isinstance(management_hash, str)
                            and management_hash else payload["management_key"])
        expected_now = _build_expected_config(
            port=port, auth_dir=auth_config_dir, kv_path=kv_path,
            client_key=payload["client_key"], secret=effective_secret,
            error_type=CheckpointError,
        ).encode("utf-8")
        if config_bytes != expected_now:
            expected_doc = _parse_yaml_mapping(
                expected_now.decode("utf-8"), CheckpointError,
                what="expected runtime config",
            )
            if not _matches_checkpoint_config(actual_doc, expected_doc):
                raise CheckpointError(
                    "runtime config changed outside supported management settings",
                    next_step="恢复绑定地址、端口、代理及身份配置；检查 CPA 实例 ID 和日志开关；未改动",
                )
            actual_secret = _config_secret(actual_doc)
            if actual_secret != effective_secret:
                if not _matches_bcrypt_secret(actual_secret):
                    raise CheckpointError(
                        "runtime config secret is not bcrypt",
                        next_step="确认官方 CPA 已把 management.secret-key 改写为 bcrypt；未改动",
                    )
                management_hash = actual_secret
                config_secret_rotated = True

        # 合法日志切换和 YAML 重排都只刷新实际哈希，不伪称 secret 轮换。
        if manifest_doc is not None:
            actual_sha = hashlib.sha256(config_bytes).hexdigest()
            if str(manifest_doc.get("config_sha256") or "").lower() != actual_sha:
                manifest_updated = dict(manifest_doc)
                manifest_updated["config_sha256"] = actual_sha
                manifest_updated["config_refreshed_at"] = _iso(now_ts)
                if config_secret_rotated:
                    manifest_updated["config_secret_rotated"] = True

    new_payload = dict(payload)
    new_payload["auth_files"] = updated
    if adopted_google:
        new_payload["google_accounts"] = {
            **(payload.get("google_accounts") or {}), **adopted_google,
        }
    new_payload["management_secret_hash"] = management_hash
    new_payload["updated_at"] = _iso(now_ts)
    pending_codex_prefixes = 0
    if adopted and manifest_doc is not None:
        manifest_updated = dict(manifest_updated or manifest_doc)
        raw_google = new_payload.get("google_accounts") or {}
        eligible, _exclusions = _google_eligibility(updated, raw_google)
        codex_eligible = _codex_eligibility(
            updated,
            forbidden_prefixes=set(raw_google),
            error_type=CheckpointError,
        )
        manifest_updated["auth_identity_sha256"] = _auth_identity_sha256(
            updated, eligible, codex_eligible,
        )
        if "codex" in manifest_updated:
            # 官方新登录尚无派生 prefix。checkpoint 只备份凭据，不冒充
            # OAuth writer 改写运行文件，也不能宣称该账户已能精确路由。
            active_codex = {
                prefix: filename for prefix, filename in codex_eligible.items()
                if _read_auth_json(auth_dir / filename, CheckpointError).get("prefix") == prefix
            }
            pending_codex_prefixes = len(codex_eligible) - len(active_codex)
            manifest_updated["codex"] = {"accounts": active_codex}
    vault.encrypt(new_payload)
    if manifest_updated is not None:
        try:
            _atomic_write(manifest_path, _json_bytes(manifest_updated), 0o600)
        except OSError:
            raise CheckpointError(
                "manifest refresh failed",
                next_step="vault 已保存 bcrypt hash；用 materialize 重新生成 manifest",
            ) from None

    summary = {
        "vault_path": str(vault.vault_path),
        "google_accounts": sum(1 for item in updated.values()
                               if item.get("type") == _GOOGLE_TYPE),
        "codex_accounts": sum(1 for item in updated.values()
                              if item.get("type") == _CODEX_TYPE),
        "management_hash_saved": bool(management_hash),
        "config_secret_rotated": config_secret_rotated,
        "manifest_refreshed": manifest_updated is not None,
        "adopted": sorted(adopted),
        "adopted_google": len(adopted_google),
        "adopted_codex": sum(item.get("type") == _CODEX_TYPE for item in adopted.values()),
        "pending_codex_prefixes": pending_codex_prefixes,
    }
    if output is not None:
        _atomic_write(Path(output), _json_bytes(summary), 0o600)
    return summary


# ---------------------------------------------------------------------------
# handover-codex
# ---------------------------------------------------------------------------
def _source_port_accepts_connections(port: int) -> bool:
    """只有**成功建立 TCP 连接**才证明旧单元仍在监听；超时/拒绝都视为不可连。"""
    try:
        with socket.create_connection((LOOPBACK_HOST, port),
                                      timeout=SOURCE_PROBE_TIMEOUT_S):
            return True
    except OSError:
        return False


def _scan_codex_source(directory: Path, now_ts: float) -> dict[str, dict]:
    """读取源目录中全部 type=codex 的完整 auth；任一无效即整体拒绝。"""
    if not directory.is_dir():
        raise HandoverError(
            "source auth directory missing",
            next_step="用 --source-auth-dir 指向已停止的旧 CPA 的 auth 目录；本次未写入",
        )
    found: dict[str, dict] = {}
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.suffix != ".json":
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            # 无法判定类型，按 prepare 的同一口径跳过；不猜测其身份。
            continue
        if not isinstance(raw, dict) or raw.get("type") != _CODEX_TYPE:
            continue
        try:
            validated = _validate_codex_full_auth(
                raw, now_ts=now_ts, require_fresh=True,
            )
        except ValueError:
            raise HandoverError(
                "codex source auth incomplete",
                next_step="确认每个 type=codex 源文件都有 access/refresh 与未过期 expired；本次未写入",
            ) from None
        # 旧源若带历史 prefix，不在 handover 时带入 vault；由 materialize 统一派生。
        validated.pop("prefix", None)
        identity = _codex_identity(validated)
        key = identity.casefold()
        if key in found:
            raise HandoverError(
                "codex source identity ambiguous",
                next_step="每个 Codex 身份只保留一个完整 auth 文件后重试；本次未写入",
            )
        found[key] = validated
    if not found:
        raise HandoverError(
            "no complete codex auth found",
            next_step="确认源目录含 type=codex 且带 refresh_token 的完整 auth；本次未写入",
        )
    return found


def _index_runtime_codex(auth_dir: Path, owned_codex: set[str]) -> dict[str, list[str]]:
    """按 runtime auth 内容里的身份建立索引；只读，用于唯一匹配。"""
    index: dict[str, list[str]] = {}
    for name in sorted(owned_codex):
        path = auth_dir / name
        if path.is_symlink() or not path.is_file():
            raise HandoverError(
                "runtime codex auth missing",
                next_step="先运行 materialize 生成 access-only runtime；本次未写入",
            )
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            raise HandoverError(
                "runtime codex auth unreadable",
                next_step="修复 runtime auth 后重试；本次未写入",
            ) from None
        if not isinstance(raw, dict) or raw.get("type") != _CODEX_TYPE:
            raise HandoverError(
                "runtime codex auth type invalid",
                next_step="确认 runtime auth 与本 vault 一致后重试；本次未写入",
            )
        identity = _codex_identity(raw)
        if identity is not None:
            index.setdefault(identity.casefold(), []).append(name)
    return index


@_vault_transaction
def handover_codex(*, vault_root=None, runtime_root=None, source_auth_dir=None,
                   source_port: int = DEFAULT_SOURCE_PORT, output=None,
                   vault=None, now=None) -> dict:
    """把完整 Codex auth 从已停止的旧 CPA 一次性交给新 runtime/vault。

    顺序要求：先停旧 CPA 单元 → handover-codex → 再起新 CPA。
    检查边界：TCP 可连即拒绝（唯一可证伪单写者的信号）；本工具不检测其它
    路径上的写者，也不做 OAuth 刷新、不启动/重启任何单元。
    """
    if isinstance(source_port, bool) or not isinstance(source_port, int) \
            or not 1 <= source_port <= 65535:
        raise HandoverError("source port invalid")
    if source_auth_dir is None:
        raise HandoverError(
            "source auth directory required",
            next_step="用 --source-auth-dir 指定旧 CPA 的 auth 目录；本次未写入",
        )

    # 前置可失败检查：必须在任何写入（含目录 chmod）之前完成。
    if _source_port_accepts_connections(source_port):
        raise HandoverError(
            "source port still accepts connections",
            next_step="先停止旧 CPA 单元并确认端口不可连，再重试 handover-codex；本次未写入",
        )

    vault = _require_vault(vault=vault, vault_root=vault_root,
                           error_type=HandoverError)
    if not vault.exists():
        raise HandoverError("vault missing",
                            next_step="先运行 prepare/materialize；本次未写入")
    payload = vault.decrypt()
    _validate_vault(payload, HandoverError)

    runtime = Path(runtime_root) if runtime_root else _default_runtime_root()
    if not runtime.is_absolute():
        raise HandoverError("runtime root must be absolute")
    auth_dir = runtime / "auth"
    if auth_dir.is_symlink() or not auth_dir.is_dir():
        raise HandoverError(
            "runtime auth directory missing",
            next_step="先运行 materialize 生成 access-only runtime；本次未写入",
        )

    now_ts = _now_ts(now)
    source = _scan_codex_source(Path(source_auth_dir), now_ts)

    vault_auth = payload["auth_files"]
    _reject_unknown_entries(auth_dir, set(vault_auth), HandoverError)
    owned_codex = {name for name, item in vault_auth.items()
                   if isinstance(item, dict) and item.get("type") == _CODEX_TYPE}
    if not owned_codex:
        raise HandoverError(
            "runtime has no codex auth to hand over",
            next_step="确认 vault 含 Codex access-only 快照；本次未写入",
        )
    runtime_index = _index_runtime_codex(auth_dir, owned_codex)

    replacements: dict[str, dict] = {}
    for identity_key, raw in source.items():
        candidates = set()
        expected = _codex_filename_for_identity(identity_key)
        if expected in owned_codex:
            candidates.add(expected)
        candidates.update(runtime_index.get(identity_key, ()))
        if len(candidates) != 1:
            raise HandoverError(
                "codex identity match not unique",
                next_step="源 Codex 身份必须与 runtime 中唯一一个 codex 文件名/身份对应；本次未写入",
            )
        replacements[candidates.pop()] = raw

    new_auth = dict(vault_auth)
    for name, raw in replacements.items():
        new_auth[name] = raw
    new_payload = dict(payload)
    new_payload["auth_files"] = new_auth
    new_payload["codex_mode"] = "full"
    new_payload["updated_at"] = _iso(now_ts)
    _validate_vault(new_payload, HandoverError)

    # 先从磁盘备份将被覆盖的 runtime auth，失败可回滚；到此仍零写入。
    previous: dict[str, bytes] = {}
    for name in replacements:
        try:
            previous[name] = (auth_dir / name).read_bytes()
        except OSError:
            raise HandoverError(
                "runtime codex auth unreadable",
                next_step="修复 runtime auth 权限后重试；本次未写入",
            ) from None

    try:
        _ensure_private_dir(runtime)
        _ensure_private_dir(auth_dir)
    except OSError:
        raise HandoverError("runtime directory unusable") from None

    attempted: list[str] = []

    def restore_runtime() -> bool:
        # 两个失败出口共用交接前字节；恢复失败仍继续尝试其他本次文件。
        complete = True
        for name in reversed(attempted):
            try:
                _atomic_write(auth_dir / name, previous[name], 0o600)
            except OSError:
                complete = False
        return complete

    try:
        for name in sorted(replacements):
            attempted.append(name)
            _atomic_write(auth_dir / name, _json_bytes(replacements[name]), 0o600)
    except OSError:
        restored = restore_runtime()
        raise HandoverError(
            "runtime auth write failed",
            next_step=("runtime 已恢复交接前快照，vault 未改动；检查权限与磁盘后再操作"
                       if restored else
                       "runtime 恢复未完成，vault 未改动；保持停机，检查磁盘并从旧源恢复后再操作"),
        ) from None

    try:
        vault.encrypt(new_payload)
    except CpaRuntimeError:
        if not restore_runtime():
            raise HandoverError(
                "runtime auth restore failed",
                next_step="vault 写入失败且 runtime 恢复未完成；保持停机，核对 vault 与旧源并恢复后再操作",
            ) from None
        raise

    codex_count = sum(1 for item in new_auth.values()
                      if isinstance(item, dict) and item.get("type") == _CODEX_TYPE)
    config_path = runtime / "config.yaml"
    config_sha = None
    if config_path.is_file():
        try:
            config_sha = hashlib.sha256(config_path.read_bytes()).hexdigest()
        except OSError:
            config_sha = None
    summary = {
        "vault_path": str(vault.vault_path),
        "codex_files": codex_count,
        "codex_mode": "full",
        "manifest_regeneration_required": payload.get("codex_mode") != "full",
        "config_sha256": config_sha,
    }
    if output is not None:
        try:
            _atomic_write(Path(output), _json_bytes(summary), 0o600)
        except OSError:
            raise HandoverError(
                "handover summary write failed",
                next_step="交接已完成但摘要未写出；不要重复交接，检查 --output 后重试读取",
            ) from None
    return summary


# ---------------------------------------------------------------------------
# adopt
# ---------------------------------------------------------------------------
def _runtime_is_listening(port):
    return _source_port_accepts_connections(port)


def _adopt_google_payload(raw: dict) -> dict:
    """把 CPA 自己写出的 antigravity auth 收敛成 vault 拥有的字段集。

    官方登录写出的文件没有 ``prefix``（那是本工具派生的文件名键），其余字段
    与 vault 形状一致；缺 ``prefix`` 时按 auth 文件名反推，绝不新造身份。
    """
    try:
        return _sanitize_google_auth(raw)
    except CpaRuntimeError:
        raise AdoptError(
            "google auth fields invalid",
            next_step="确认新登录的 antigravity auth 含 type/prefix/refresh_token；本次未写入",
        ) from None


def adopt(*, vault_root=None, runtime_root=None, output=None,
          vault=None, now=None, manifest=None) -> dict:
    """把 CPA 自己在 runtime/auth 中新登录的凭据收编进 vault。

    旧实现不接纳官方登录新增 JSON，导致 checkpoint 停服务；现在受管 full-mode
    Codex 登录自动收编，本命令保留给停机恢复及需要重新派生资格的 Google 新账号。
    与 serve 共用生命周期锁，并拒绝仍监听的旧非受管 CPA；同一 vault 事务保存
    新账号及已有账号的最新 refresh，不再把旧 vault 快照直接合并回去。

    边界：只读 runtime auth、只写 vault；⛔ 不启动/重启任何单元，⛔ 不删除
    runtime 文件（下一次 materialize 会按 vault 重写它们）。
    """
    runtime = Path(runtime_root) if runtime_root else _default_runtime_root()
    if not runtime.is_absolute():
        raise AdoptError("runtime root must be absolute")
    with runtime_lock(runtime):
        # 兼顾未走 wrapper 的旧启动方式；受管启动由上面的生命周期锁消除竞态。
        config_path = runtime / "config.yaml"
        if config_path.is_file():
            config = _parse_yaml_mapping(config_path.read_text(encoding="utf-8"), AdoptError)
            server = config.get("server")
            port = server.get("port") if isinstance(server, dict) else None
            if type(port) is not int or not 1 <= port <= 65535:
                raise AdoptError(
                    "runtime port invalid",
                    next_step="确认 config.yaml 的 server.port 为有效整数；未知监听状态不收编",
                )
            if _runtime_is_listening(port):
                raise AdoptError("runtime port is serving",
                                 next_step="先停止 CPA；正常受管 Codex 登录无需离线 adopt")
        try:
            summary = checkpoint(
                vault=vault, vault_root=vault_root, runtime_root=runtime,
                now=now, manifest=manifest,
                adopt_new=True, _adopt_google=True, _require_new=True,
            )
        except CheckpointError as exc:
            raise AdoptError(str(exc), next_step=exc.next_step) from None
    summary["manifest_regeneration_required"] = True
    if output is not None:
        _atomic_write(Path(output), _json_bytes(summary), 0o600)
    return summary


def _collect_new_auth(payload, auth_dir, now_ts, *, allow_google=False):
    """复用离线收编验证；受管周期仅接纳 full 模式的完整 Codex 新身份。"""
    codex_mode = payload.get("codex_mode", "access_only")
    if codex_mode not in CODEX_MODES:
        raise AdoptError("vault codex mode unsupported")
    owned = set(payload["auth_files"])
    google_accounts = dict(payload.get("google_accounts") or {})
    owned_prefixes = set(google_accounts)
    owned_codex_identities = {
        identity.casefold()
        for name, item in payload["auth_files"].items()
        if isinstance(item, dict) and item.get("type") == _CODEX_TYPE
        for identity in [_codex_identity(item)]
        if identity
    }
    adopted: dict[str, dict] = {}
    adopted_google: dict[str, str] = {}
    for entry in sorted(auth_dir.iterdir(), key=lambda item: item.name):
        name = entry.name
        if name in owned:
            if entry.is_symlink() or not entry.is_file():
                raise AdoptError(
                    "non-regular runtime entry",
                    next_step="把 runtime auth 恢复成普通文件后重试；本次未写入",
                )
            continue
        if not name.endswith(".json"):
            continue  # 官方 logs/ 等非凭据条目一律忽略，与 checkpoint 同口径
        if entry.is_symlink() or not entry.is_file():
            raise AdoptError(
                "non-regular runtime entry",
                next_step="把 runtime auth 恢复成普通文件后重试；本次未写入",
            )
        raw = _read_auth_json(entry, AdoptError)
        if not isinstance(raw, dict):
            raise AdoptError("runtime auth payload invalid")
        auth_type = raw.get("type")
        if auth_type == _GOOGLE_TYPE:
            if not allow_google:
                raise AdoptError("new google auth needs offline adopt",
                                 next_step="Google 资格会改变路由；停服务后运行 adopt 并重新 materialize/candidate")
            if not isinstance(raw.get("prefix"), str) or not raw.get("prefix"):
                # 官方登录不写 prefix：由文件名派生，不新造身份。
                stem = name[: -len(".json")]
                if not stem.startswith("g-"):
                    raise AdoptError(
                        "google auth filename not adoptable",
                        next_step="确认该文件是本工具或官方 antigravity 登录写出的凭据；本次未写入",
                    )
                raw = {**raw, "prefix": stem}
            item = _adopt_google_payload(raw)
            prefix = item["prefix"]
            if prefix in owned_prefixes:
                raise AdoptError(
                    "google account already owned",
                    next_step="同一 prefix 已在 vault 中；先人工移走重复的 runtime auth；本次未写入",
                )
            owned_prefixes.add(prefix)
            adopted_google[prefix] = name
        elif auth_type == _CODEX_TYPE:
            if codex_mode != "full":
                # 完整 Codex auth 带 refresh_token，只能由 handover-codex 引入；
                # 在这里顺手切成 full 会让 vault 里原有的 access-only 快照在
                # checkpoint 时被判无效。
                raise AdoptError(
                    "codex full auth needs handover",
                    next_step="vault 仍是 access_only：用 handover-codex 引入完整 Codex 凭据；本次未写入",
                )
            cleaned = _strip_and_validate_codex_prefix(
                raw, name, error_type=AdoptError,
            )
            try:
                item = _validate_codex_full_auth(cleaned, now_ts=now_ts)
            except ValueError:
                raise AdoptError(
                    "codex auth incomplete",
                    next_step="确认新登录的 Codex auth 含 access/refresh/expired；本次未写入",
                ) from None
            identity = _codex_identity(item)
            if identity and identity.casefold() in owned_codex_identities:
                raise AdoptError(
                    "codex identity already owned",
                    next_step="同一 Codex 身份已在 vault 中；先人工移走重复的 runtime auth；本次未写入",
                )
            if identity:
                owned_codex_identities.add(identity.casefold())
        else:
            raise AdoptError(
                "runtime auth type unknown",
                next_step="先人工移走不属于 CPA 的 JSON 凭据后重试；本次未写入",
            )
        adopted[name] = item

    return adopted, adopted_google


# ---------------------------------------------------------------------------
# CLI 摘要计数
# ---------------------------------------------------------------------------
def _runtime_auth_type_counts(auth_dir) -> dict[str, int]:
    """按每个 auth 文档自身的 ``type`` 字段统计 runtime auth 目录。

    只统计可解析的 ``*.json`` 普通文件；``logs/`` 等非 JSON 条目、符号链接与
    无法解析的文件不参与计数。计数完全来自文档内容，因此 auth 目录中为
    checkpoint 保留的 disabled Google 文件不会影响 ``codex`` 数量，也不需要
    从「JSON 总数」里做减法。
    """
    counts: dict[str, int] = {}
    for path in sorted(Path(auth_dir).iterdir(), key=lambda item: item.name):
        if path.suffix != ".json" or path.is_symlink() or not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        auth_type = raw.get("type")
        if isinstance(auth_type, str) and auth_type:
            counts[auth_type] = counts.get(auth_type, 0) + 1
    return counts


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _new_vault(root):
    return Vault(root)


def _add_common(parser) -> None:
    parser.add_argument("--vault-root", default=str(DEFAULT_VAULT_ROOT))
    parser.add_argument("--runtime-root", default=None)


def _parser():
    import argparse

    parser = argparse.ArgumentParser(prog="cpa-runtime")
    sub = parser.add_subparsers(dest="command", required=True)
    ready = sub.add_parser("prepare")
    _add_common(ready)
    ready.add_argument("--output", default=None)
    ready.add_argument("--google-source", default=None)
    ready.add_argument("--codex-source-dir", default=None)
    ready.add_argument("--skip-google", action="store_true")

    mat = sub.add_parser("materialize")
    _add_common(mat)
    mat.add_argument("--output", required=True)
    mat.add_argument("--port", type=int, default=DEFAULT_PORT)
    mat.add_argument("--binary", default=None)

    chk = sub.add_parser("checkpoint")
    _add_common(chk)
    chk.add_argument("--output", default=None)
    chk.add_argument("--manifest", default=None)
    chk.add_argument("--adopt-new-codex", action="store_true",
                     help="full 模式下校验并持久化官方登录新增 Codex 身份")

    hnd = sub.add_parser("handover-codex")
    _add_common(hnd)
    hnd.add_argument("--source-auth-dir", required=True)
    hnd.add_argument("--source-port", type=int, default=DEFAULT_SOURCE_PORT)
    hnd.add_argument("--output", default=None)

    adp = sub.add_parser("adopt", help="把 CPA 新登录的 runtime auth 收编进 vault")
    _add_common(adp)
    adp.add_argument("--output", default=None)
    adp.add_argument("--manifest", default=None,
                     help="复用 checkpoint 的公开 manifest 绑定；自定义端口须提供")
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "prepare":
            if args.skip_google:
                google_source = None
            elif args.google_source is not None:
                google_source = Path(args.google_source)
            else:
                google_source = _UNSET
            result = prepare(
                vault=_new_vault(args.vault_root),
                google_source=google_source,
                codex_source_dir=args.codex_source_dir,
            )
            if args.output:
                _atomic_write(Path(args.output), _json_bytes(result), 0o600)
            print(f"vault={result['vault_path']} "
                  f"google_accounts={result['google_accounts']} "
                  f"codex_accounts={result['codex_accounts']}")
        elif args.command == "materialize":
            manifest = materialize(
                vault=_new_vault(args.vault_root),
                runtime_root=args.runtime_root,
                output=Path(args.output),
                port=args.port,
                binary_path=args.binary,
            )
            # google 数取 manifest 的 enabled 账号口径；codex 数按 runtime auth
            # 文档自身的 type 字段统计。绝不用「JSON 总数 − google 数」做减法：
            # disabled Google 文件仍留在 auth/ 供 checkpoint 刷新，减法会虚增。
            google_count = len(manifest["google"]["accounts"])
            codex_count = _runtime_auth_type_counts(
                Path(manifest["runtime_dir"]) / "auth"
            ).get(_CODEX_TYPE, 0)
            print(f"manifest={args.output} google_accounts={google_count} "
                  f"codex_accounts={codex_count}")
        elif args.command == "checkpoint":
            summary = checkpoint(
                vault=_new_vault(args.vault_root),
                runtime_root=args.runtime_root,
                output=Path(args.output) if args.output else None,
                manifest=Path(args.manifest) if args.manifest else None,
                adopt_new=args.adopt_new_codex,
            )
            print(f"vault={summary['vault_path']} "
                  f"google_accounts={summary['google_accounts']} "
                  f"codex_accounts={summary['codex_accounts']}")
        elif args.command == "adopt":
            summary = adopt(
                vault=_new_vault(args.vault_root),
                runtime_root=args.runtime_root,
                output=Path(args.output) if args.output else None,
                manifest=Path(args.manifest) if args.manifest else None,
            )
            # 只给数量与文件名，不打印任何凭据值。
            print(f"vault={summary['vault_path']} "
                  f"adopted={len(summary['adopted'])} "
                  f"google={summary['adopted_google']} "
                  f"codex={summary['adopted_codex']} "
                  f"manifest_regeneration_required="
                  f"{str(summary['manifest_regeneration_required']).lower()}")
        else:
            summary = handover_codex(
                vault=_new_vault(args.vault_root),
                runtime_root=args.runtime_root,
                source_auth_dir=Path(args.source_auth_dir),
                source_port=args.source_port,
                output=Path(args.output) if args.output else None,
            )
            config_sha = summary["config_sha256"] or "none"
            print(f"vault={summary['vault_path']} "
                  f"codex_files={summary['codex_files']} "
                  f"codex_mode={summary['codex_mode']} "
                  f"manifest_regeneration_required="
                  f"{str(summary['manifest_regeneration_required']).lower()} "
                  f"config_sha256={config_sha}")

    except VaultError as exc:
        print(f"错误类别: {exc.category}；下一步: {exc.next_step}", file=sys.stderr)
        return 75
    except CpaRuntimeError as exc:
        print(f"错误类别: {exc.category}；下一步: {exc.next_step}", file=sys.stderr)
        return 1
    except OSError:
        print("错误类别: runtime_io_failure；下一步: 检查磁盘与权限后重试", file=sys.stderr)
        return 75
    except Exception:
        print("错误类别: unexpected_failure；下一步: 检查参数与权限后重试",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
