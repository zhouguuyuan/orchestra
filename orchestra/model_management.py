"""Safe candidate model configuration changes; the sole backend for manual frontend model editing.

Candidates and publication have separate boundaries:

  · Writes go only beside running configuration into `providers.candidate.yaml`(or an explicitly injected test path).
    Neither instance running configuration nor the loaded `GatewayConfig` in this process is
    changed; saving candidates never takes effect live.
  · Write a same-directory temporary file before each mutation, then validate in an independent subprocess using the current repository
    `GatewayConfig.load` and existing schema; never duplicate parsing rules or load candidates into the
    parent process, because the loader changes `os.environ`. Only after validation succeeds, `os.replace`
    atomically replace the candidate. Validation and disk failures leave the old candidate intact.
  · Clients return GET-provided sha256 revision (CAS); stale revision gives 409.
    An in-process thread lock and cross-process flock for the same candidate path (`candidate_lock`) serialize
    read-modify-write to prevent lost concurrent updates.
  · Expose only provider IDs / model names / alias targets, never raw YAML, base_url,
    environment values or accounts.

Publication is handled by `orchestra publish` with validation, backup and restart of this instance. This module saves candidates only:
no service restarts, ledger writes or secret access.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

import yaml

from .config import ConfigError, GatewayConfig, _parse_provider
from .core.candidates import outbound_for
from .providers import PROTOCOL_ANTHROPIC
from .targets import NATIVE_CHANNELS, ExecutionTarget, target_alias

# Only these two role pools permit ordered whole-member replacement. They are client entry aliases,
# not provider/model registries; this API neither adds/deletes models nor changes other aliases.
ROLE_POOL_ALIASES = ("agentos-superior", "agentos-subordinate")

# Candidates follow the selected instance, independently of source/install directories and old gateway staging.
from .service import default_home

DEFAULT_CANDIDATE_PATH = default_home() / "providers.candidate.yaml"

_LIMITS = {"provider": 128, "model": 256, "alias": 128, "target": 64}
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")

# Validation must reuse the current repository loader, but never run it in this process: `GatewayConfig.load`
# that would load the candidate `settings.env_file` into `os.environ` and contaminate the running gateway.
# Here use `-I -B` to start a bounded subprocess with the repository root explicitly in sys.path, avoiding
# stale editable mappings in the venv. Return only whitelisted codes, never raw exceptions.
_GATEWAY_ROOT = Path(__file__).resolve().parents[1]
_VALIDATION_TIMEOUT_S = 30.0

_VALIDATION_SCRIPT = r"""
import json
import sys

repo_root, candidate = sys.argv[1], sys.argv[2]
sys.path.insert(0, repo_root)


def emit(payload):
    sys.stdout.write(json.dumps(payload, separators=(",", ":")))
    sys.stdout.flush()


try:
    from orchestra.config import ConfigError, GatewayConfig
except Exception:
    emit({"ok": False, "code": "loader_unavailable"})
    raise SystemExit(0)

try:
    # Construct GatewayConfig only, reusing schema; never construct Gateway or initiate IO.
    GatewayConfig.load(candidate)
except ConfigError as exc:
    # Classify inside the subprocess only; raw exceptions never cross the process boundary.
    message = str(exc)
    if "cpa_antigravity" in message and "exactly 1 model" in message:
        code = "cpa_single_model"
    elif "no models declared" in message:
        code = "no_models"
    elif "At least one model_aliases entry" in message:
        code = "no_aliases"
    else:
        code = "invalid"
    emit({"ok": False, "code": code})
except Exception:
    emit({"ok": False, "code": "invalid"})
else:
    emit({"ok": True})
"""

# Whitelist: code -> (HTTP status, public message with an actionable next step). Messages expose no raw exception,
# source lines, file paths or configuration content.
_VALIDATION_FAILURES: dict[str, tuple[int, str]] = {
    "cpa_single_model": (
        422,
        "Candidate validation failed: usage.format='cpa_antigravity' requires exactly 1 model; "
        "split into independent model providers with the same cliproxy.group and retry",
    ),
    "no_models": (
        422,
        "Candidate validation failed: provider declares no models; add a model to that provider and retry",
    ),
    "no_aliases": (
        422,
        "Candidate validation failed: at least one model_aliases or groups entry is required; "
        "retain or add an alias/group and retry",
    ),
    "invalid": (
        422,
        "Candidate validation failed: configuration does not satisfy the gateway schema; "
        "check providers, models and model_aliases and retry",
    ),
}
_VALIDATION_UNAVAILABLE = (
    500,
    "Candidate validation unavailable: independent validator could not start or returned an invalid result; "
    "check the deployment environment and retry; the original candidate is unchanged",
)
_VALIDATION_TIMEOUT = (
    503,
    "Candidate validation timed out; retry later, with the original candidate unchanged",
)


class ModelConfigError(Exception):
    """Readable error carrying an HTTP status, translated directly into endpoint JSON detail."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _fail(status: int, detail: str) -> None:
    raise ModelConfigError(status, detail)


