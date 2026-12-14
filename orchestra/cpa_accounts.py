"""Mirror CPA auth-files into gateway account pools, with a constrained manual overlay.

CPA is the account source of truth: newly available accounts enter the gateway on the next sync;
deleted or disabled accounts leave on sync and must never remain as stale pool members.

Three hard constraints:

1. Addressability is required. Gateway requests use prefix/model. When a newly signed-in Codex account lacks a prefix,
   register the prefix derived by the same rule as materialize through CPA's native credentials/fields API,
   then admit it only after persistence succeeds. Never rewrite OAuth files locally or rely on restarts/file watchers.
2. Manual mappings remain subject to eligibility. Neither cliproxy.accounts nor manual overlays can revive
   deleted/disabled accounts, mismatched providers, or accounts excluding the requested model.
   If the management API is unreachable, retain the last successful sync and explicitly mark it stale.
3. Fail closed without clearing the pool. A failed group sync retains its previous mirror and records a group status
   for /admin/cpa-accounts; network errors do not establish that accounts were deleted.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

# Match config.py's cliproxy prefix constraints; keep this copy separate to avoid circular imports.
_PREFIX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
CACHE_VERSION = 1
MANUAL_VERSION = 1


class CpaAccountsError(ValueError):
    """Invalid mirror/manual-overlay input, with actionable messages identifying what to fix."""


@dataclass(frozen=True)
class CpaAuthFile:
    """One authentication-file entry from management API files[]."""

    filename: str
    provider: str
    disabled: bool


@dataclass(frozen=True)
class AuthMeta:
    """Routing metadata read from runtime auth JSON."""

    prefix: str
    excluded_models: frozenset[str]


def _basename(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if value in (".", "..") or "/" in value or "\\" in value:
        return None
    return value


def parse_inventory(payload: Any) -> list[CpaAuthFile]:
    """Parse /v0/management/auth-files into a file inventory.

    Accept ordinary files only. runtime_only entries have no persisted file and cannot provide stable mapping keys,
    so skip them. Fail closed on malformed inventory rather than deleting accounts based on a partial listing.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("files"), list):
        raise CpaAccountsError("CPA auth-files response is missing a files list")
    out: list[CpaAuthFile] = []
    seen: set[str] = set()
    for index, item in enumerate(payload["files"]):
        if not isinstance(item, dict):
            raise CpaAccountsError(f"CPA auth-files[{index}] is not a mapping")
        if item.get("runtime_only") is True:
            continue
        filename = _basename(item.get("name") if item.get("name") is not None
                             else item.get("id"))
        if filename is None:
            raise CpaAccountsError(f"CPA auth-files[{index}] is missing a valid filename")
        if filename in seen:
            raise CpaAccountsError(f"CPA auth-files contains duplicate file {filename!r}")
        seen.add(filename)
        provider = item.get("provider") if item.get("provider") is not None else item.get("type")
        if not isinstance(provider, str) or not provider:
            provider = ""
        out.append(CpaAuthFile(
            filename=filename,
            provider=provider,
            disabled=item.get("disabled") is True,
        ))
    return out


def read_auth_meta(auth_dir: str | Path, filename: str) -> AuthMeta | None:
    """Read prefix and excluded_models from runtime auth JSON.

    Return None for an absent file: deletion is a state the sync must observe.
    Malformed files or invalid prefixes raise CpaAccountsError because the account cannot be routed safely.
    """
    safe = _basename(filename)
    if safe is None:
        raise CpaAccountsError(f"Invalid auth filename: {filename!r}")
    path = Path(auth_dir) / safe
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CpaAccountsError(f"Cannot read auth file: {safe} ({type(exc).__name__})") from exc
    if not isinstance(doc, dict):
        raise CpaAccountsError(f"Auth file is not a mapping: {safe}")
    prefix = doc.get("prefix")
    if prefix is not None and (not isinstance(prefix, str) or not _PREFIX_RE.fullmatch(prefix)):
        raise CpaAccountsError(f"Invalid auth-file prefix: {safe}")
    excluded = doc.get("excluded_models") or []
    if not isinstance(excluded, list) or any(not isinstance(m, str) for m in excluded):
        raise CpaAccountsError(f"Invalid auth-file excluded_models: {safe}")
    return AuthMeta(prefix=prefix or "", excluded_models=frozenset(excluded))


