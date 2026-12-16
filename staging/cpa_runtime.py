#!/usr/bin/env python3
"""CPA vault -> Private runtime preparation, materialization and checkpoint operations.

This module neither serves, controls systemd, promotes candidates nor refreshes OAuth:

  prepare      Read legacy Google/Codex sources, convert auth with pure helpers and generate
               client_key/management_key randomly, encrypting the complete independent vault with GPG.
  materialize  Derive a private 0700 runtime from the vault (auth/, config.yaml, KV paths,
               client.env, management.key), plus a secret-free public manifest.
  checkpoint   Save existing runtime accounts’ latest tokens and bcrypt management secret;
               --adopt-new-codex also validates and adopts official new Codex logins in full mode.
  adopt        Adopt new auth offline in checkpoint’s snapshot transaction, rejecting live competition.
  handover-codex
               After stopping the old CPA unit, transfer the source directory’s complete Codex auth
               (including refresh_token) into runtime and vault once, setting
               codex_mode to "full". This is the sole entry point making the new runtime the refresh writer;
               it neither refreshes OAuth nor starts services.

Security boundaries:

  · Reuse toolbox/secret/secretctl.py run_gpg/encrypt_roots/atomic_write,
    but explicitly override independent ROOT/VAULT/RECIPIENT on every call, never touching the main vault.
  · Without SECRETCTL_GPG_RECIPIENT, create/reuse this tool’s dedicated local GPG key
    (fixed generic UID, rsa2048/encr, no expiry/upload). It protects copied ciphertext,
    not against the same Unix user or root.
  · Tokens enter gpg through stdin only, never argv. Errors omit tokens/raw paths.
  · Write only selected private runtime/output, without runtime deletion or recursive unknown-directory cleanup.
  · Plaintext is limited to private 0600 runtime files within 0700 directories.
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
# Reject protected historical ports: gateway 8000, old Node 8080, old official CPA 8317 and existing 18010.
PROTECTED_PORTS = frozenset({8000, 8080, 8317, 18010})
CODEX_MIN_VALIDITY_S = 300
DEFAULT_SOURCE_PORT = 8317
SOURCE_PROBE_TIMEOUT_S = 1.0
CODEX_MODES = ("access_only", "full")
# Official v8-compatible management assets. Each materialization installs them at
# `<runtime>/static/management.html` , the official CPA default lookup path
# (managementasset.FilePath), without extra environment variables.
# Missing assets do not block CPA startup: panel falls back to on-demand network loading.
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
    """Failure with a safe category and actionable next step; CLI omits raw exception text."""

    category = "cpa_runtime_error"
    next_step = "Check arguments and permissions before retrying"

    def __init__(self, message="", *, next_step=None):
        super().__init__(message)
        if next_step:
            self.next_step = next_step


class PrepareError(CpaRuntimeError):
    category = "prepare_failed"
    next_step = "Confirm a legacy export source exists; use checkpoint when a vault already exists"


class MaterializeError(CpaRuntimeError):
    category = "materialize_failed"
    next_step = "Confirm vault decryption, verified binary and private absolute runtime path"


class CheckpointError(CpaRuntimeError):
    category = "checkpoint_failed"
    next_step = "Confirm runtime auth contains only vault-owned files, then retry checkpoint"


class HandoverError(CpaRuntimeError):
    category = "handover_failed"
    next_step = "Stop the old CPA unit and confirm complete source auth before handover-codex"


class AdoptError(CpaRuntimeError):
    category = "adopt_failed"
    next_step = "Stop CPA and confirm runtime auth belongs to this vault before offline adopt"


class VaultError(CpaRuntimeError):
    category = "vault_failed"
    next_step = "Check the local GPG keyring and dedicated recipient"


# ---------------------------------------------------------------------------
# Load the repository helper explicitly, without venv editable mappings.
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
# Dedicated local encryption-only GPG key
# ---------------------------------------------------------------------------
def _ensure_gpg_key(uid: str) -> bool:
    """Find the dedicated key, creating only if absent; return whether newly created."""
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
    """Independent encrypted vault wrapper; override secretctl path globals on every call."""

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
                             next_step="Confirm gpg is available and can create a local encryption-only key") from None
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
                             next_step="Check local GPG keyring and disk permissions; vault unchanged") from None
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
                             next_step="Confirm the local keyring contains the dedicated private key; vault unchanged") from None
        finally:
            self._restore(saved)
        if not isinstance(payload, dict):
            raise VaultError("vault payload invalid")
        return payload


# ---------------------------------------------------------------------------
# Shared helpers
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
                         next_step="Confirm a complete source JSON file before retrying") from None


def _read_auth_json(path, error_type):
    """Reject symlinks/FIFOs at descriptor level against replacement between checks and reads."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise error_type("non-regular runtime auth")
            return json.load(handle)
    except (OSError, ValueError, UnicodeDecodeError):
        raise error_type("runtime auth unreadable",
                         next_step="Confirm official auth output is a complete regular JSON file") from None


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
            next_step=f"Avoid protected ports {sorted(PROTECTED_PORTS)}; use default 18317",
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
    """Reject only unknown ``*.json`` files as additional credentials.

    Official v8 creates noncredential entries under auth/, such as ``logs/`` ; these directories/files carry no credentials.
    Materialize/checkpoint ignore them consistently; vault-owned files must still be
    regular files, rejecting symlinks/directories.
    """
    for entry in sorted(directory.iterdir(), key=lambda item: item.name):
        if entry.name in allowed:
            if entry.is_symlink() or not entry.is_file():
                raise error_type("non-regular runtime entry")
            continue
        if entry.name.endswith(".json"):
            raise error_type("unknown runtime entry",
                             next_step="Manually move non-vault JSON credentials out of runtime auth first")


