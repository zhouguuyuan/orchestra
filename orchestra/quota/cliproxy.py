"""Per-account/model Antigravity quota collection through CLIProxyAPI (CPA) management.

CPA’s `/v8/management/credentials` lists credential files, not direct
quota; query a selected `auth_index` through `/v8/management/requests/api-call`so CPA
injects that account’s OAuth credentials into an upstream `fetchAvailableModels` request.
No local secret/token reads or possession: the request-header `$TOKEN$` is a placeholder resolved by CPA.

This module collects readings only:
  - Query one caller-selected `model`;
  - One bounded per-account sequence: daily -> prod -> sandbox, at most three attempts without looping;
  - Turn only actually parsed `remainingFraction` into readings; missing/invalid values become errors,
    never 100% remaining or fabricated reset times;
  - Isolate account errors so partial failures do not invalidate peers’ readings.

Aggregation matches `official.parse_antigravity_limits` :`windows` Only `quota`
a single window, using the highest actual remaining fraction among valid accounts;
never sum account quotas.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any, Mapping

import httpx

from ..types import parse_moment
from .official import OfficialUsageError, OfficialWindow

CREDENTIALS_PATH = "/v8/management/credentials"
API_CALL_PATH = "/v8/management/requests/api-call"

# CPA’s `api-call` uses a fixed delegated request shape, with Antigravity-compatible UA;
# `$TOKEN$` pass it unchanged so CPA substitutes actual auth_index credentials when forwarding.
_TOKEN_PLACEHOLDER = "Bearer $TOKEN$"
_UPSTREAM_HEADER = {
    "Authorization": _TOKEN_PLACEHOLDER,
    "Content-Type": "application/json",
    "User-Agent": "antigravity/1.110.0",
}

# Bounded fallback after daily failure, not a retry loop; at most these three endpoints per account.
_UPSTREAM_HOSTS = (
    "https://daily-cloudcode-pa.googleapis.com",
    "https://cloudcode-pa.googleapis.com",
    "https://daily-cloudcode-pa.sandbox.googleapis.com",
)
_FETCH_MODELS_PATH = "/v1internal:fetchAvailableModels"

_DEFAULT_TIMEOUT_S = 20.0
_WINDOW_NAME = "quota"


@dataclass
class CpaAntigravityRead:
    """One per-account collection result.

    · `fetched_at` / `observed_at` Use the supplied `now`throughout the pass, independent of network duration;
    · `accounts` contains genuinely readable accounts only, prefix ->> that account’s quota window;
    · `errors` contains unreadable prefixes and non-secret reasons;
    · `disabled` contains explicitly invalid prefixes (disabled/missing/duplicate/
      non-Antigravity), which callers must no longer treat as available.
    """

    fetched_at: float
    windows: dict[str, OfficialWindow] = field(default_factory=dict)
    accounts: dict[str, OfficialWindow] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    disabled: set[str] = field(default_factory=set)


def _url(base_url: str, path: str) -> str:
    return base_url.rstrip("/") + path


def _management_headers(management_key: str) -> dict[str, str]:
    return {
        "accept": "application/json",
        "authorization": f"Bearer {management_key}",
    }


def _looks_like_antigravity(entry: Mapping[str, Any]) -> bool:
    """`provider` or `type` must exactly equal antigravity after strip/lower normalization.

    Never substring-match:`not-antigravity` / `x-antigravity-test` may name unrelated products,
    whose credentials must not be sent to Antigravity upstreams.
    Never infer provider from prefix/filename.
    """
    for key in ("provider", "type"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip().lower() == "antigravity":
            return True
    return False


def _is_disabled(entry: Mapping[str, Any]) -> bool:
    if entry.get("disabled"):
        return True
    status = entry.get("status")
    return isinstance(status, str) and status.strip().lower() in {
        "disabled", "invalid", "inactive",
    }


def _match_credential(
    files: list[Any], filename: str
) -> tuple[Mapping[str, Any] | None, str | None]:
    """Match filename exactly against name/id; return (credential record, failure reason)."""
    matches = [
        item for item in files
        if isinstance(item, Mapping)
        and (item.get("name") == filename or item.get("id") == filename)
    ]
    # Deduplicate one object matching both name/id before detecting duplicate records.
    unique: list[Mapping[str, Any]] = []
    for item in matches:
        if not any(item is seen for seen in unique):
            unique.append(item)
    if not unique:
        return None, "Credential missing; filename matches neither name nor id exactly"
    if len(unique) > 1:
        return None, f"Duplicate credentials ({len(unique)} records share name/id; account guessing rejected)"
    entry = unique[0]
    if _is_disabled(entry):
        return None, "Credential disabled"
    if not _looks_like_antigravity(entry):
        provider = entry.get("provider")
        kind = entry.get("type")
        return None, f"Not an Antigravity credential (provider={provider!r}, type={kind!r})"
    auth_index = entry.get("auth_index")
    if auth_index is None or (isinstance(auth_index, str) and not auth_index.strip()):
        return None, "Credential lacks auth_index; account cannot be located"
    return entry, None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _checked_fraction(value: Any) -> tuple[float | None, str | None]:
    """Remaining fraction must be a real finite number in [0, 1]; bool is not numeric evidence."""
    if isinstance(value, bool):
        return None, "Invalid remainingFraction (bool is not a number)"
    if not isinstance(value, (int, float)):
        return None, f"Invalid remainingFraction (type {type(value).__name__})"
    try:
        fraction = float(value)
    except OverflowError:
        return None, "Invalid remainingFraction (outside finite float range)"
    if not math.isfinite(fraction):
        return None, "Invalid remainingFraction (nonfinite NaN/inf)"
    if fraction < 0.0 or fraction > 1.0:
        return None, f"remainingFraction out of range ({fraction!r}; expected 0..1)"
    return fraction, None


def _parse_inner(
    outer: Any, *, model: str, now: float
) -> tuple[OfficialWindow | None, str | None]:
    """Parse CPA outer `{status_code, body}` and inner `models[model].quotaInfo`. """
    if not isinstance(outer, Mapping):
        return None, f"CPA outer response is not an object ({type(outer).__name__})"

    status = _as_int(outer.get("status_code"))
    if status is None:
        return None, "CPA outer response lacks a parseable status_code"
    if status == 401:
        return None, "CPA outer 401 (management authentication rejected)"
    if status >= 500:
        return None, f"CPA outer {status}(CPA/upstream error)"
    if status < 200 or status >= 300:
        return None, f"CPA outer HTTP {status}"

    body = outer.get("body")
    if isinstance(body, Mapping):
        inner: Any = body
    elif isinstance(body, str):
        try:
            inner = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            return None, "Malformed inner JSON"
    else:
        return None, f"CPA outer body missing or invalid type ({type(body).__name__})"

    if not isinstance(inner, Mapping):
        return None, f"Inner response is not an object ({type(inner).__name__})"

    # Classify inner errors first; otherwise missing `models` would be misreported merely as a missing model.
    error = inner.get("error")
    if error is not None:
        code: Any = None
        if isinstance(error, Mapping):
            code = error.get("code", error.get("status"))
        elif isinstance(error, (int, str)) and not isinstance(error, bool):
            code = error
        code_int = _as_int(code)
        if code_int == 401:
            return None, "Inner 401 (upstream authentication rejected)"
        if code_int is not None and code_int >= 500:
            return None, f"Inner {code_int}(upstream error)"
        if code_int is not None:
            return None, f"Inner error {code_int}"
        return None, "Inner response returned error"

    models = inner.get("models")
    if not isinstance(models, Mapping):
        # Some upstreams put errors directly at inner top level; still distinguish 401/5xx without an error wrapper.
        code_int = _as_int(inner.get("code", inner.get("status_code")))
        if code_int == 401:
            return None, "Inner 401 (upstream authentication rejected)"
        if code_int is not None and code_int >= 500:
            return None, f"Inner {code_int}(upstream error)"
        return None, "Inner response lacks models"
    entry = models.get(model)
    if not isinstance(entry, Mapping):
        return None, f"Upstream response lacks model {model!r}"
    quota = entry.get("quotaInfo")
    if not isinstance(quota, Mapping):
        return None, f"Model {model!r} lacks quotaInfo"

    if "remainingFraction" not in quota:
        # resetTime-only means unknown remaining quota, never 100% remaining.
        reset_raw = quota.get("resetTime")
        detail = f"(resetTime only={reset_raw!r})" if reset_raw is not None else ""
        return None, f"lacks remainingFraction{detail}; cannot be treated as full quota"

    fraction, why = _checked_fraction(quota.get("remainingFraction"))
    if fraction is None:
        return None, why or "Invalid remainingFraction"

    reset_at: float | None = None
    reset_raw = quota.get("resetTime")
    if reset_raw is not None:
        try:
            reset_at = parse_moment(reset_raw)
        except (TypeError, ValueError):
            # Unparseable resetTime means no actual reset anchor; never invent one.
            reset_at = None

    return OfficialWindow(
        name=_WINDOW_NAME,
        status="ok",
        percent=(1.0 - fraction) * 100.0,
        reset_at=reset_at,
        observed_at=now,
    ), None


async def _call_once(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    management_key: str,
    auth_index: Any,
    project_id: Any,
    upstream_host: str,
    model: str,
    now: float,
    timeout_s: float,
) -> OfficialWindow:
    data = {"project": project_id} if project_id not in (None, "") else {}
    payload = {
        "auth_index": auth_index,
        "method": "POST",
        "url": upstream_host + _FETCH_MODELS_PATH,
        "header": dict(_UPSTREAM_HEADER),
        "data": json.dumps(data),
    }
    try:
        resp = await client.post(
            _url(base_url, API_CALL_PATH),
            headers=_management_headers(management_key),
            json=payload,
            timeout=timeout_s,
        )
    except httpx.HTTPError as exc:
        raise OfficialUsageError("network", f"{type(exc).__name__}: {exc}") from exc

    if resp.status_code == 401:
        raise OfficialUsageError(
            "outer_auth", "CPA outer HTTP 401 (management authentication rejected)", resp.status_code
        )
    if resp.status_code >= 500:
        raise OfficialUsageError(
            "outer_upstream", f"CPA outer HTTP {resp.status_code}", resp.status_code
        )
    if resp.status_code != 200:
        raise OfficialUsageError(
            "outer_http", f"CPA outer HTTP {resp.status_code}", resp.status_code
        )
    try:
        outer = resp.json()
    except (json.JSONDecodeError, ValueError) as exc:
        raise OfficialUsageError("shape", "CPA outer response is not JSON") from exc

    window, why = _parse_inner(outer, model=model, now=now)
    if window is None:
        # Reasons include only non-secret status/model details, never credentials or tokens.
        raise OfficialUsageError("shape", why or "CPA response contains no usable quota")
    return window


async def _fetch_one_account(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    management_key: str,
    entry: Mapping[str, Any],
    model: str,
    now: float,
    timeout_s: float,
) -> tuple[OfficialWindow | None, str | None]:
    """Bounded per-account collection: daily -> prod -> sandbox, stopping on success."""
    last_reason: str | None = None
    for host in _UPSTREAM_HOSTS:
        try:
            window = await _call_once(
                client,
                base_url=base_url,
                management_key=management_key,
                auth_index=entry.get("auth_index"),
                project_id=entry.get("project_id"),
                upstream_host=host,
                model=model,
                now=now,
                timeout_s=timeout_s,
            )
            return window, None
        except OfficialUsageError as exc:
            last_reason = exc.message
    return None, last_reason or "Upstream returned no quota"


async def fetch_antigravity_usage(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    management_key: str,
    accounts: Mapping[str, str],
    model: str,
    now: float | None = None,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> CpaAntigravityRead:
    """Collect actual quota for selected `model` in `accounts`(prefix -> authentication filenames).

    One account and one bounded upstream fallback sequence at a time; account failures populate only `errors`.
    Raise when no valid readings exist, `OfficialUsageError`so callers cannot treat missing readings as quota.
    """
    if not management_key:
        raise OfficialUsageError("no_key", "Missing CPA management key")
    if not accounts:
        raise OfficialUsageError("no_accounts", "accounts is empty; no accounts to query")

    # Capture one timestamp for observation/fetched_at, without drift from network duration.
    import time

    moment = time.time() if now is None else float(now)

    try:
        cred_resp = await client.get(
            _url(base_url, CREDENTIALS_PATH),
            headers=_management_headers(management_key),
            timeout=timeout_s,
        )
    except httpx.HTTPError as exc:
        raise OfficialUsageError("network", f"{type(exc).__name__}: {exc}") from exc

    if cred_resp.status_code == 401:
        raise OfficialUsageError(
            "management_auth", "credentials 401 (management authentication rejected)", cred_resp.status_code
        )
    if cred_resp.status_code >= 500:
        raise OfficialUsageError(
            "management_upstream",
            f"credentials {cred_resp.status_code}",
            cred_resp.status_code,
        )
    if cred_resp.status_code != 200:
        raise OfficialUsageError(
            "management_http",
            f"credentials HTTP {cred_resp.status_code}",
            cred_resp.status_code,
        )
    try:
        cred_payload = cred_resp.json()
    except (json.JSONDecodeError, ValueError) as exc:
        raise OfficialUsageError("management_shape", "credentials response is not JSON") from exc
    if not isinstance(cred_payload, Mapping) or not isinstance(
        cred_payload.get("files"), list
    ):
        raise OfficialUsageError("management_shape", "credentials response lacks a files list")
    files = cred_payload["files"]

    read = CpaAntigravityRead(fetched_at=moment)

    for prefix, filename in accounts.items():
        if not isinstance(filename, str) or not filename:
            read.errors[str(prefix)] = "Input filename is empty"
            read.disabled.add(str(prefix))
            continue

        entry, why = _match_credential(files, filename)
        if entry is None:
            read.errors[str(prefix)] = why or "Invalid credential"
            # Explicitly invalid: missing/duplicate/non-Antigravity/disabled credentials are not available accounts.
            read.disabled.add(str(prefix))
            continue

        # Collect sequentially by account rather than issuing unbounded concurrent requests.
        window, reason = await _fetch_one_account(
            client,
            base_url=base_url,
            management_key=management_key,
            entry=entry,
            model=model,
            now=moment,
            timeout_s=timeout_s,
        )
        if window is None:
            read.errors[str(prefix)] = reason or "No quota obtained"
            continue
        read.accounts[str(prefix)] = window

    if not read.accounts:
        detail = "; ".join(
            f"{prefix}: {reason}" for prefix, reason in list(read.errors.items())[:5]
        )
        raise OfficialUsageError(
            "unavailable",
            f"No account has valid quota readings for model {model!r}" + (f" ({detail})" if detail else ""),
        )

    # One quota window: highest actual remaining fraction across valid accounts, not a sum or pool total.
    best = max(read.accounts.values(), key=lambda window: window.headroom)
    read.windows[_WINDOW_NAME] = OfficialWindow(
        name=_WINDOW_NAME,
        status="ok",
        percent=best.percent,
        reset_at=best.reset_at,
        observed_at=moment,
    )
    return read