async def ensure_codex_prefix(
    client: Any, *, base_url: str, management_key: str,
    auth_dir: str | Path, filename: str,
) -> str:
    """Register a newly signed-in account's prefix through CPA's native management API, never by rewriting OAuth files.

    CPA updates its own memory and persistence, preventing a gateway read-modify-write from overwriting freshly refreshed tokens.
    Use the same derivation as runtime materialize; failed platform updates never establish addressability.
    """
    import httpx

    from .quota.official import build_url

    safe = _basename(filename)
    if safe is None:
        raise CpaAccountsError("Invalid auth filename")
    if (Path(auth_dir) / safe).is_symlink():
        raise CpaAccountsError("Auth file is a symlink; refusing prefix registration")
    meta = read_auth_meta(auth_dir, safe)
    if meta is None:
        raise CpaAccountsError("Auth file does not exist")
    if meta.prefix:
        return meta.prefix
    prefix = derive_codex_prefix(safe)
    try:
        response = await client.patch(
            build_url(base_url, "/v8/management/credentials/fields"),
            headers={"authorization": f"Bearer {management_key}"},
            json={"name": safe, "prefix": prefix}, timeout=20.0,
        )
    except httpx.HTTPError as exc:
        raise CpaAccountsError(f"CPA prefix registration failed: {type(exc).__name__}") from exc
    if response.status_code != 200:
        raise CpaAccountsError(f"CPA prefix registration HTTP {response.status_code}")
    observed = read_auth_meta(auth_dir, safe)
    if observed is None or observed.prefix != prefix:
        raise CpaAccountsError("CPA prefix registration is not persisted; account not admitted this round")
    return prefix


def eligible_accounts(
    files: Iterable[CpaAuthFile],
    *,
    auth_dir: str | Path,
    provider: str,
    model: str | None = None,
) -> dict[str, str]:
    """Build prefix -> filename mappings for accounts eligible for the provider/model.

    Match actual outbound eligibility: enabled files, matching provider, valid prefix in auth JSON,
    and requested model absent from excluded_models. Multiple files sharing a prefix are ambiguous;
    fail closed rather than choosing arbitrarily. This function is read-only and never changes platform files.
    """
    wanted = provider.casefold()
    accounts: dict[str, str] = {}
    for item in files:
        if item.disabled:
            continue
        if item.provider.casefold() != wanted:
            continue
        meta = read_auth_meta(auth_dir, item.filename)
        if meta is None or not meta.prefix:
            continue
        if model is not None and model in meta.excluded_models:
            continue
        previous = accounts.get(meta.prefix)
        if previous is not None and previous != item.filename:
            raise CpaAccountsError(
                f"prefix {meta.prefix!r} points to both {previous!r} and {item.filename!r}"
            )
        accounts[meta.prefix] = item.filename
    return accounts


def usable_filenames(files: Iterable[CpaAuthFile]) -> set[str]:
    """Filenames still present and enabled in CPA, used for manual-layer admission."""
    return {item.filename for item in files if not item.disabled}


async def fetch_inventory(
    client: Any, *, base_url: str, path: str, management_key: str
) -> list[CpaAuthFile]:
    """GET and parse the CPA management inventory, shared by engine and CLI."""
    import httpx

    from .quota.official import build_url

    if not management_key:
        raise CpaAccountsError("Missing CPA Management API key")
    try:
        resp = await client.get(
            build_url(base_url, path),
            headers={"accept": "application/json",
                     "authorization": f"Bearer {management_key}"},
            timeout=20.0,
        )
    except httpx.HTTPError as exc:
        raise CpaAccountsError(f"CPA management API is unreachable: {type(exc).__name__}") from exc
    if resp.status_code != 200:
        raise CpaAccountsError(f"CPA management API HTTP {resp.status_code}")
    try:
        return parse_inventory(resp.json())
    except ValueError as exc:
        raise CpaAccountsError("CPA management response is not JSON") from exc