@contextlib.contextmanager
def runtime_lock(runtime, error_type=AdoptError):
    """Serve owns the lifecycle; offline adopt rejects competition with the same nonblocking lock."""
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
            raise error_type("runtime is serving; normal logins persist automatically, so stop service before offline operations") from None
        yield
    finally:
        os.close(fd)


def _vault_transaction(function):
    """Serialize vault read/validate/encrypt to prevent snapshot overwrite."""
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
    """Shared prepare/handover Codex filename derivation keeps identity rules consistent."""
    digest = hashlib.sha256(identity.casefold().encode("utf-8")).hexdigest()
    return "c-" + digest[:16] + ".json"


def _codex_prefix_for_filename(filename: str) -> str:
    """Derive a stable unique opaque prefix from Codex auth filename without exposing email."""
    digest = hashlib.sha256(filename.encode("utf-8")).hexdigest()
    return "c-" + digest[:16]


def _codex_identity(raw: dict):
    """Use prepare’s identity priority: account_id before email."""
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
    """Validate complete Codex auth and return a copy, never actively rewriting refresh_token."""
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
                           next_step="Provide a Codex source directory containing flat OAuth JSON")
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
            next_step="Never overwrite an existing vault from old sources; use checkpoint for token updates",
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
                               next_step="Confirm --google-source points to legacy accounts.json")
        # An absent default Google source permits Codex-only preparation when explicitly supplied.

    codex_files: dict[str, dict] = {}
    if codex_source_dir is not None:
        codex_files = _collect_codex(codex_source_dir, auth_module, now_ts)

    if not google_files and not codex_files:
        raise PrepareError("no usable accounts",
                           next_step="Provide valid Google source or Codex source with valid access-only auth")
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
    """Generate actual v8 runtime configuration, without mock builders or actual-token changes."""
    _validate_port(port)
    if not Path(auth_dir).is_absolute() or not Path(kv_path).is_absolute():
        raise MaterializeError("private paths must be absolute")
    if not client_key:
        raise MaterializeError("client key missing")
    if not management_secret:
        raise MaterializeError("management secret missing")
    return f"""# Generated by staging/cpa_runtime.py for private local runtimes only.
# No mock upstream or manually replaced config written back as public manifest.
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
  # Local panel allowed on loopback, allow-remote remains false; automatic updates disabled.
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
    """Derive manifest eligibility from vault auth ``disabled`` / ``excluded_models`` .

    * ``accounts`` Include **enabled** accounts only (prefix → filename). Disabled accounts’
      auth stays in vault/runtime for checkpoint refresh,
      but public manifest no longer references it.
    * ``model_exclusions`` Use matching keys with ``accounts`` ; values explicitly list models excluded for each account
      or empty lists. Manifest alone owns eligibility; gateway never guesses.

    Both derivations are deterministic: repeated materialization yields identical mappings.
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
                next_step="Rebuild the vault through checkpoint before retrying; manifest not written",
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
    """Derive enabled Codex mapping from vault auth: ``prefix -> filename`` .

    * Include only enabled Codex accounts (``disabled`` is not True). Disabled accounts remain
      in vault/runtime/auth for checkpoint, outside public manifest.
    * Derive prefixes deterministically from filenames (``c-<sha256(filename)[:16]>``), exposing neither email nor
      account_id, with global uniqueness within the runtime.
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
                next_step="Check vault auth filenames and existing prefixes; manifest not written",
            )
        accounts[prefix] = name
    return accounts


def _auth_identity_sha256(auth_files: dict[str, dict],
                          google_accounts: dict[str, str],
                          codex_accounts: dict[str, str] | None = None) -> str:
    """Identity digest covers **enabled** Google and **enabled** Codex filenames only.

    Input must already pass ``_google_eligibility`` Use matching keys with ``_codex_eligibility`` filtering;
    then digest exactly matches manifest identities and is reproducible for the vault,
    excluding disabled accounts.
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
    """Derive client.env variable from sibling cpa_ops; never fall back to legacy literals on import failure."""
    try:
        ops = _load_repo_helper("cpa_ops")
        name = getattr(ops, "CPA_CLIENT_KEY_ENV", None)
    except Exception:
        raise MaterializeError(
            "cpa_ops client key env unavailable",
            next_step="Confirm staging/cpa_ops.py imports and provides CPA_CLIENT_KEY_ENV; never fall back to the old variable",
        ) from None
    if not isinstance(name, str) or not name.isidentifier():
        raise MaterializeError(
            "cpa_ops client key env invalid",
            next_step="Correct staging/cpa_ops.py CPA_CLIENT_KEY_ENV before retrying",
        )
    return name