# --------------------------------------------------------------------------- Input validation


def _validate_name(kind: str, value: object) -> None:
    """Name constraints for models, aliases and providers.

    Providers must already exist (callers report unknown providers as 404). Reject only
    length, surrounding/internal whitespace, control characters and alias path separators; never normalize cleverly:
    silently trimming a name the user believes was saved is harder to diagnose than rejecting it.
    """
    limit = _LIMITS[kind]
    if not isinstance(value, str) or not value:
        _fail(422, f"{kind} must be a nonempty string")
    if len(value) > limit:
        _fail(422, f"{kind} length must not exceed {limit}")
    # Check controls first: newlines/tabs are also whitespace, but deserve the more precise reason.
    if _CONTROL_CHARS.search(value):
        _fail(422, f"{kind} must not contain control characters")
    if value != value.strip() or any(ch.isspace() for ch in value):
        _fail(422, f"{kind} must not contain whitespace")
    if kind == "alias" and ("/" in value or "\\" in value):
        _fail(422, "alias must not contain / or \\")


def _validate_revision(value: object) -> str:
    if not isinstance(value, str) or not _HEX64.fullmatch(value):
        _fail(422, "revision must be a 64-character lowercase hexadecimal sha256")
    return value


# --------------------------------------------------------------------------- Read-only view


def running_snapshot(cfg: GatewayConfig) -> dict:
    """Build a non-secret snapshot of running configuration loaded at process startup.

    The snapshot remains fixed for the process lifetime (no hot YAML reload), so callers can
    calculate it once and pass it to `describe()` for differences.
    """
    snapshot: dict[str, Any] = {
        "providers": [
            {"id": pid, "models": sorted(spec.models)}
            for pid, spec in sorted(cfg.providers.items())
        ],
        "aliases": {
            name: [
                {"provider": pid, "model": model}
                for pid, model in alias.targets
            ]
            for name, alias in sorted(cfg.aliases.items())
            if name not in cfg.derived_aliases
        },
    }
    if cfg.execution_targets:
        # ExecutionTarget.to_dict() is the shared catalog public serialization contract; ID sorting
        # stabilizes presentation only, never changes ordered pool-member semantics.
        snapshot["execution_targets"] = [
            cfg.execution_targets[target_id].to_dict()
            for target_id in sorted(cfg.execution_targets)
        ]
        snapshot["model_pools"] = {
            name: list(cfg.model_pools[name])
            for name in sorted(cfg.model_pools)
        }
    snapshot["native_claude_bridge"] = cfg.settings.get("native_claude_bridge") is True
    if cfg.backend_plugins:
        snapshot['backend_plugins'] = {name: {'enabled': enabled} for name, enabled in cfg.backend_plugins.items()}
    return snapshot


def _parse_target(raw: object) -> tuple[str, str] | None:
    """Parse alias targets, accepting config.py `provider/model` strings as well as mappings."""
    if isinstance(raw, str) and "/" in raw:
        provider, model = raw.split("/", 1)
        if provider and model:
            return provider, model
        return None
    if isinstance(raw, dict):
        provider, model = raw.get("provider"), raw.get("model")
        if isinstance(provider, str) and isinstance(model, str) and provider and model:
            return provider, model
    return None


def _target_matches(raw: object, provider: str, model: str) -> bool:
    return _parse_target(raw) == (provider, model)


def _extract_providers(raw: dict) -> list[dict]:
    providers = raw.get("providers")
    if not isinstance(providers, dict):
        return []
    out: list[dict] = []
    for pid in sorted(providers, key=str):
        spec = providers[pid]
        models = spec.get("models") if isinstance(spec, dict) else None
        names = sorted(str(name) for name in models) if isinstance(models, dict) else []
        out.append({"id": str(pid), "models": names})
    return out


def _extract_aliases(raw: dict) -> dict[str, list[dict]]:
    aliases = raw.get("model_aliases")
    if not isinstance(aliases, dict):
        return {}
    out: dict[str, list[dict]] = {}
    for name in sorted(aliases, key=str):
        targets = aliases[name]
        rows: list[dict] = []
        if isinstance(targets, list):
            for target in targets:
                parsed = _parse_target(target)
                if parsed is not None:
                    rows.append({"provider": parsed[0], "model": parsed[1]})
        out[str(name)] = rows
    return out


