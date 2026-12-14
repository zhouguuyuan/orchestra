"""Pure conversion helpers for Google Antigravity and Codex auth payloads.

This module performs no file, network, clock, environment, or secret
operations.  Every function is a pure transformation of caller supplied
input dictionaries.

Facts already verified upstream (intentionally not re-derived here):

* legacy Google JSON: ``accounts[].email/source/enabled/refreshToken/
  isInvalid/allowedModels`` plus cache fields that must never be copied.
* ``refreshToken`` layout: ``realToken|duetProject|managedProject`` (at most
  three segments); only the first segment is a refresh token.
* official auth JSON: ``type='antigravity'``, ``prefix``, ``refresh_token``,
  optional ``project_id``/``proxy_url``/``disabled``; never fabricate
  ``access_token`` or ``expired``.
* Codex OAuth JSON: flat ``type='codex'`` snapshot with ``access_token`` and
  ``expired``; read-only, never refreshed.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "AuthBundle",
    "convert_google_accounts",
    "codex_access_snapshot",
]

_GOOGLE_TYPE = "antigravity"
_CODEX_TYPE = "codex"
_CODEX_KEYS = ("type", "access_token", "expired", "account_id", "id_token", "email")
# CPA no longer owns Gemini routing.  Gemini 4 Hydrogen is a SeatMux/native
# route, while CPA keeps only the Antigravity Opus leg.
_CPA_DEFAULT_MODELS = ("claude-opus-4-6-thinking",)
_RETIRED_GEMINI_MODEL_PREFIX = "gemini"


@dataclass
class AuthBundle:
    """Result of converting a legacy Google account export."""

    auth_files: dict[str, dict]
    accounts: dict[str, str]
    legacy_prefixes: dict[str, str]


def convert_google_accounts(
    raw,
    *,
    proxy_url="http://127.0.0.1:7890",
    models=_CPA_DEFAULT_MODELS,
) -> AuthBundle:
    """Convert legacy Google account JSON into official auth files.

    Only the explicitly allowed fields are emitted.  Quota caches, passwords,
    invalid reasons, verification URLs and similar data are never copied.
    Disabled or invalid accounts stay disabled: nothing is silently restored.
    """

    if not isinstance(raw, Mapping):
        raise ValueError("raw must be a mapping")
    accounts_raw = raw.get("accounts")
    if not isinstance(accounts_raw, list):
        raise ValueError("accounts must be a list")
    declared_models = _declared_models(models)

    if proxy_url is None or proxy_url == "":
        proxy_value: str | None = None
    elif isinstance(proxy_url, str):
        proxy_value = proxy_url
    else:
        raise ValueError("proxy_url must be a string or None")

    auth_files: dict[str, dict] = {}
    accounts: dict[str, str] = {}
    legacy_prefixes: dict[str, str] = {}
    seen_identities: set[str] = set()

    for index, account in enumerate(accounts_raw):
        if not isinstance(account, Mapping):
            raise ValueError(f"account[{index}] must be a mapping")

        email = account.get("email")
        if not isinstance(email, str) or not email.strip():
            raise ValueError(f"account[{index}] has no usable email")
        normalized = email.strip().lower()
        if normalized in seen_identities:
            raise ValueError(f"account[{index}] duplicates a normalized identity")
        seen_identities.add(normalized)

        token_parts = _refresh_token_parts(account, index)
        prefix = "g-" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
        filename = prefix + ".json"

        enabled = _strict_bool(account, "enabled", True, index)
        is_invalid = _strict_bool(account, "isInvalid", False, index)

        payload: dict[str, Any] = {
            "type": _GOOGLE_TYPE,
            "prefix": prefix,
            "refresh_token": token_parts[0],
            "disabled": (not enabled) or is_invalid,
        }
        if proxy_value is not None:
            payload["proxy_url"] = proxy_value
        project_id = _resolve_project_id(account, index, token_parts)
        if project_id is not None:
            payload["project_id"] = project_id
        excluded = _excluded_models(account, index, declared_models)
        if excluded:
            payload["excluded_models"] = excluded

        auth_files[filename] = payload
        accounts[prefix] = filename
        legacy_prefixes[email] = prefix

    return AuthBundle(
        auth_files=auth_files,
        accounts=accounts,
        legacy_prefixes=legacy_prefixes,
    )


def codex_access_snapshot(
    raw,
    *,
    now: float,
    minimum_validity_s: float = 300,
) -> dict:
    """Return a read-only whitelist snapshot of a Codex OAuth payload.

    The access token must still be valid for at least ``minimum_validity_s``
    seconds.  A missing expiry is never treated as unlimited validity.
    Does not refresh the token and does not copy the refresh token or any other field outside the allowlist;
    the returned access token is still sensitive data.
    """

    if not isinstance(raw, Mapping):
        raise ValueError("raw must be a mapping")
    if raw.get("type") != _CODEX_TYPE:
        raise ValueError("raw type must be 'codex'")
    access_token = raw.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise ValueError("access_token must be a non-empty string")
    if "expired" not in raw:
        raise ValueError("expired is required")

    expires_at = _parse_expiry(raw["expired"])
    now_value = _finite_number(now, "now")
    window = _finite_number(minimum_validity_s, "minimum_validity_s")
    if window < 0:
        raise ValueError("minimum_validity_s must not be negative")
    if expires_at < now_value + window:
        raise ValueError("access token would expire inside the validity window")

    snapshot: dict[str, Any] = {}
    for key in _CODEX_KEYS:
        if key not in raw:
            continue
        value = raw[key]
        if key in ("type", "expired"):
            snapshot[key] = value
        elif key == "access_token":
            snapshot[key] = value
        else:
            if not isinstance(value, str):
                raise ValueError(f"{key} must be a string")
            snapshot[key] = value
    return snapshot


def _strict_bool(account: Mapping, key: str, default: bool, index: int) -> bool:
    if key not in account:
        return default
    value = account[key]
    if type(value) is not bool:
        raise ValueError(f"account[{index}] {key} must be a bool")
    return value


def _refresh_token_parts(account: Mapping, index: int) -> list[str]:
    raw_token = account.get("refreshToken")
    if not isinstance(raw_token, str) or not raw_token.strip():
        raise ValueError(f"account[{index}] has no usable refresh token")
    parts = raw_token.split("|")
    if len(parts) > 3:
        raise ValueError(f"account[{index}] refresh token has too many segments")
    if not parts[0].strip():
        raise ValueError(f"account[{index}] has no usable refresh token")
    return parts


def _resolve_project_id(
    account: Mapping, index: int, token_parts: list[str]
) -> str | None:
    if len(token_parts) == 3 and token_parts[2].strip():
        # managedProject segment wins; duetProject is deliberately ignored.
        return token_parts[2]
    legacy = account.get("projectId")
    if legacy is None or legacy == "":
        return None
    if not isinstance(legacy, str):
        raise ValueError(f"account[{index}] projectId must be a string")
    return legacy if legacy.strip() else None


def _declared_models(models) -> list[str]:
    if isinstance(models, str) or not isinstance(models, Iterable):
        raise ValueError("models must be an iterable of strings")
    declared: list[str] = []
    for model in models:
        if not isinstance(model, str):
            raise ValueError("models must contain only strings")
        if model.strip().casefold().startswith(_RETIRED_GEMINI_MODEL_PREFIX):
            raise ValueError(
                "CPA Gemini route retired; use Gemini 4 Hydrogen via SeatMux"
            )
        declared.append(model)
    return declared


def _excluded_models(account: Mapping, index: int, declared: list[str]) -> list[str]:
    allowed = account.get("allowedModels", [])
    if not isinstance(allowed, list):
        raise ValueError(f"account[{index}] allowedModels must be a list")
    for model in allowed:
        if not isinstance(model, str):
            raise ValueError(f"account[{index}] allowedModels must contain strings")
    if not allowed:
        return []
    allowed_set = set(allowed)
    return [model for model in declared if model not in allowed_set]


def _parse_expiry(value) -> float:
    if type(value) is bool:
        raise ValueError("expired must be parseable")
    if isinstance(value, (int, float)):
        return _finite_number(value, "expired")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expired must be parseable")
    text = value.strip()
    if text[-1] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError("expired must be parseable") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _finite_number(value, name: str) -> float:
    if type(value) is bool or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    try:
        number = float(value)
    except (ValueError, OverflowError):
        # Like non-finite values, take the caller's existing invalid-snapshot exit and do not echo the original value.
        raise ValueError(f"{name} must be finite") from None
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number