@_vault_transaction
def materialize(*, vault_root=None, runtime_root=None, output,
                port: int = DEFAULT_PORT, binary_path=None, vault=None,
                cliproxy_module=None, binary_verifier=None,
                now=None) -> dict:
    if output is None:
        raise MaterializeError("output required",
                               next_step="Select public manifest path with --output")
    vault = _require_vault(vault=vault, vault_root=vault_root,
                           error_type=MaterializeError)
    if not vault.exists():
        raise MaterializeError("vault missing",
                               next_step="Run prepare to create the vault first")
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

    # Finalize account eligibility before any runtime/manifest writes. Disabled/model exclusions
    # enter public manifest only here; candidate/gate consumers never infer them.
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
            next_step="Confirm pinned v8.0.57 binary exists and matches SHA256",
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
                    next_step="Confirm handover-codex wrote complete Codex auth before retrying",
                ) from None
        elif any(key in item for key in ("refresh_token", "refreshToken")):
            raise MaterializeError("codex auth carried a renewal source")
    _reject_unknown_entries(auth_dir, set(auth_files), MaterializeError)
    for name in sorted(auth_files):
        runtime_item = auth_files[name]
        if account_routing and isinstance(runtime_item, dict) and runtime_item.get("type") == _CODEX_TYPE:
            # Prefix is derived runtime routing metadata, injected only when materializing auth,
            # never persisted into the vault as an OAuth credential.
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

    # Panel assets are installed separately; config_sha256 covers config.yaml only, so
    # manifest stays unchanged. Runtime is tmpfs and rematerializes on every serve;
    # never rely on a previous copy.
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
        # Historical gateway rollback must restore unprefixed Codex too; original CPA remains sole refresh writer.
        manifest.pop("codex", None)
    _atomic_write(Path(output), _json_bytes(manifest), 0o600)
    return manifest


# ---------------------------------------------------------------------------
# checkpoint
# ---------------------------------------------------------------------------
def _matches_bcrypt_secret(value) -> bool:
    return isinstance(value, str) and _BCRYPT_SECRET_RE.match(value) is not None


def _parse_yaml_mapping(text: str, error_type, *, what: str = "runtime config") -> dict:
    """Parse YAML mappings strictly; parsing errors fail checkpoint closed."""
    try:
        import yaml
    except ImportError:
        raise error_type(f"{what} yaml parser unavailable",
                         next_step="Run checkpoint in the gateway venv; unchanged") from None
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        raise error_type(f"{what} unparsable",
                         next_step="Restore runtime config or rematerialize; unchanged") from None
    if not isinstance(document, dict):
        raise error_type(f"{what} invalid",
                         next_step="Restore runtime config or rematerialize; unchanged")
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
    """Allow a CPA-generated instance ID and two boolean log flags; verify all other settings."""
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
    # After Gemini retirement, old processes may retain the previous generator’s exact identity rule.
    # Allow only that known rule until rematerialization, without writing live config/restoring Gemini routes.
    # Reject other payloads, rule changes or simultaneous port/auth changes; retain integrity boundaries.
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
                         next_step="Regenerate manifest through materialize; unchanged")
    return value