def _extract_execution_targets(raw: dict) -> list[dict] | None:
    """Serialize raw target identities through ``ExecutionTarget.to_dict``.

    This deliberately does not call ``GatewayConfig.load``: loading a candidate in
    the parent process would import its env file into ``os.environ``.  The isolated
    loader remains the write-time schema check; GET only needs the public target
    shape and must stay side-effect free.
    """
    targets = raw.get("execution_targets")
    if not isinstance(targets, dict):
        return None
    out: list[dict] = []
    for target_id in sorted(targets, key=str):
        spec = targets[target_id]
        if not isinstance(spec, dict):
            return None
        agent = spec.get("agent")
        gateway = spec.get("gateway")
        model = spec.get("model")
        account = spec.get("account")
        provider = spec.get("provider")
        if not (
            isinstance(target_id, str)
            and isinstance(agent, str)
            and isinstance(gateway, str)
            and isinstance(model, str)
            and isinstance(account, dict)
            and isinstance(account.get("mode"), str)
            and (account.get("ref") is None or isinstance(account.get("ref"), str))
            and (provider is None or isinstance(provider, str))
        ):
            return None
        target = ExecutionTarget(
            id=target_id,
            agent=agent,
            gateway=gateway,
            model=model,
            account_mode=account["mode"],
            account_ref=account.get("ref"),
            provider=provider,
            capabilities=((("native_session", "native_task") if agent in {"claude_code", "gemini_cli"} else ("native_session",))
                          if gateway in NATIVE_CHANNELS else
                          ("responses", "native_session") if agent == "codex" else
                          ("messages",) if agent == "claude_code" else ("native_task",)),
            alias=target_alias(target_id) if provider is not None else None,
        )
        out.append(target.to_dict())
    return out


def _extract_model_pools(raw: dict) -> dict[str, list[str]] | None:
    pools = raw.get("model_pools")
    if not isinstance(pools, dict):
        return None
    out: dict[str, list[str]] = {}
    for name in sorted(pools, key=str):
        ids = pools[name]
        if not isinstance(name, str) or not isinstance(ids, list):
            return None
        if any(not isinstance(item, str) or not item for item in ids):
            return None
        out[name] = list(ids)
    return out