def resolve_accounts(
    declared: Mapping[str, str],
    mirror: Mapping[str, str],
    usable: set[str] | None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Merge the manual layer and discovered mirror.

    Return (effective mapping, removed manual entries). usable=None means no successful sync yet:
    keep all manual entries and an empty mirror so CPA unavailability does not prevent operation. After a successful sync,
    callers supply the group's files that passed provider, enabled-state, and model-exclusion checks; manual entries cannot bypass these.

    If one file appears in both manual and mirrored mappings, the mirror-derived prefix wins because it is CPA-addressable.
    Manual prefixes apply only to files absent from the mirror, and each file counts once.
    """
    mirror_by_file = {filename: prefix for prefix, filename in mirror.items()}
    effective: dict[str, str] = {}
    filenames: set[str] = set()
    dropped: dict[str, str] = {}
    for prefix, filename in declared.items():
        if usable is not None and filename not in usable:
            dropped[prefix] = filename
            continue
        # A platform-derived routing prefix takes precedence over the manual prefix for the same file.
        # Otherwise one file would count as two accounts, and the manual prefix might not be addressable in CPA.
        if filename in mirror_by_file:
            continue
        if filename in filenames:
            continue
        effective[prefix] = filename
        filenames.add(filename)
    for prefix, filename in sorted(mirror.items()):
        if prefix in effective or filename in filenames:
            continue
        effective[prefix] = filename
        filenames.add(filename)
    return effective, dropped


# --------------------------------------------------------------------------- Cache

def load_cache(
    path: str | Path | None,
) -> tuple[dict[str, dict[str, str]], dict[str, set[str]]]:
    """Read the last successful mirror; treat malformed files as absent cache without blocking gateway startup."""
    if path is None:
        return {}, {}
    p = Path(path)
    if not p.is_file():
        return {}, {}
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}, {}
    if not isinstance(doc, dict) or doc.get("version") != CACHE_VERSION:
        return {}, {}
    groups_raw = doc.get("groups")
    usable_raw = doc.get("usable")
    if not isinstance(groups_raw, dict) or not isinstance(usable_raw, dict):
        return {}, {}
    groups: dict[str, dict[str, str]] = {}
    for group, mapping in groups_raw.items():
        if not isinstance(group, str) or not isinstance(mapping, dict):
            return {}, {}
        clean: dict[str, str] = {}
        for prefix, filename in mapping.items():
            if (not isinstance(prefix, str) or not _PREFIX_RE.fullmatch(prefix)
                    or _basename(filename) is None):
                return {}, {}
            clean[prefix] = filename
        groups[group] = clean
    usable: dict[str, set[str]] = {}
    for group, names in usable_raw.items():
        if not isinstance(group, str) or not isinstance(names, list):
            return {}, {}
        usable[group] = {name for name in names if _basename(name) is not None}
    return groups, usable


def save_cache(
    path: str | Path | None,
    groups: Mapping[str, Mapping[str, str]],
    usable: Mapping[str, Iterable[str]],
    *,
    now: float,
) -> None:
    """Write cache atomically with mode 0600; write failures must not take down the request path after sync."""
    if path is None:
        return
    p = Path(path)
    doc = {
        "version": CACHE_VERSION,
        "updated_at": now,
        "groups": {group: dict(mapping) for group, mapping in groups.items()},
        "usable": {group: sorted(names) for group, names in usable.items()},
    }
    temp_name: str | None = None
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".cpa-accounts-", dir=str(p.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, p)
    except OSError as exc:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
        logging.getLogger(__name__).warning(
            "CPA account mirror cache write failed (%s); this round's in-memory mirror remains active, "
            "but a restart may load an old or absent cache; check cache-directory permissions and free space",
            type(exc).__name__,
        )


# --------------------------------------------------------------------------- Manual layer

def derive_codex_prefix(filename: str) -> str:
    """Derive Codex prefixes exactly as CPA runtime materialize does."""
    return "c-" + hashlib.sha256(filename.encode("utf-8")).hexdigest()[:16]


def load_manual(path: str | Path | None) -> dict[str, dict[str, str]]:
    """Read the manual overlay, empty if absent; reject malformed structure rather than silently ignoring typos."""
    if path is None:
        return {}
    p = Path(path).expanduser()
    if not p.is_file():
        return {}
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CpaAccountsError(f"Cannot read manual account file: {p} ({type(exc).__name__})") from exc
    if not isinstance(doc, dict) or doc.get("version") != MANUAL_VERSION:
        raise CpaAccountsError(f"Unsupported manual account file version: {p}")
    groups_raw = doc.get("groups", {})
    if not isinstance(groups_raw, dict):
        raise CpaAccountsError(f"Manual account file groups must be a mapping: {p}")
    out: dict[str, dict[str, str]] = {}
    for group, mapping in groups_raw.items():
        if not isinstance(group, str) or not group:
            raise CpaAccountsError(f"Invalid manual account group name: {p}")
        if not isinstance(mapping, dict):
            raise CpaAccountsError(f"Manual account group {group} must be a mapping: {p}")
        clean: dict[str, str] = {}
        for prefix, filename in mapping.items():
            if not isinstance(prefix, str) or not _PREFIX_RE.fullmatch(prefix):
                raise CpaAccountsError(
                    f"Invalid prefix in manual account group {group}: {prefix!r}"
                )
            if _basename(filename) is None:
                raise CpaAccountsError(
                    f"Manual account file {group}[{prefix}] must be a nonempty basename"
                )
            clean[prefix] = filename
        out[group] = clean
    return out


def save_manual(path: str | Path, groups: Mapping[str, Mapping[str, str]]) -> None:
    """Write the manual overlay atomically with mode 0600; called only by the CLI."""
    p = Path(path).expanduser()
    doc = {
        "version": MANUAL_VERSION,
        "groups": {group: dict(mapping) for group, mapping in groups.items()},
    }
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".cpa-accounts-manual-", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, p)
    except OSError:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


__all__ = [
    "CACHE_VERSION",
    "MANUAL_VERSION",
    "AuthMeta",
    "CpaAccountsError",
    "CpaAuthFile",
    "derive_codex_prefix",
    "eligible_accounts",
    "ensure_codex_prefix",
    "fetch_inventory",
    "load_cache",
    "load_manual",
    "parse_inventory",
    "read_auth_meta",
    "resolve_accounts",
    "save_cache",
    "save_manual",
    "usable_filenames",
]