def _bind_manifest(manifest: dict, *, runtime: Path, config_path: Path,
                   error_type) -> None:
    runtime_dir = manifest.get("runtime_dir")
    if not isinstance(runtime_dir, str) or Path(runtime_dir) != runtime:
        raise error_type("manifest runtime mismatch",
                         next_step="--manifest must select this runtime’s public manifest; unchanged")
    manifest_config = manifest.get("config_path")
    if not isinstance(manifest_config, str) or Path(manifest_config) != config_path:
        raise error_type("manifest config path mismatch",
                         next_step="Manifest config_path must select this runtime/config.yaml; unchanged")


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
                         next_step="Confirm legal manifest port/runtime path; unchanged") from None


def _strip_and_validate_codex_prefix(raw: dict, filename: str, *, error_type) -> dict:
    """Validate and strip derived runtime Codex auth ``prefix``, keeping routing labels out of the vault.

    * If runtime JSON contains ``prefix``, require a nonempty string exactly matching the filename-derived value
      (``c-<sha256(filename)[:16]>``); otherwise fail with ``error_type`` .
    * Existing refresh-writer/legacy runtime files lacking ``prefix``remain compatible.
    * ``prefix`` is derived runtime metadata, not OAuth credentials, and is stripped before vault storage.
    """
    cleaned = dict(raw)
    if "prefix" in cleaned:
        observed = cleaned.pop("prefix")
        expected = _codex_prefix_for_filename(filename)
        if not isinstance(observed, str) or observed != expected:
            raise error_type(
                "codex auth prefix mismatch",
                next_step="Confirm runtime auth represents the same vault account; unchanged",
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
                              next_step="Run prepare to create the vault first")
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
                              next_step="Run materialize, then let official CPA refresh tokens")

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
    # Snapshot the adoption directory once; newly arriving logins wait for the next pass, not unknown-file errors.
    if _require_new and not adopted:
        raise CheckpointError("no new runtime auth to adopt")

    auth_module = auth_module or _load_repo_helper("cpa_auth")
    updated: dict[str, dict] = dict(adopted)
    for name in sorted(owned):
        path = auth_dir / name
        if not path.is_file():
            raise CheckpointError("owned auth file missing",
                                  next_step="Do not delete vault-owned runtime auth files")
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
                    next_step="Confirm runtime auth matches the vault account",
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
                        next_step="Confirm official Codex runtime auth includes access/refresh/expired",
                    ) from None
            else:
                try:
                    snapshot = auth_module.codex_access_snapshot(
                        cleaned, now=now_ts, minimum_validity_s=0,
                    )
                except ValueError:
                    raise CheckpointError(
                        "codex access snapshot invalid",
                        next_step="Wait for official refresh to produce a still-valid access-only snapshot",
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
                next_step="--manifest must be a materialize-generated JSON object; unchanged",
            )
        _bind_manifest(manifest_doc, runtime=runtime, config_path=config_path,
                       error_type=CheckpointError)
    if config_path.is_symlink():
        raise CheckpointError(
            "runtime config is a symlink",
            next_step="Restore config.yaml as a private regular file; unchanged",
        )
    if config_path.is_file():
        try:
            config_bytes = config_path.read_bytes()
            config_text = config_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            raise CheckpointError(
                "runtime config unreadable",
                next_step="Restore runtime/config.yaml as a private 0600 regular file; unchanged",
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
                    next_step="Restore binding, port, proxy and identity configuration; check the CPA instance ID and logging flags; unchanged",
                )
            actual_secret = _config_secret(actual_doc)
            if actual_secret != effective_secret:
                if not _matches_bcrypt_secret(actual_secret):
                    raise CheckpointError(
                        "runtime config secret is not bcrypt",
                        next_step="Confirm official CPA rewrote management.secret-key as bcrypt; unchanged",
                    )
                management_hash = actual_secret
                config_secret_rotated = True

        # Legal logging toggles/YAML reorder refresh the actual hash, without claiming secret rotation.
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
            # Official new logins lack derived prefixes. Checkpoint backs up credentials without acting as
            # OAuth writer or claiming the account already supports exact routing.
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
                next_step="Vault saved the bcrypt hash; regenerate manifest with materialize",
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
    """Only a successful TCP connection proves the old unit listens; timeout/refusal means unreachable."""
    try:
        with socket.create_connection((LOOPBACK_HOST, port),
                                      timeout=SOURCE_PROBE_TIMEOUT_S):
            return True
    except OSError:
        return False