def _diff(running: dict, candidate: dict) -> dict:
    """Running versus candidate: report changed names only, for unpublished dashboard differences."""
    running_providers = {
        row["id"]: set(row["models"])
        for row in running.get("providers", [])
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    candidate_providers = {
        row["id"]: set(row["models"])
        for row in candidate.get("providers", [])
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    providers: list[dict] = []
    for pid in sorted(set(running_providers) | set(candidate_providers)):
        added = sorted(candidate_providers.get(pid, set()) - running_providers.get(pid, set()))
        removed = sorted(running_providers.get(pid, set()) - candidate_providers.get(pid, set()))
        if added or removed:
            providers.append({"id": pid, "added": added, "removed": removed})

    # Alias order is load-bearing: role pools route in list order, so set comparison is invalid.
    # Swapping two members leaves added/removed empty; the old implementation silently lost that change.
    # Preserve legacy added/removed fields and add reordered with ordered
    # before/after values containing only provider/model, never configuration bodies or secrets.
    running_aliases = {
        name: tuple((row["provider"], row["model"]) for row in rows)
        for name, rows in running.get("aliases", {}).items()
        if isinstance(rows, list)
    }
    candidate_aliases = {
        name: tuple((row["provider"], row["model"]) for row in rows)
        for name, rows in candidate.get("aliases", {}).items()
        if isinstance(rows, list)
    }
    aliases: list[dict] = []
    for name in sorted(set(running_aliases) | set(candidate_aliases)):
        before = running_aliases.get(name, ())
        after = candidate_aliases.get(name, ())
        before_set = set(before)
        after_set = set(after)
        added = sorted(after_set - before_set)
        removed = sorted(before_set - after_set)
        # A pure reorder preserves both member set and multiplicity while changing sequence.
        reordered = sorted(before) == sorted(after) and before != after
        if before != after:
            aliases.append(
                {
                    "name": name,
                    "added": [{"provider": p, "model": m} for p, m in added],
                    "removed": [{"provider": p, "model": m} for p, m in removed],
                    "reordered": reordered,
                    "before": [{"provider": p, "model": m} for p, m in before],
                    "after": [{"provider": p, "model": m} for p, m in after],
                }
            )

    # The unified catalog is distinct from aliases: gateway/model/account target changes cannot rely on
    # derived alias provider/model comparison, which would silently miss account or executor changes.
    target_changes: list[dict] = []
    running_target_rows = running.get("execution_targets")
    candidate_target_rows = candidate.get("execution_targets")
    running_targets = {
        row["id"]: row
        for row in (running_target_rows if isinstance(running_target_rows, list) else [])
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    candidate_targets = {
        row["id"]: row
        for row in (candidate_target_rows if isinstance(candidate_target_rows, list) else [])
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    for target_id in sorted(set(running_targets) | set(candidate_targets)):
        before = running_targets.get(target_id)
        after = candidate_targets.get(target_id)
        if before == after:
            continue
        changed: dict[str, dict] = {}
        for field in sorted(set((before or {})) | set((after or {}))):
            old, new = (before or {}).get(field), (after or {}).get(field)
            if old != new:
                changed[field] = {"before": old, "after": new}
        target_changes.append(
            {"id": target_id, "before": before, "after": after, "changed": changed}
        )

    # Canonical pools contain target IDs; retain order and explicitly report additions/removals/reordering.
    pool_changes: list[dict] = []
    running_pools = running.get("model_pools")
    candidate_pools = candidate.get("model_pools")
    if isinstance(running_pools, dict) or isinstance(candidate_pools, dict):
        running_pools = running_pools if isinstance(running_pools, dict) else {}
        candidate_pools = candidate_pools if isinstance(candidate_pools, dict) else {}
        for name in sorted(set(running_pools) | set(candidate_pools)):
            before = tuple(running_pools.get(name, ()))
            after = tuple(candidate_pools.get(name, ()))
            if before == after:
                continue
            before_set, after_set = set(before), set(after)
            pool_changes.append(
                {
                    "name": name,
                    "added": sorted(after_set - before_set),
                    "removed": sorted(before_set - after_set),
                    "reordered": sorted(before) == sorted(after) and before != after,
                    "before": list(before),
                    "after": list(after),
                }
            )

    result = {"providers": providers, "aliases": aliases}
    # Keep legacy response contracts minimal; canonical fields appear only when either side has them.
    if isinstance(running.get("execution_targets"), list) or isinstance(
        candidate.get("execution_targets"), list
    ):
        result["execution_targets"] = target_changes
    if isinstance(running.get("model_pools"), dict) or isinstance(
        candidate.get("model_pools"), dict
    ):
        result["model_pools"] = pool_changes
    plugin_changes = []
    before_plugins, after_plugins = running.get('backend_plugins') or {}, candidate.get('backend_plugins') or {}
    for name in sorted(set(before_plugins) | set(after_plugins)):
        before, after = before_plugins.get(name, {}).get('enabled', True), after_plugins.get(name, {}).get('enabled', True)
        if before != after:
            plugin_changes.append({'id': name, 'before': before, 'after': after})
    if before_plugins or after_plugins:
        result['backend_plugins'] = plugin_changes
    bridge_changed = bool(running.get("native_claude_bridge")) != bool(candidate.get("native_claude_bridge"))
    if bridge_changed:
        result["native_claude_bridge"] = {"before": bool(running.get("native_claude_bridge")),
                                          "after": bool(candidate.get("native_claude_bridge"))}
    result["changed"] = bool(providers or aliases or target_changes or pool_changes or plugin_changes or bridge_changed)
    return result


# --------------------------------------------------------------------------- Isolated validation


def _validate_candidate_with_loader(path: Path) -> None:
    """Use the current repository `GatewayConfig.load` in an independent subprocess to validate candidates.

    The parent must never call `GatewayConfig.load(candidate)`because the loader writes `settings.env_file`
    into this process `os.environ` and would contaminate the running gateway through validation. The child emits only
    one whitelisted code; never read or return stderr, raw exceptions or configuration content.
    """
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                _VALIDATION_SCRIPT,
                str(_GATEWAY_ROOT),
                str(path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_VALIDATION_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ModelConfigError(*_VALIDATION_TIMEOUT) from None
    except OSError:
        raise ModelConfigError(*_VALIDATION_UNAVAILABLE) from None

    if proc.returncode != 0:
        raise ModelConfigError(*_VALIDATION_UNAVAILABLE)
    try:
        result = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ModelConfigError(*_VALIDATION_UNAVAILABLE) from None
    if not isinstance(result, dict):
        raise ModelConfigError(*_VALIDATION_UNAVAILABLE)

    if result.get("ok") is True and set(result) == {"ok"}:
        return
    code = result.get("code")
    if result.get("ok") is False and isinstance(code, str) and code in _VALIDATION_FAILURES:
        raise ModelConfigError(*_VALIDATION_FAILURES[code])
    raise ModelConfigError(*_VALIDATION_UNAVAILABLE)


# --------------------------------------------------------------------------- Write locks


_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    """Share one in-process lock per candidate path, combined with cross-process flock."""
    key = str(Path(path).resolve())
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
    return lock


@contextlib.contextmanager
def candidate_lock(path: str | Path):
    """Cross-process candidate transaction lock covering read/revision/check/validate/replace.

    The lock file is fixed in the same directory as `<candidate.name>.lock` with mode 0600; no additional
    registry is introduced. CPA prepare can reuse it to protect the same candidate path.
    """
    resolved = Path(path).resolve()
    lock_path = resolved.with_name(resolved.name + ".lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        raise ModelConfigError(
            500, "Cannot create candidate lock file; check directory permissions and retry"
        ) from None
    try:
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            raise ModelConfigError(
                500, "Cannot acquire candidate lock; retry later"
            ) from None
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


# --------------------------------------------------------------------------- Storage


class ModelCandidateStore:
    """Read-only candidate YAML view with CAS-protected edits.

    :param path: Candidate path, defaulting beside running configuration in `providers.candidate.yaml`
    :param source_path: `GatewayConfig.source_path`(running configuration). If no candidate exists,
        use that read-only baseline for display/editing without ever writing back to it.
    """

    def __init__(
        self,
        path: str | Path | None = None,
        source_path: str | Path | None = None,
    ) -> None:
        self.source_path = Path(source_path) if source_path else None
        self.path = (Path(path) if path is not None else
                     self.source_path.with_name("providers.candidate.yaml") if self.source_path else
                     DEFAULT_CANDIDATE_PATH)

    # ---------------------------------------------------------------- Reading

    def _read_bytes(self) -> tuple[bytes, bool]:
        """Return (bytes, whether sourced from running configuration).

        When no candidate exists, initialize read-only from `source_path` ; GET and polling never write to disk.
        """
        try:
            return self.path.read_bytes(), False
        except FileNotFoundError:
            pass
        except OSError:
            # Whitelisted messages: raw exceptions may expose internal paths or permission details.
            raise ModelConfigError(
                500, "Cannot read candidate configuration; check file permissions and disk, then retry"
            ) from None
        if self.source_path is None:
            raise ModelConfigError(
                503, "Candidate configuration is absent and this process has no source configuration for initialization"
            )
        try:
            return self.source_path.read_bytes(), True
        except OSError:
            raise ModelConfigError(
                500, "Cannot read running configuration; check file permissions and retry"
            ) from None

    @staticmethod
    def _parse(data: bytes) -> dict:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ModelConfigError(
                422, "Candidate configuration is not UTF-8; save it as UTF-8 and retry"
            ) from None
        try:
            raw = yaml.safe_load(text)
        except yaml.YAMLError:
            # Never return raw PyYAML errors, which may expose source lines containing base_url/token.
            raise ModelConfigError(
                422, "Cannot parse candidate YAML; check indentation, anchors and quotes, then retry"
            ) from None
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ModelConfigError(422, "Candidate configuration root must be a mapping")
        return raw

    def describe(self, running: dict) -> dict:
        """Return the non-secret view shared by dashboard and write endpoints."""
        data, from_live = self._read_bytes()
        revision = hashlib.sha256(data).hexdigest()
        try:
            raw = self._parse(data)
        except ModelConfigError as exc:
            return {
                "revision": revision,
                "running": running,
                "candidate": None,
                "diff": None,
                "candidate_error": exc.detail,
                "candidate_initialized_from_live": from_live,
            }
        candidate = {
            "providers": _extract_providers(raw),
            "aliases": _extract_aliases(raw),
            "native_claude_bridge": isinstance(raw.get("settings"), dict) and raw["settings"].get("native_claude_bridge") is True,
        }
        if "execution_targets" in raw:
            candidate["execution_targets"] = _extract_execution_targets(raw)
        if "model_pools" in raw:
            candidate["model_pools"] = _extract_model_pools(raw)
        if 'backend_plugins' in raw:
            candidate['backend_plugins'] = raw['backend_plugins']
        return {
            "revision": revision,
            "running": running,
            "candidate": candidate,
            "diff": _diff(running, candidate),
            "candidate_error": None,
            "candidate_initialized_from_live": from_live,
        }

    def set_native_bridge(self, running: dict, enabled: object, revision: object) -> dict:
        """Write only an explicit candidate bridge switch; no plugin installation, authentication or model tasks."""
        if type(enabled) is not bool:
            _fail(422, "enabled must be a boolean")
        with _lock_for(self.path), candidate_lock(self.path):
            raw = self._begin_write(revision)
            settings = raw.get("settings") or {}
            if not isinstance(settings, dict):
                _fail(422, "settings must be a mapping")
            raw["settings"] = {**settings, "native_claude_bridge": enabled}
            self._commit(raw)
        return self.describe(running)

    def set_backend_plugin(self, running: dict, plugin: object, enabled: object, revision: object) -> dict:
        """Register supported backend enable/disable candidates only; never manage external services or copy account credentials."""
        if plugin != "seatmux" or type(enabled) is not bool:
            _fail(422, "Only seatmux and boolean enabled are supported")
        with _lock_for(self.path), candidate_lock(self.path):
            raw = self._begin_write(revision)
            if enabled and not isinstance(raw.get("external_sub"), dict):
                _fail(422, "Explicitly configure the independent SeatMux external_sub installation path first; never auto-install or guess credential directories")
            plugins = raw.get("backend_plugins") or {}
            if not isinstance(plugins, dict):
                _fail(422, "backend_plugins must be a mapping")
            raw["backend_plugins"] = {**plugins, "seatmux": {"enabled": enabled}}
            self._commit(raw)
        return self.describe(running)

    # ---------------------------------------------------------------- Writing

    def _begin_write(self, revision: object) -> dict:
        """Check CAS and parse; caller must already hold the path lock."""
        wanted = _validate_revision(revision)
        data, _ = self._read_bytes()
        current = hashlib.sha256(data).hexdigest()
        if wanted != current:
            _fail(
                409,
                "Candidate revision conflict: another writer changed the candidate; refresh and retry",
            )
        return self._parse(data)

    def _providers(self, raw: dict) -> dict:
        providers = raw.get("providers")
        if not isinstance(providers, dict):
            _fail(422, "Candidate configuration lacks a providers mapping")
        return providers

    def add(
        self,
        running: dict,
        provider: object,
        model: object,
        alias: object,
        revision: object,
    ) -> dict:
        """Add {provider, model}and connect an alias as its explicit consumer.

        Aliases may be new or existing, with deduplicated append.
        Never automatically add a new model to existing Superior/Subordinate pools.
        """
        _validate_name("provider", provider)
        _validate_name("model", model)
        _validate_name("alias", alias)
        assert isinstance(provider, str) and isinstance(model, str) and isinstance(alias, str)

        with _lock_for(self.path), candidate_lock(self.path):
            raw = self._begin_write(revision)
            providers_raw = self._providers(raw)
            spec_raw = providers_raw.get(provider)
            if spec_raw is None:
                _fail(404, f"Unknown provider:{provider}")
            if not isinstance(spec_raw, dict):
                _fail(422, f"provider {provider} configuration is not a mapping")

            models_raw = spec_raw.get("models")
            if models_raw is not None and not isinstance(models_raw, dict):
                _fail(422, f"provider {provider} models must be a mapping")
            models = (
                {} if models_raw is None else dict(models_raw)
            )
            if model in models:
                _fail(409, f"Model already exists:{provider}/{model}")

            aliases_raw = raw.get("model_aliases")
            if aliases_raw is not None and not isinstance(aliases_raw, dict):
                _fail(422, "Candidate model_aliases must be a mapping")
            aliases = (
                {} if aliases_raw is None else dict(aliases_raw)
            )
            # Loader derives pool/target aliases from the canonical catalog; manually writing the same
            # alias makes ownership ambiguous and must be rejected before copy-on-write.
            derived_aliases: set[str] = set()
            pools_raw = raw.get("model_pools")
            if isinstance(pools_raw, dict):
                derived_aliases.update(
                    name for name in pools_raw if isinstance(name, str)
                )
            targets_declared = raw.get("execution_targets")
            if isinstance(targets_declared, dict):
                for target_id, target_spec in targets_declared.items():
                    if (
                        isinstance(target_id, str)
                        and isinstance(target_spec, dict)
                        and target_spec.get("provider") is not None
                    ):
                        derived_aliases.add(target_alias(target_id))
            if alias in derived_aliases:
                _fail(409, f"alias {alias} is derived from the unified execution catalog and cannot be written manually")

            targets_raw = aliases.get(alias)
            if targets_raw is not None:
                if not isinstance(targets_raw, list):
                    _fail(422, f"alias {alias} targets must be a list")
                if any(
                    _target_matches(item, provider, model)
                    for item in targets_raw
                ):
                    _fail(409, f"alias {alias} already points to {provider}/{model}")

            # Perform copy-on-write and structural updates only after every duplicate check passes.
            # YAML anchors may share a mapping/list across providers/aliases; copy only
            # the selected layer, leaving unselected pools and channels on original objects and values.
            providers = dict(providers_raw)
            raw["providers"] = providers
            spec = dict(spec_raw)
            providers[provider] = spec
            spec["models"] = models
            raw["model_aliases"] = aliases

            models[model] = {}
            if targets_raw is None:
                aliases[alias] = [{"provider": provider, "model": model}]
            else:
                targets = list(targets_raw)
                targets.append({"provider": provider, "model": model})
                aliases[alias] = targets

            self._commit(raw)
        return self.describe(running)

    def delete(
        self,
        running: dict,
        provider: object,
        model: object,
        revision: object,
    ) -> dict:
        """Delete the specified provider/model and remove its references from all aliases.

        Delete empty aliases; if this leaves no legal model/alias,
        `GatewayConfig.load` reject with 422 and preserve candidate bytes.
        Match provider ID exactly; other providers with the same model name remain unaffected.
        """
        _validate_name("provider", provider)
        _validate_name("model", model)
        assert isinstance(provider, str) and isinstance(model, str)

        with _lock_for(self.path), candidate_lock(self.path):
            raw = self._begin_write(revision)
            providers_raw = self._providers(raw)
            spec_raw = providers_raw.get(provider)
            if spec_raw is None:
                _fail(404, f"Unknown provider:{provider}")
            if not isinstance(spec_raw, dict):
                _fail(422, f"provider {provider} configuration is not a mapping")
            models_raw = spec_raw.get("models")
            if not isinstance(models_raw, dict) or model not in models_raw:
                _fail(404, f"Model does not exist:{provider}/{model}")

            aliases_raw = raw.get("model_aliases")
            if aliases_raw is not None and not isinstance(aliases_raw, dict):
                _fail(422, "Candidate model_aliases must be a mapping")

            # execution_targets are catalog identity references, unlike ordinary aliases:
            # deleting them alongside models would leave targets referencing missing models and
            # fail later at publication with an ambiguous schema error.
            targets_declared = raw.get("execution_targets")
            if isinstance(targets_declared, dict):
                refs = sorted(
                    target_id
                    for target_id, target_spec in targets_declared.items()
                    if isinstance(target_spec, dict)
                    and target_spec.get("provider") == provider
                    and target_spec.get("model") == model
                )
                if refs:
                    _fail(
                        409,
                        f"Model {provider}/{model} is still referenced by unified execution targets:{', '.join(refs)};"
                        "remove or retarget that target first, then retry",
                    )

            # As with add, copy only nodes actually changed; other references sharing anchors remain intact.
            providers = dict(providers_raw)
            raw["providers"] = providers
            spec = dict(spec_raw)
            providers[provider] = spec
            models = dict(models_raw)
            spec["models"] = models
            del models[model]

            if aliases_raw is not None:
                aliases = dict(aliases_raw)
                raw["model_aliases"] = aliases
                for name in list(aliases.keys()):
                    targets = aliases[name]
                    if not isinstance(targets, list):
                        _fail(422, f"alias {name} targets must be a list")
                    kept = [
                        item
                        for item in targets
                        if not _target_matches(item, provider, model)
                    ]
                    if len(kept) == len(targets):
                        continue  # Unselected: preserve the original shared list without rewriting it.
                    if kept:
                        aliases[name] = kept
                    else:
                        del aliases[name]

            self._commit(raw)
        return self.describe(running)

    def add_execution_target(self, running: dict, target_id: object,
                             target: object, revision: object) -> dict:
        """Register public execution targets using existing candidate lock, CAS and isolated loader; accept no authentication material."""
        _validate_name("target", target_id)
        if not isinstance(target, dict) or set(target) != {"agent", "gateway", "model", "account", "provider"}:
            _fail(422, "target must contain exactly agent/gateway/model/account/provider; credentials are forbidden")
        with _lock_for(self.path), candidate_lock(self.path):
            raw = self._begin_write(revision)
            declared = raw.get("execution_targets") or {}
            if not isinstance(declared, dict):
                _fail(422, "execution_targets must be a mapping")
            if target_id in declared:
                _fail(409, "Execution target ID already exists; existing targets are never overwritten")
            raw["execution_targets"] = {**declared, target_id: target}
            raw.setdefault("model_pools", {})
            self._commit(raw)
        return self.describe(running)

    def replace_pool(
        self,
        running: dict,
        pool: object,
        targets: object,
        revision: object,
    ) -> dict:
        """Replace the entire ordered member sequence of one role-pool alias.

        Allow only `agentos-superior` / `agentos-subordinate` the two role pools:
          · Do not add/delete provider models; point only to models already registered in candidates;
          · Never change the other pool, other aliases, provider definitions or running configuration;
          · Targets must exist and accept Anthropic via native adapter, protocols endpoint or explicit translation;
            reuse runtime outbound_for protocol criteria without bypassing capability or spending gates;
          · Require nonempty unique members; an empty-list 422 prevents removal of the last member.
        """
        if not isinstance(pool, str) or not pool:
            _fail(422, "pool must be a nonempty string")
        if pool not in ROLE_POOL_ALIASES:
            _fail(404, f"Unknown model pool:{pool}")
        if not isinstance(targets, list) or not targets:
            _fail(422, "targets must be a nonempty ordered list")

        with _lock_for(self.path), candidate_lock(self.path):
            raw = self._begin_write(revision)

            pools_raw = raw.get("model_pools")
            if (isinstance(pools_raw, dict) and pool in pools_raw
                    or (isinstance(raw.get("execution_targets"), dict)
                        and all(isinstance(item, str) for item in targets)
                        and pool not in (raw.get("model_aliases") or {}))):
                # Create/edit canonical pools without implicitly migrating existing legacy aliases.
                if not isinstance(targets, list) or not targets:
                    _fail(422, "targets must be a nonempty ordered target-ID list")
                for index, item in enumerate(targets):
                    if not isinstance(item, str) or not item:
                        _fail(422, f"targets[{index}] must be an execution_targets ID")
                if len(set(targets)) != len(targets):
                    _fail(422, "targets contains duplicate target IDs")
                declared = raw.get("execution_targets")
                if not isinstance(declared, dict):
                    _fail(422, "Candidate lacks execution_targets; unified pool cannot be edited")
                for item in targets:
                    if item not in declared:
                        _fail(404, f"Unknown execution target:{item}")
                pools = dict(pools_raw or {})
                pools[pool] = list(targets)
                raw["model_pools"] = pools
                self._commit(raw)
                return self.describe(running)

            providers_raw = self._providers(raw)
            normalized: list[tuple[str, str]] = []
            seen: set[tuple[str, str]] = set()
            for index, target in enumerate(targets):
                if not isinstance(target, dict) or set(target.keys()) != {"provider", "model"}:
                    _fail(422, f"targets[{index}] must contain exactly provider and model")
                provider, model = target["provider"], target["model"]
                _validate_name("provider", provider)
                _validate_name("model", model)
                assert isinstance(provider, str) and isinstance(model, str)
                pair = (provider, model)
                if pair in seen:
                    _fail(422, f"targets contains a duplicate member:{provider}/{model}")
                seen.add(pair)
                normalized.append(pair)

            aliases_raw = raw.get("model_aliases")
            if not isinstance(aliases_raw, dict):
                if aliases_raw is None:
                    _fail(404, f"Unknown model pool:{pool}")
                _fail(422, "Candidate model_aliases must be a mapping")
            if pool not in aliases_raw:
                _fail(404, f"Unknown model pool:{pool}")
            if not isinstance(aliases_raw[pool], list):
                _fail(422, f"Model pool {pool} configuration must be a list")

            # Validate every target exists in candidates before any structural write.
            for provider, model in normalized:
                spec_raw = providers_raw.get(provider)
                if spec_raw is None:
                    _fail(404, f"Unknown provider:{provider}")
                if not isinstance(spec_raw, dict):
                    _fail(422, f"provider {provider} configuration is not a mapping")
                models_raw = spec_raw.get("models")
                if not isinstance(models_raw, dict) or model not in models_raw:
                    _fail(404, f"Model does not exist:{provider}/{model}")
                try:
                    spec = _parse_provider(provider, spec_raw)
                except (ConfigError, KeyError, TypeError, ValueError, OverflowError):
                    # Return only whitelisted messages, as the isolated loader does; exceptions may expose sensitive candidate values.
                    raise ModelConfigError(
                        422,
                        f"provider {provider} configuration is invalid; check models, usage and numeric fields, then retry",
                    ) from None
                if outbound_for(spec, PROTOCOL_ANTHROPIC) is None:
                    _fail(
                        422,
                        f"provider {provider} does not support Anthropic; requires an anthropic adapter,"
                        "native protocols.anthropic endpoint or explicit translate: true",
                    )

            # Copy-on-write replaces only this target-pool list, preserving other alias objects and values.
            # YAML anchors may share one list across aliases; never append/clear it in place.
            aliases = dict(aliases_raw)
            raw["model_aliases"] = aliases
            aliases[pool] = [
                {"provider": provider, "model": model}
                for provider, model in normalized
            ]

            self._commit(raw)
        return self.describe(running)

    # ---------------------------------------------------------------- Atomic persistence

    def _commit(self, raw: dict) -> None:
        text = yaml.safe_dump(
            raw,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
            width=120,
        )
        self._validate_and_replace(text)

    def _validate_and_replace(self, text: str) -> None:
        """Temporary file → GatewayConfig.load validation → atomic os.replace.

        The exact bytes validated are persisted; failures delete only this operation temporary file,
        leaving every original candidate byte unchanged. Temporary files use 0600 even though candidates
        contain no keys by invariant, protecting against future accidental credential additions.
        """
        parent = self.path.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise ModelConfigError(
                500, "Cannot create candidate directory; check path permissions and retry"
            ) from None

        tmp: tempfile.NamedTemporaryFile | None = None
        tmp_path: Path | None = None
        try:
            tmp = tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(parent),
                prefix=".providers-candidate-",
                suffix=".yaml",
                delete=False,
            )
            tmp_path = Path(tmp.name)
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.chmod(tmp_path, 0o600)

            _validate_candidate_with_loader(tmp_path)

            os.replace(tmp_path, self.path)
            tmp_path = None
        except ModelConfigError:
            raise
        except OSError:
            raise ModelConfigError(
                500, "Cannot write candidate; check disk space and directory permissions, then retry"
            ) from None
        finally:
            if tmp is not None and not tmp.closed:
                with contextlib.suppress(OSError):
                    tmp.close()
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()


__all__ = [
    "DEFAULT_CANDIDATE_PATH",
    "ModelCandidateStore",
    "ModelConfigError",
    "ROLE_POOL_ALIASES",
    "candidate_lock",
    "running_snapshot",
]
