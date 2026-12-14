#!/usr/bin/env python3
"""Minimal tool for CPA v8 runtime wiring: candidate configuration CAS rewrite + managed runtime serve.

Boundaries (⛔ do not grow this into a general release framework):

    · `candidate` does exactly one thing: on an existing candidate YAML, point the four migration providers at
        the private CPA runtime declared by the manifest, and reuse the cross-process flock of
        `orchestra.model_management.candidate_lock` to do
        "read -> CAS -> rewrite -> GatewayConfig validation -> atomic replace". It does not touch live and prints no secrets.
    · `serve` is the wrapper managed directly by systemd: it first calls `materialize` of staging/cpa_runtime.py
        (the CLI is the stable boundary), then validates the manifest's fixed port and binary SHA,
        then starts the CPA binary with a **minimal environment**. Every 60s and on exit it calls `checkpoint`,
        and in full mode automatically validates and adopts new Codex accounts; a leftover runtime is reclaimed before materialize.
        The summary is written only to `<runtime-root>/checkpoint.json`; the manifest permits only helper-attributed
        config hash/rotation markers and new Codex identity digest changes. On checkpoint failure the child is stopped first, then the wrapper exits non-zero.
    · It does not implement OAuth refresh, does not clean unknown runtime files, and does not kill other services by port.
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

# Validation must reuse **this repository's** loader; insert the repo root explicitly and do not depend on the legacy venv's
# editable mapping (which may point to another copy of the code). The insert must happen before importing orchestra.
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
# Variable name of the CPA client key provided by runtime client.env; align here once the helper settles the final name.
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
# Fixed private location of the checkpoint summary (relative to --runtime-root). It must never point at the manifest.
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
    """Deterministic failure that is safe to print to stderr; the CLI returns 2."""


class OpsTransientError(OpsError):
    """Timeout, process start or vault temporarily unavailable; the CLI returns 1 and systemd may retry."""


# --------------------------------------------------------------------------- basic tools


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
        raise OpsError(f"{label} must be a 64-character lowercase hexadecimal sha256")
    return value


def _normalize_path(value: str) -> str:
    return str(Path(value).expanduser().resolve())


def load_manifest(path: str | Path) -> dict:
    """Read and check that the fields exist; never print any credential content."""
    manifest_path = Path(path)
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise OpsError(f"manifest does not exist: {manifest_path}") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise OpsError("manifest is unreadable or not valid JSON") from None
    if not isinstance(raw, dict):
        raise OpsError("manifest top level must be an object")
    missing = [name for name in _MANIFEST_FIELDS if name not in raw]
    if missing:
        raise OpsError(f"manifest is missing fields: {', '.join(missing)}")
    return raw


def _runtime_dir(manifest: dict) -> Path:
    value = manifest.get("runtime_dir")
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise OpsError("manifest.runtime_dir must be a non-empty absolute path")
    return Path(value).expanduser().resolve()


def _manifest_port(manifest: dict) -> int:
    value = manifest.get("port")
    if isinstance(value, bool) or not isinstance(value, int) or value != FIXED_PORT:
        raise OpsError(f"manifest.port must be the fixed port {FIXED_PORT}")
    return value


def _manifest_google(manifest: dict, *, allow_empty: bool = False) -> dict:
    """Validate and return the eligibility mapping: enabled accounts + per-account model exclusions.

    ``model_exclusions`` must be explicitly present and have the same keys as ``accounts``; if missing it fails,
    and "the manifest did not write exclusions" is never interpreted as "there are no exclusions".
    """
    google = manifest.get("google")
    if not isinstance(google, dict):
        raise OpsError("manifest.google must be an object")
    if google.get("group") != GOOGLE_GROUP:
        raise OpsError(f"manifest.google.group must be {GOOGLE_GROUP!r}")
    accounts = google.get("accounts")
    if not isinstance(accounts, dict) or (not accounts and not allow_empty):
        raise OpsError("manifest.google.accounts must be a non-empty mapping")
    for prefix, filename in accounts.items():
        if not isinstance(prefix, str) or not prefix:
            raise OpsError("the prefix of manifest.google.accounts must be a non-empty string")
        if not isinstance(filename, str) or not filename:
            raise OpsError("the filename of manifest.google.accounts must be a non-empty string")
    exclusions = google.get("model_exclusions")
    if not isinstance(exclusions, dict):
        raise OpsError(
            "manifest.google.model_exclusions must be given explicitly (may be an empty list); unchanged"
        )
    if set(exclusions) != set(accounts):
        raise OpsError(
            "the prefixes of manifest.google.model_exclusions must exactly match the enabled accounts; unchanged"
        )
    for prefix, models in exclusions.items():
        if not isinstance(models, list) or any(
            not isinstance(model, str) or not model for model in models
        ):
            raise OpsError(
                f"manifest.google.model_exclusions[{prefix!r}] must be a list of model names; unchanged"
            )
    return google


def _manifest_codex(manifest: dict, *, allow_empty: bool = False) -> dict | None:
    """Validate the optional ``manifest.codex`` section; return None when missing for compatibility with old manifests."""
    if "codex" not in manifest:
        return None
    codex = manifest.get("codex")
    if not isinstance(codex, dict):
        raise OpsError("manifest.codex must be an object")
    if "group" in codex and codex.get("group") != CODEX_GROUP:
        raise OpsError(f"manifest.codex.group must be {CODEX_GROUP!r}")
    accounts = codex.get("accounts")
    if not isinstance(accounts, dict):
        raise OpsError("manifest.codex.accounts must be a mapping")
    if not allow_empty and not accounts:
        raise OpsError("manifest.codex.accounts must be a non-empty mapping; unchanged")
    seen_files: set[str] = set()
    for prefix, filename in accounts.items():
        if not isinstance(prefix, str) or not _CLIPROXY_PREFIX_RE.fullmatch(prefix):
            raise OpsError("the prefix of manifest.codex.accounts is invalid")
        if not isinstance(filename, str) or not filename \
                or filename in {".", ".."} or "/" in filename or "\\" in filename:
            raise OpsError("the filename of manifest.codex.accounts must be a non-empty basename")
        if filename in seen_files:
            raise OpsError("multiple prefixes in manifest.codex.accounts must not point to the same file")
        seen_files.add(filename)
    return codex


def _single_google_model(spec: dict, pid: str) -> str:
    """A Google leg must declare exactly one model so that "which account this leg needs" can be determined."""
    models = spec.get("models")
    if not isinstance(models, dict) or len(models) != 1:
        raise OpsError(f"{pid}: a Google provider must declare exactly one model; unchanged")
    model = next(iter(models))
    if not isinstance(model, str) or not model:
        raise OpsError(f"{pid}: the model name must be a non-empty string; unchanged")
    return model


# --------------------------------------------------------------------------- candidate


def _apply_manifest(manifest: dict, raw: dict) -> tuple[int, int]:
    """Rewrite the four legs in place; return (provider change count, settings change count)."""
    providers = raw.get("providers")
    if not isinstance(providers, dict):
        raise OpsError("candidate lacks the providers mapping; unchanged")
    if RETIRED_GEMINI_PROVIDER in providers:
        raise OpsError(
            f"candidate still declares {RETIRED_GEMINI_PROVIDER}; CPA has retired Gemini, "
            "put Gemini 4 Hydrogen into the SeatMux unified execution targets; unchanged"
        )
    missing = [
        pid for pid in TARGET_PROVIDERS if not isinstance(providers.get(pid), dict)
    ]
    if missing:
        raise OpsError(f"candidate lacks the four migration providers: {', '.join(missing)}; unchanged")

    runtime_dir = _runtime_dir(manifest)
    client_env = runtime_dir / "client.env"
    if not client_env.is_file():
        raise OpsError("runtime/client.env does not exist; materialize first; unchanged")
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
            raise OpsError(f"{pid}: missing usage mapping; unchanged")
        if pid in CODEX_PROVIDERS:
            usage["format"] = "cpa_management"
            usage["path"] = CODEX_USAGE_PATH
            usage["auth_file"] = management_key
            if codex is not None:
                # The two Codex protocol legs share the same group="codex" and accounts mapping,
                # sharing account observation and session stickiness; with an old manifest without a codex section no prefix is fabricated.
                spec["cliproxy"] = {
                    "group": CODEX_GROUP,
                    "accounts": dict(codex["accounts"]),
                }
        else:
            window_map = usage.get("window_map")
            if not isinstance(window_map, dict) or not window_map:
                raise OpsError(f"{pid}: usage.window_map is missing; unchanged")
            model = _single_google_model(spec, pid)
            # Per-leg eligibility: enabled and the account has not excluded this leg's sole model.
            leg_accounts = {
                prefix: filename
                for prefix, filename in google_accounts.items()
                if model not in google_exclusions[prefix]
            }
            if not leg_accounts:
                raise OpsError(
                    f"{pid}: model {model} is excluded by all Google accounts, so this leg has no usable account; unchanged"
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
            # Replace usage as a whole; the old webui-password auth/auth_env is not kept --
            # otherwise the new runtime would use the old WebUI credential against the management endpoint.
            spec["usage"] = replacement
            # The gateway schema requires providers of the **same group** to share the same accounts; model exclusions make
            # the usable account sets of the two Google legs legitimately differ, so each leg uses its own
            # "group:model" namespace (the group is only a local affinity/quota-reading key and is not sent upstream).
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
        raise OpsError("settings must be a mapping; unchanged")
    env_files = settings.get("env_files")
    if env_files is None:
        legacy = settings.get("env_file")
        env_files = [] if not legacy else [legacy]
    if not isinstance(env_files, list) or any(
        not isinstance(item, str) or not item for item in env_files
    ):
        raise OpsError("settings.env_files must be a list of paths; unchanged")
    env_files = list(env_files)
    known = {_normalize_path(item) for item in env_files}
    changed_settings = 0
    if _normalize_path(str(client_env)) not in known:
        env_files.append(str(client_env))
        settings["env_files"] = env_files
        changed_settings = 1
    return changed_providers, changed_settings


def _atomic_replace(path: Path, text: str) -> None:
    """Temporary file in the same directory -> GatewayConfig validation -> os.replace."""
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
        raise OpsError("candidate write failed; the original candidate is unchanged") from None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def candidate(
    manifest_path: str | Path,
    candidate_path: str | Path,
    expected_sha: str,
) -> dict:
    """Explicit CAS rewrite of the candidate; the return value contains only the new SHA and counts."""
    manifest = load_manifest(manifest_path)
    expected = _expect_sha(expected_sha, "--expected-sha")
    path = Path(candidate_path)

    with candidate_lock(path):
        try:
            data = path.read_bytes()
        except OSError:
            raise OpsError("candidate file does not exist or is unreadable; unchanged") from None
        current = _sha256_bytes(data)
        if current != expected:
            raise OpsError(
                f"candidate CAS conflict: current sha256={current}, expected {expected}; unchanged"
            )
        try:
            raw = yaml.safe_load(data.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError):
            raise OpsError("candidate is not valid UTF-8 YAML; unchanged") from None
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise OpsError("candidate top level must be a mapping; unchanged")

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
    """Fixed private location of the checkpoint summary; never coincides with the public manifest."""
    output = Path(runtime_root).expanduser().resolve() / CHECKPOINT_FILENAME
    if output == Path(manifest_path).expanduser().resolve():
        raise OpsError("the --output of checkpoint must not point to the manifest")
    return output


def _run_helper(
    action: str,
    vault_root: Path,
    runtime_root: Path,
    output: Path,
    *,
    manifest_path: Path | None = None,
) -> None:
    """Call the stable CLI of the runtime helper; stdout/stderr are never echoed.

    The `--output` of `checkpoint` is the summary JSON: the caller must give the manifest path explicitly,
    and the output may only be `<runtime_root>/checkpoint.json`, to prevent the summary from overwriting the public manifest.
    """
    manifest_argument: str | None = None
    if action == "checkpoint":
        if manifest_path is None:
            raise OpsError("checkpoint must explicitly distinguish the manifest from the summary output")
        expected = _checkpoint_output(runtime_root, manifest_path)
        if Path(output).expanduser().resolve() != expected:
            raise OpsError("the --output of checkpoint must point to the runtime private summary")
        # The helper needs the public manifest to refresh config_sha256 when "only the management key line
        # was rewritten to bcrypt by CPA"; it must be passed alongside the private summary --output.
        manifest_argument = str(Path(manifest_path).expanduser().resolve())
    helper = _runtime_helper()
    if not helper.is_file():
        raise OpsError("runtime helper does not exist: staging/cpa_runtime.py")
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
        raise OpsTransientError(f"runtime {action} timed out; systemd may retry") from None
    except OSError:
        raise OpsTransientError(f"runtime {action} cannot start; check resources and permissions and retry") from None
    if proc.returncode == 75 or proc.returncode < 0:
        raise OpsTransientError(f"runtime {action} temporarily unavailable (exit code {proc.returncode}); systemd may retry")
    if proc.returncode != 0:
        raise OpsError(f"runtime {action} failed (exit code {proc.returncode}); check runtime auth and configuration before starting")


def _checkpoint_once(
    manifest_path: Path, vault_root: Path, runtime_root: Path
) -> None:
    """After checkpoint, accept only manifest updates that have a summary and are restricted; fixed fields must never drift.

    The summary is always written to `<runtime_root>/checkpoint.json`; missing fields/unparseable counts as failure.
    Configuration validity is checked by the helper against the vault-rebuilt configuration; this layer re-checks the full config hash.
    """
    output = _checkpoint_output(runtime_root, manifest_path)
    try:
        before = manifest_path.read_bytes()
    except OSError:
        raise OpsError("cannot read the manifest before checkpoint") from None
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
        raise OpsError("cannot read the manifest after checkpoint") from None
    current = load_manifest(manifest_path)
    if after != before:
        try:
            original = json.loads(before)
            summary = json.loads(output.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise OpsError("the checkpoint manifest change lacks a valid summary; check the helper") from None
        allowed = {"config_sha256", "config_secret_rotated", "config_refreshed_at",
                   "auth_identity_sha256", "codex"}
        changed = {key for key in original.keys() | current.keys()
                   if original.get(key) != current.get(key)}
        if not changed <= allowed or summary.get("manifest_refreshed") is not True:
            raise OpsError("checkpoint rewrote fixed manifest fields; restore a valid manifest")
        if "auth_identity_sha256" in changed or "codex" in changed:
            if not summary.get("adopted_codex") or summary.get("adopted_google"):
                raise OpsError("the checkpoint identity change is not a new Codex login; check the added auth")
            if "auth_identity_sha256" in changed:
                _expect_sha(current["auth_identity_sha256"], "auth_identity_sha256")
            if "codex" in changed:
                _manifest_codex(current, allow_empty=True)
        _verify_file(current, "config_path", "config_sha256")
    if not output.is_file():
        raise OpsError("checkpoint summary was not written to the runtime private directory")
    try:
        os.chmod(output, 0o600)
    except OSError:
        raise OpsError("cannot tighten checkpoint summary permissions") from None


def _verify_file(manifest: dict, path_field: str, sha_field: str) -> Path:
    value = manifest.get(path_field)
    sha = _expect_sha(manifest.get(sha_field), f"manifest.{sha_field}")
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise OpsError(f"manifest.{path_field} must be an absolute path")
    path = Path(value)
    if not path.is_file():
        raise OpsError(f"the file pointed to by manifest.{path_field} does not exist")
    if _sha256_file(path) != sha:
        raise OpsError(f"the sha256 of {path_field} does not match the manifest")
    return path


def _verify_manifest(manifest: dict, runtime_root: Path) -> tuple[Path, Path]:
    _manifest_port(manifest)
    if manifest.get("codex_mode") not in {"access_only", "full"}:
        raise OpsError("manifest.codex_mode value is invalid: access_only or full is allowed")
    if _runtime_dir(manifest) != runtime_root:
        raise OpsError("manifest.runtime_dir does not match --runtime-root")
    _expect_sha(manifest.get("auth_identity_sha256"), "manifest.auth_identity_sha256")
    _manifest_google(manifest, allow_empty=True)
    _manifest_codex(manifest, allow_empty=True)

    binary = _verify_file(manifest, "binary_path", "binary_sha256")
    config = _verify_file(manifest, "config_path", "config_sha256")
    if not os.access(binary, os.X_OK):
        raise OpsError("manifest.binary_path is not executable")
    return binary, config


def _private_env(runtime_root: Path) -> dict[str, str]:
    """Rebuild a minimal environment from scratch; do not inherit implicit entry points such as PGSTORE/GITSTORE/OBJECTSTORE."""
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
        raise OpsError("cannot create the private runtime directory") from None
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
        raise OpsError("cannot start the CPA runtime binary") from None


def _signal_owned_child(child: subprocess.Popen, sig: int) -> None:
    """Signal only the process group started by this wrapper (start_new_session=True)."""
    try:
        os.killpg(child.pid, sig)
    except (ProcessLookupError, PermissionError):
        with contextlib.suppress(OSError):
            child.kill() if sig == signal.SIGKILL else child.terminate()


def _owned_group_exists(pid: int) -> bool:
    """Probe only the process group of this start_new_session; unknown must not pose as reclamation complete."""
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        raise OpsError("cannot confirm the state of the managed own process group; stay disabled and check process permissions") from None
    return True


def _wait_owned_group(child: subprocess.Popen, timeout: float) -> bool:
    started = time.monotonic()
    while True:
        # poll also reclaims the group leader; the leader exiting does not mean the same-group descendants have exited.
        if child.poll() is not None and not _owned_group_exists(child.pid):
            return True
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            return False
        time.sleep(min(0.02, remaining))


def _terminate_child(child: subprocess.Popen, timeout: float) -> None:
    if not math.isfinite(timeout) or timeout < 0:
        raise OpsError("the managed process stop deadline must be a finite non-negative number of seconds")
    if child.poll() is not None and not _owned_group_exists(child.pid):
        return
    _signal_owned_child(child, signal.SIGTERM)
    if _wait_owned_group(child, timeout):
        return
    _signal_owned_child(child, signal.SIGKILL)
    if not _wait_owned_group(child, 2.0):
        raise OpsError("managed own process group reclamation incomplete; stay disabled, check the processes before starting")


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
    """Exclusive runtime: restore leftover snapshot -> materialize -> serve -> checkpoint."""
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

    # After a crash auth may be newer than the vault; never materialize first and roll back refresh_token.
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
                    raise OpsTransientError("same-group descendants remained after the CPA leader exited; attempting reclamation, not counted as success")
                break
            if stop.is_set():
                stopped = True
                break
            if time.monotonic() - last_checkpoint >= interval:
                last_checkpoint = time.monotonic()
                # A checkpoint exception and a controlled stop share the finally, ensuring only one round of reclamation runs.
                _checkpoint_once(manifest_path, vault, runtime)
            stop.wait(min(0.5, interval))
    finally:
        try:
            if child is not None and (child.poll() is None or _owned_group_exists(child.pid)):
                _terminate_child(child, terminate_timeout)
        finally:
            # Start, polling or termination exceptions must not leak the wrapper's host signal handlers.
            _restore_handlers(previous)

    # A normal exit (including a controlled stop on SIGTERM) must also write one checkpoint and again confirm
    # that the public manifest was not overwritten by the summary.
    _checkpoint_once(manifest_path, vault, runtime)
    if stopped:
        return 0
    # A child exit of 2 is not a deterministic validation failure of the wrapper; every non-zero child exit may be retried.
    return 0 if returncode in (None, 0) else 1


# --------------------------------------------------------------------------- CLI


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cpa_ops.py", description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    cand = subparsers.add_parser("candidate", help="rewrite the candidate configuration with an explicit CAS")
    cand.add_argument("--manifest", required=True)
    cand.add_argument("--candidate", required=True)
    cand.add_argument("--expected-sha", required=True)

    srv = subparsers.add_parser("serve", help="start the CPA runtime in managed mode")
    srv.add_argument("--manifest", required=True)
    srv.add_argument("--vault-root", required=True)
    srv.add_argument("--runtime-root", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "candidate":
            result = candidate(args.manifest, args.candidate, args.expected_sha)
            # Print only the new SHA and counts: no configuration, paths or any credentials.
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