def _scan_codex_source(directory: Path, now_ts: float) -> dict[str, dict]:
    """Read all complete type=codex source auth; any invalid file rejects the batch."""
    if not directory.is_dir():
        raise HandoverError(
            "source auth directory missing",
            next_step="Select the stopped legacy CPA auth directory with --source-auth-dir; nothing written",
        )
    found: dict[str, dict] = {}
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.suffix != ".json":
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            # Unknown types follow prepare’s skip rule, without guessed identities.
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
                next_step="Confirm every type=codex source has access/refresh and future expired; nothing written",
            ) from None
        # Strip legacy source prefixes during handover; materialize derives them consistently.
        validated.pop("prefix", None)
        identity = _codex_identity(validated)
        key = identity.casefold()
        if key in found:
            raise HandoverError(
                "codex source identity ambiguous",
                next_step="Retain one complete auth file per Codex identity before retrying; nothing written",
            )
        found[key] = validated
    if not found:
        raise HandoverError(
            "no complete codex auth found",
            next_step="Confirm source includes complete type=codex auth with refresh_token; nothing written",
        )
    return found


def _index_runtime_codex(auth_dir: Path, owned_codex: set[str]) -> dict[str, list[str]]:
    """Read-only identity index of runtime auth for unique matching."""
    index: dict[str, list[str]] = {}
    for name in sorted(owned_codex):
        path = auth_dir / name
        if path.is_symlink() or not path.is_file():
            raise HandoverError(
                "runtime codex auth missing",
                next_step="Run materialize to create access-only runtime first; nothing written",
            )
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            raise HandoverError(
                "runtime codex auth unreadable",
                next_step="Repair runtime auth before retrying; nothing written",
            ) from None
        if not isinstance(raw, dict) or raw.get("type") != _CODEX_TYPE:
            raise HandoverError(
                "runtime codex auth type invalid",
                next_step="Confirm runtime auth matches this vault; nothing written",
            )
        identity = _codex_identity(raw)
        if identity is not None:
            index.setdefault(identity.casefold(), []).append(name)
    return index


@_vault_transaction
def handover_codex(*, vault_root=None, runtime_root=None, source_auth_dir=None,
                   source_port: int = DEFAULT_SOURCE_PORT, output=None,
                   vault=None, now=None) -> dict:
    """Transfer complete Codex auth once from stopped legacy CPA to new runtime/vault.

    Required sequence: stop old CPA → handover-codex → start new CPA.
    A reachable TCP port rejects handoff, the only observed signal disproving sole-writer status;
    other-path writers are not detected. No OAuth refresh or service start/restart occurs.
    """
    if isinstance(source_port, bool) or not isinstance(source_port, int) \
            or not 1 <= source_port <= 65535:
        raise HandoverError("source port invalid")
    if source_auth_dir is None:
        raise HandoverError(
            "source auth directory required",
            next_step="Select legacy CPA auth with --source-auth-dir; nothing written",
        )

    # Complete all fallible prechecks before any writes, including directory chmod.
    if _source_port_accepts_connections(source_port):
        raise HandoverError(
            "source port still accepts connections",
            next_step="Stop the old CPA and confirm its port is unreachable before handover-codex; nothing written",
        )

    vault = _require_vault(vault=vault, vault_root=vault_root,
                           error_type=HandoverError)
    if not vault.exists():
        raise HandoverError("vault missing",
                            next_step="Run prepare/materialize first; nothing written")
    payload = vault.decrypt()
    _validate_vault(payload, HandoverError)

    runtime = Path(runtime_root) if runtime_root else _default_runtime_root()
    if not runtime.is_absolute():
        raise HandoverError("runtime root must be absolute")
    auth_dir = runtime / "auth"
    if auth_dir.is_symlink() or not auth_dir.is_dir():
        raise HandoverError(
            "runtime auth directory missing",
            next_step="Run materialize to create access-only runtime first; nothing written",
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
            next_step="Confirm vault contains Codex access-only snapshots; nothing written",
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
                next_step="Source Codex identity must uniquely match one runtime Codex filename/identity; nothing written",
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

    # Back up runtime auth bytes before overwrite for compensation; still no writes here.
    previous: dict[str, bytes] = {}
    for name in replacements:
        try:
            previous[name] = (auth_dir / name).read_bytes()
        except OSError:
            raise HandoverError(
                "runtime codex auth unreadable",
                next_step="Repair runtime auth permissions before retrying; nothing written",
            ) from None

    try:
        _ensure_private_dir(runtime)
        _ensure_private_dir(auth_dir)
    except OSError:
        raise HandoverError("runtime directory unusable") from None

    attempted: list[str] = []

    def restore_runtime() -> bool:
        # Both failure exits use pre-handoff bytes; keep trying other owned restores after one failure.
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
            next_step=("Runtime restored to pre-handoff snapshot, vault unchanged; check permissions/disk before continuing"
                       if restored else
                       "Runtime restore incomplete, vault unchanged; remain stopped, check disk and restore from old source before continuing"),
        ) from None

    try:
        vault.encrypt(new_payload)
    except CpaRuntimeError:
        if not restore_runtime():
            raise HandoverError(
                "runtime auth restore failed",
                next_step="Vault write failed; runtime restore incomplete; remain stopped, compare vault/old source and restore before continuing",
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
                next_step="Handoff completed but summary write failed; do not repeat handoff, check --output and retry reading",
            ) from None
    return summary


# ---------------------------------------------------------------------------
# adopt
# ---------------------------------------------------------------------------
def _runtime_is_listening(port):
    return _source_port_accepts_connections(port)


def _adopt_google_payload(raw: dict) -> dict:
    """Normalize CPA-written antigravity auth to vault-owned fields.

    Official login files lack ``prefix``(the tool-derived filename key); other fields
    match vault shape. Missing ``prefix`` is derived from the auth filename, never a new identity.
    """
    try:
        return _sanitize_google_auth(raw)
    except CpaRuntimeError:
        raise AdoptError(
            "google auth fields invalid",
            next_step="Confirm new antigravity login auth has type/prefix/refresh_token; nothing written",
        ) from None


def adopt(*, vault_root=None, runtime_root=None, output=None,
          vault=None, now=None, manifest=None) -> dict:
    """Adopt CPA’s newly logged-in runtime/auth credentials into the vault.

    Legacy checkpoint rejected new official-login JSON and stopped service. Managed full-mode
    Codex logins now auto-adopt; this command remains for offline recovery/new Google eligibility.
    Share serve’s lifecycle lock and reject still-listening unmanaged CPA. One vault transaction saves
    new accounts plus existing accounts’ latest refresh, never merges stale vault snapshots back.

    Boundary: read runtime auth/write vault only; never start/restart units or delete
    runtime files, which the next materialize rewrites from the vault.
    """
    runtime = Path(runtime_root) if runtime_root else _default_runtime_root()
    if not runtime.is_absolute():
        raise AdoptError("runtime root must be absolute")
    with runtime_lock(runtime):
        # Cover legacy launches outside the wrapper; managed launches use the lifecycle lock above.
        config_path = runtime / "config.yaml"
        if config_path.is_file():
            config = _parse_yaml_mapping(config_path.read_text(encoding="utf-8"), AdoptError)
            server = config.get("server")
            port = server.get("port") if isinstance(server, dict) else None
            if type(port) is not int or not 1 <= port <= 65535:
                raise AdoptError(
                    "runtime port invalid",
                    next_step="Confirm config.yaml server.port is a valid integer; unknown listener state forbids adoption",
                )
            if _runtime_is_listening(port):
                raise AdoptError("runtime port is serving",
                                 next_step="Stop CPA first; normal managed Codex login needs no offline adopt")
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
    """Reuse offline validation; managed periodic adoption accepts complete new Codex identities in full mode only."""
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
                    next_step="Restore runtime auth to regular files before retrying; nothing written",
                )
            continue
        if not name.endswith(".json"):
            continue  # Ignore official noncredential logs/ entries consistently with checkpoint.
        if entry.is_symlink() or not entry.is_file():
            raise AdoptError(
                "non-regular runtime entry",
                next_step="Restore runtime auth to regular files before retrying; nothing written",
            )
        raw = _read_auth_json(entry, AdoptError)
        if not isinstance(raw, dict):
            raise AdoptError("runtime auth payload invalid")
        auth_type = raw.get("type")
        if auth_type == _GOOGLE_TYPE:
            if not allow_google:
                raise AdoptError("new google auth needs offline adopt",
                                 next_step="Google eligibility changes routing; stop service, adopt and rematerialize/candidate")
            if not isinstance(raw.get("prefix"), str) or not raw.get("prefix"):
                # Official login omits prefix; derive from filenames without inventing identities.
                stem = name[: -len(".json")]
                if not stem.startswith("g-"):
                    raise AdoptError(
                        "google auth filename not adoptable",
                        next_step="Confirm tool-generated or official antigravity login credentials; nothing written",
                    )
                raw = {**raw, "prefix": stem}
            item = _adopt_google_payload(raw)
            prefix = item["prefix"]
            if prefix in owned_prefixes:
                raise AdoptError(
                    "google account already owned",
                    next_step="Prefix already exists in vault; manually move duplicate runtime auth first; nothing written",
                )
            owned_prefixes.add(prefix)
            adopted_google[prefix] = name
        elif auth_type == _CODEX_TYPE:
            if codex_mode != "full":
                # Complete Codex auth with refresh_token enters only through handover-codex.
                # Silently switching full here would invalidate existing access-only vault snapshots
                # during checkpoint.
                raise AdoptError(
                    "codex full auth needs handover",
                    next_step="Vault remains access_only: use handover-codex for complete Codex credentials; nothing written",
                )
            cleaned = _strip_and_validate_codex_prefix(
                raw, name, error_type=AdoptError,
            )
            try:
                item = _validate_codex_full_auth(cleaned, now_ts=now_ts)
            except ValueError:
                raise AdoptError(
                    "codex auth incomplete",
                    next_step="Confirm new Codex login auth includes access/refresh/expired; nothing written",
                ) from None
            identity = _codex_identity(item)
            if identity and identity.casefold() in owned_codex_identities:
                raise AdoptError(
                    "codex identity already owned",
                    next_step="Codex identity already exists in vault; manually move duplicate runtime auth first; nothing written",
                )
            if identity:
                owned_codex_identities.add(identity.casefold())
        else:
            raise AdoptError(
                "runtime auth type unknown",
                next_step="Manually move non-CPA JSON credentials before retrying; nothing written",
            )
        adopted[name] = item

    return adopted, adopted_google


# ---------------------------------------------------------------------------
# CLI summary counts
# ---------------------------------------------------------------------------
def _runtime_auth_type_counts(auth_dir) -> dict[str, int]:
    """Count runtime auth using each document’s own ``type`` field.

    Count parseable ``*.json`` regular files only;``logs/`` non-JSON entries, symlinks and
    unparseable files are excluded. Counts derive from document contents, so disabled Google files
    retained for checkpoint cannot inflate ``codex`` counts, and require no
    subtraction from total JSON count.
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
                     help="Validate/persist official new Codex logins in full mode")

    hnd = sub.add_parser("handover-codex")
    _add_common(hnd)
    hnd.add_argument("--source-auth-dir", required=True)
    hnd.add_argument("--source-port", type=int, default=DEFAULT_SOURCE_PORT)
    hnd.add_argument("--output", default=None)

    adp = sub.add_parser("adopt", help="Adopt CPA’s new runtime auth into the vault")
    _add_common(adp)
    adp.add_argument("--output", default=None)
    adp.add_argument("--manifest", default=None,
                     help="Reuse checkpoint public-manifest binding; required for custom ports")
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
            # Google counts use manifest enabled accounts; Codex counts use runtime auth
            # documents’ own type, never total JSON minus Google:
            # disabled Google files remain for checkpoint and would inflate subtraction.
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
            # Print counts/filenames only, never credential values.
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
        print(f"Error category: {exc.category}; next step: {exc.next_step}", file=sys.stderr)
        return 75
    except CpaRuntimeError as exc:
        print(f"Error category: {exc.category}; next step: {exc.next_step}", file=sys.stderr)
        return 1
    except OSError:
        print("Error category: runtime_io_failure; next step: check disk/permissions before retrying", file=sys.stderr)
        return 75
    except Exception:
        print("Error category: unexpected_failure; next step: check arguments/permissions before retrying",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
