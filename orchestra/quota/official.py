"""Official quota collection (OpenCode Go `/v1/usage`).

Previously quota decisions relied entirely on the local ledger (`source=local_ledger`),
while `QuotaManager.note_official()` had no production caller, leaving `_official` permanently empty
and making official API > response headers > local ledger precedence only a comment-level promise; see collectors.py.

Observed locally on 2026-10-09 across three Go accounts:

    GET https://opencode.ai/zen/go/v1/usage
      Authorization: Bearer <GO_KEY>   plus User-Agent; missing UA caused Cloudflare 403 error 1010
    → 200 {"usage":{"rolling":{...}, "weekly":{...}, "monthly":{...}}}
      per window {status, percent, resetsAt}

Official and local readings diverged in opposite directions across the two windows at the same instant:

    go   : official weekly 29% / monthly 86%; local weekly 98.6% / monthly 49.3%
    go2  : official weekly 28% / monthly 14%; local weekly 94.2% / monthly 43.4%
    go3  : official weekly 29% / monthly 14%; local weekly 98.8% / monthly 33.4%

No single price/limit pair reconciles both directions: local dollars divided by a configured limit
cannot reproduce official percentages. Transfer percentages only, never reverse-engineer dollars.

This module is read-only:`/v1/usage` it consumes no inference quota and writes no ledger entries.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from math import isfinite
from typing import Any, Mapping

import httpx

# Missing this header caused Cloudflare rejection (observed 403 `error code: 1010`with a non-JSON body).
DEFAULT_UA = "orchestra/0.1 (coding-agent gateway)"
DEFAULT_PATH = "/v1/usage"

# `percent` accepts both word orders after an upstream response-shape change noted below
_PERCENT_KEYS = ("percent", "utilization", "used_percent")
_RESET_KEYS = ("resetsAt", "resets_at", "reset_at", "resetAt")


class OfficialUsageError(RuntimeError):
    """Official reading unavailable.`kind` is a machine classification for callers, not human prose."""

    def __init__(self, kind: str, message: str, status: int | None = None) -> None:
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.message = message
        self.status = status


@dataclass(frozen=True)
class OfficialWindow:
    """One upstream window’s official reading.

    Only `percent`, never dollar amounts. Upstream exposes no monetary used/limit, so
    multiplying official percentage by a local dollar limit mixes unrelated denominators
    and fabricated numerators; observed ratios differed by over threefold and opposite direction.
    """

    name: str            # Upstream window name: rolling / weekly / monthly.
    status: str          # Preserve the upstream status verbatim.
    percent: float       # Used percentage, 0–100, matching the upstream dashboard.
    reset_at: float | None   # Epoch seconds; None means no actual reset anchor is available.
    observed_at: float | None = None  # Upstream observation time, otherwise fetch time.

    @property
    def used_fraction(self) -> float:
        return max(0.0, min(1.0, self.percent / 100.0))

    @property
    def headroom(self) -> float:
        return 1.0 - self.used_fraction


@dataclass
class UsageRead:
    """One collection result.`fetched_at` is the local reading time used for staleness."""

    fetched_at: float
    windows: dict[str, OfficialWindow] = field(default_factory=dict)
    raw_status: int | None = None
    # Only active account-quota queries may declare this; missing windows stay unknown, never fabricated percentages.
    availability_confirmed: bool = False
    accounts: dict[str, dict[str, OfficialWindow]] = field(default_factory=dict)
    complete_accounts: set[str] = field(default_factory=set)
    disabled: set[str] = field(default_factory=set)
    unavailable: set[str] = field(default_factory=set)
    notes: dict[str, str] = field(default_factory=dict)


# --------------------------------------------------------------------------- Parsing

def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        number = float(v) if isinstance(v, (int, float)) else float(str(v).strip().rstrip("%"))
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def _moment(v: Any) -> float | None:
    """ISO 8601 / epoch seconds to epoch seconds; use the single types.parse_moment parser."""
    from ..types import parse_moment

    if v is None:
        return None
    try:
        return parse_moment(v)
    except ValueError:
        return None


def parse_usage_payload(payload: Any, *, now: float | None = None) -> dict[str, OfficialWindow]:
    """Parse `/v1/usage` response bodies into `{upstream window name: OfficialWindow}`.

    Accept an optional `usage` wrapper after the upstream shape change; retain unknown window names verbatim
    (mapping into repository names belongs to configuration; see `usage.window_map`).

    ⚠️ `percent == 0` Discard when `resetsAt`: observed values are projections, not anchors.
    Two readings on 2026-10-09 at 12:34:37Z were `17:34:12.748Z` / `17:34:18.186Z`,
    shifted with each request time, equal to request time plus the five-hour window, matching "Starts on first use").
    Saving these as anchors makes the dashboard reset time move forward on every refresh.
    """
    import time

    now = time.time() if now is None else now
    if not isinstance(payload, Mapping):
        raise OfficialUsageError("shape", f"Response is not a mapping:{type(payload).__name__}")

    block = payload.get("usage")
    body = block if isinstance(block, Mapping) else payload

    out: dict[str, OfficialWindow] = {}
    for name, raw in body.items():
        if not isinstance(raw, Mapping):
            continue
        pct = None
        for k in _PERCENT_KEYS:
            pct = _num(raw.get(k))
            if pct is not None:
                break
        if pct is None:
            continue   # Not a window entry, such as unrelated top-level keys.
        reset = None
        for k in _RESET_KEYS:
            reset = _moment(raw.get(k))
            if reset is not None:
                break
        if pct <= 0.0:
            reset = None
        out[str(name)] = OfficialWindow(
            name=str(name),
            status=str(raw.get("status") or "unknown"),
            percent=pct,
            reset_at=reset,
        )
    if not out:
        raise OfficialUsageError("shape", f"Response contains no window readings:{list(body)[:8]}")
    return out


# --------------------------------------------------------------------------- Network

def build_url(base_url: str, path: str = DEFAULT_PATH) -> str:
    """`base_url` Configure only host root/channel prefix; construct paths here as providers/base.py does."""
    return base_url.rstrip("/") + path


def _classify(status: int, body: str) -> OfficialUsageError:
    """Classify upstream errors.

    403 has two distinct causes requiring opposite responses:
      · Cloudflare `1010`(missing UA) is our request-header defect;
      - Other 403s mean a valid key without a Go subscription; Zen/Go share workspace keys.
    Conflating them incorrectly sends diagnosis toward credentials instead of headers.
    """
    text = (body or "").strip()
    if status == 403 and ("1010" in text or "cloudflare" in text.lower() or text.startswith("<")):
        return OfficialUsageError("blocked", f"Blocked by Cloudflare, likely missing User-Agent:{text[:120]}", status)
    if status == 403:
        return OfficialUsageError("no_subscription", f"Valid key without a Go subscription:{text[:160]}", status)
    if status == 401:
        return OfficialUsageError("auth", f"Credentials rejected:{text[:160]}", status)
    if status == 404:
        return OfficialUsageError("unsupported", "Upstream has no /v1/usage endpoint", status)
    if status >= 500:
        return OfficialUsageError("upstream", f"Upstream {status}: {text[:160]}", status)
    return OfficialUsageError("http", f"HTTP {status}: {text[:160]}", status)


async def fetch_usage(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    api_key: str,
    path: str = DEFAULT_PATH,
    auth: str = "bearer",
    headers: Mapping[str, str] | None = None,
    timeout_s: float = 20.0,
    now: float | None = None,
) -> UsageRead:
    """Fetch one official reading; failures raise `OfficialUsageError`for caller classification by kind.

    Do not send `x-opencode-session`: inference routing/cache headers are unnecessary for quota queries;
    Bearer authentication alone was sufficient in the observed check.
    """
    import time

    if not api_key:
        raise OfficialUsageError("no_key", "No usable channel key; api_key missing from pool file")

    hdrs: dict[str, str] = {
        "accept": "application/json",
        "user-agent": DEFAULT_UA,
    }
    if auth == "bearer":
        hdrs["authorization"] = f"Bearer {api_key}"
    else:
        hdrs["x-api-key"] = api_key
    for k, v in (headers or {}).items():
        # Configured outbound headers may override UA for channel compatibility, but never authentication headers.
        if k.lower() in ("authorization", "x-api-key"):
            continue
        hdrs[k.lower()] = v

    url = build_url(base_url, path)
    try:
        resp = await client.get(url, headers=hdrs, timeout=timeout_s)
    except httpx.HTTPError as exc:
        raise OfficialUsageError("network", f"{type(exc).__name__}: {exc}") from exc

    if resp.status_code != 200:
        raise _classify(resp.status_code, resp.text[:400])

    try:
        payload = resp.json()
    except (json.JSONDecodeError, ValueError) as exc:
        raise OfficialUsageError("shape", f"Response is not JSON:{resp.text[:160]}") from exc

    windows = parse_usage_payload(payload, now=now)
    return UsageRead(
        fetched_at=time.time() if now is None else now,
        windows=windows,
        raw_status=resp.status_code,
    )


_CODEX_WINDOWS = {
    "primary": ("X-Codex-Primary-Used-Percent", "X-Codex-Primary-Reset-At"),
    "secondary": ("X-Codex-Secondary-Used-Percent", "X-Codex-Secondary-Reset-At"),
}


def parse_antigravity_limits(
    payload: Any, *, model: str, now: float | None = None
) -> dict[str, OfficialWindow]:
    """Parse the Antigravity proxy’s `GET /account-limits`for remaining quota of the selected model.

    Observed locally on 2026-10-28: `http://127.0.0.1:8080/account-limits?password=…`):

        {"totalAccounts":1,
         "accounts":[{"email":"…","status":"ok",
                      "subscription":{"tier":"pro"},
                      "modelRateLimits":{…},
                      "limits":{"gemini-3.8-flash-tiered":
                                  {"remaining":"100%","remainingFraction":1,
                                   "resetTime":"2026-10-28T15:29:36Z"}}}]}

    For multiple readable accounts, take the highest actual remaining fraction: at least one account has that headroom,
    not total pool quota or proof the sticky account works. The proxy handles actual account switching.

    ⭐ `modelRateLimits[model].isRateLimited` is cached proxy limit state, not necessarily current inference availability.
    At 19:57 on 2026-10-28 it was true for both 3.8/2.5 with reset two hours away,
    yet actual requests to both models at that instant `/v1/messages` returned 200 with visible text. Treating the cached
    flag as hard quota would mark lifecycle exhausted and`./gw.sh gemini` reject requests despite working inference.
    Quota admission therefore uses only `limits[model].remainingFraction`; upstream `isRateLimited` is diagnostic,
    not an admission gate. Actual upstream quota errors trigger`live_readout` brief contradiction backoff;
    actual call outcomes remain authoritative.

    Window name is fixed `quota`because upstream reports current model headroom, not separate five-hour/weekly/monthly tiers.
    Here, `quota` is declared as `WindowSpec("quota", …)`and only its percentage drives admission, never monetary conversion
    because upstream quota, not local dollars, defines the denominator.
    """
    import time

    now = time.time() if now is None else now
    if not isinstance(payload, Mapping):
        raise OfficialUsageError("shape", f"Response is not a mapping:{type(payload).__name__}")
    accounts = payload.get("accounts")
    if not isinstance(accounts, list) or not accounts:
        raise OfficialUsageError("shape", "/account-limits contains no accounts")

    best: float | None = None
    best_reset: float | None = None
    for acc in accounts:
        if not isinstance(acc, Mapping):
            continue
        # `isInvalid` accounts provide no readable quota; this is missing data, not 0% or availability.
        if acc.get("isInvalid") or acc.get("status") == "invalid" or acc.get("enabled") is False:
            continue
        limits = acc.get("limits")
        if not isinstance(limits, Mapping):
            continue
        entry = limits.get(model)
        if not isinstance(entry, Mapping):
            continue
        frac = _num(entry.get("remainingFraction"))
        if frac is None:
            # Some versions expose only "100%" as a string
            pct = _num(entry.get("remaining"))
            frac = None if pct is None else pct / 100.0
        if frac is None:
            continue
        frac = max(0.0, min(1.0, frac))
        reset = _moment(entry.get("resetTime"))
        if best is None or frac > best:
            best = frac
            best_reset = reset

    if best is None:
        raise OfficialUsageError(
            "shape", f"/account-limits contains no model {model!r} remaining-quota reading"
        )
    return {
        "quota": OfficialWindow(
            name="quota",
            status="ok",
            percent=(1.0 - best) * 100.0,
            reset_at=best_reset,
            observed_at=now,
        )
    }


async def fetch_antigravity_limits(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    password: str,
    model: str,
    path: str = "/account-limits",
    timeout_s: float = 20.0,
    now: float | None = None,
) -> UsageRead:
    """Read the Antigravity account-headroom table without inference or quota spending."""
    if not password:
        raise OfficialUsageError("no_key", "No usable channel WebUI password (WEBUI_PASSWORD)")
    try:
        resp = await client.get(
            build_url(base_url, path),
            params={"password": password},
            headers={"accept": "application/json"},
            timeout=timeout_s,
        )
    except httpx.HTTPError as exc:
        raise OfficialUsageError("network", f"{type(exc).__name__}: {exc}") from exc
    if resp.status_code == 401:
        raise OfficialUsageError("auth", f"WebUI password rejected:{resp.text[:160]}", resp.status_code)
    if resp.status_code != 200:
        raise OfficialUsageError("http", f"HTTP {resp.status_code}: {resp.text[:160]}",
                                 resp.status_code)
    try:
        payload = resp.json()
    except (json.JSONDecodeError, ValueError) as exc:
        raise OfficialUsageError("shape", "/account-limits response is not JSON") from exc
    return UsageRead(
        fetched_at=time.time() if now is None else now,
        windows=parse_antigravity_limits(payload, model=model, now=now),
        raw_status=resp.status_code,
    )


_CODEX_WINDOW_MINUTES_KEYS = {
    "primary": "X-Codex-Primary-Window-Minutes",
    "secondary": "X-Codex-Secondary-Window-Minutes",
}
_FIVE_HOURS_S = 18000.0
_SEVEN_DAYS_S = 604800.0
_DEFAULT_CPA_STALE_S = 1800.0
_DISABLED_STATUSES = frozenset({"disabled", "inactive"})
_UNAVAILABLE_STATUSES = frozenset({
    "unavailable", "invalid", "error", "expired", "revoked", "unauthorized",
})


@dataclass
class _CpaInventory:
    eligible_entries: list[tuple[str, Mapping[str, Any]]]
    accounts: dict[str, dict[str, OfficialWindow]]
    complete_accounts: set[str]
    disabled: set[str]
    unavailable: set[str]
    notes: dict[str, str]
    stale_keys: set[str]
    windows: dict[str, OfficialWindow]
    observation_error: OfficialUsageError | None


def _normalize_codex_window(slot: str, window_seconds: float | None) -> str:
    if window_seconds is None:
        return slot
    if abs(window_seconds - _FIVE_HOURS_S) <= 600.0:
        return "primary"
    if abs(window_seconds - _SEVEN_DAYS_S) <= 3600.0:
        return "secondary"
    return f"{int(round(window_seconds))}s"


def _is_cpa_disabled(file: Mapping[str, Any]) -> bool:
    if file.get("disabled"):
        return True
    status = str(file.get("status", "")).strip().lower()
    return status in _DISABLED_STATUSES


def _cpa_unavailable_reason(file: Mapping[str, Any]) -> str | None:
    if file.get("unavailable") or file.get("invalid") or file.get("isInvalid"):
        return "explicitly marked unavailable"
    status = str(file.get("status", "")).strip().lower()
    if status in _UNAVAILABLE_STATUSES:
        return f"status={status}"
    return None


def _is_codex_credential(file: Mapping[str, Any]) -> bool:
    kinds = [str(file[key]).strip().lower() for key in ("provider", "type") if file.get(key)]
    return not kinds or "codex" in kinds


def _match_cpa_file(
    files: list[Any], filename: str
) -> tuple[Mapping[str, Any] | None, str | None]:
    matches = [
        item for item in files
        if isinstance(item, Mapping)
        and (item.get("name") == filename or item.get("id") == filename)
    ]
    unique: list[Mapping[str, Any]] = []
    for item in matches:
        if not any(item is seen for seen in unique):
            unique.append(item)
    if not unique:
        return None, "credential missing from CPA auth-files"
    if len(unique) > 1:
        return None, f"duplicate credential match ({len(unique)} entries)"
    return unique[0], None


def _resolve_unconfigured_key(
    file: Mapping[str, Any], index: int, used: set[str]
) -> str:
    base = ""
    for field_name in ("prefix", "name", "id", "auth_index"):
        val = file.get(field_name)
        if isinstance(val, str) and val.strip():
            base = val.strip()
            break
    if not base:
        base = f"account_{index}"
    key = base
    if key in used:
        key = f"{base}#{index}"
    used.add(key)
    return key


def _parse_cpa_passive_signals(
    file: Mapping[str, Any], *, now: float, model: str | None
) -> tuple[dict[str, OfficialWindow], float | None, bool, bool]:
    import math

    candidates: list[tuple[bool, Any]] = []
    model_quotas = file.get("model_quotas")
    if model is not None:
        if isinstance(model_quotas, Mapping) and model in model_quotas:
            candidates.append((True, model_quotas[model]))
        candidates.append((False, file.get("quota")))
    else:
        candidates.append((False, file.get("quota")))
        if isinstance(model_quotas, Mapping):
            candidates.extend((True, blk) for blk in model_quotas.values())

    observations: list[tuple[float, bool, Mapping[str, Any]]] = []
    missing_observation_time = False
    for is_model_block, block in candidates:
        if not isinstance(block, Mapping):
            continue
        signals = block.get("signals")
        if not isinstance(signals, Mapping):
            continue
        observed_at = _moment(block.get("observed_at"))
        if observed_at is None or not math.isfinite(observed_at):
            if any(_num(signals.get(keys[0])) is not None for keys in _CODEX_WINDOWS.values()):
                missing_observation_time = True
            continue
        # Even an empty latest snapshot supersedes an older model snapshot.
        observations.append((observed_at, is_model_block, signals))
    if not observations:
        return {}, None, missing_observation_time, False

    observed_at, _is_model, signals = max(observations, key=lambda item: (item[0], item[1]))
    windows: dict[str, OfficialWindow] = {}
    explicit_slots = 0
    missing_positive_duration_value = False
    for slot, (percent_key, reset_key) in _CODEX_WINDOWS.items():
        window_minutes = _num(signals.get(_CODEX_WINDOW_MINUTES_KEYS[slot]))
        has_explicit_minutes = (
            window_minutes is not None
            and math.isfinite(window_minutes)
            and window_minutes >= 0.0
        )
        if has_explicit_minutes:
            explicit_slots += 1
            if window_minutes == 0.0:
                # 0 means this slot has no window; do not fabricate one from used=0.
                continue
            secs: float | None = window_minutes * 60.0
        else:
            secs = None

        percent = _num(signals.get(percent_key))
        if percent is None or not math.isfinite(percent):
            if has_explicit_minutes:
                missing_positive_duration_value = True
            continue
        norm_name = _normalize_codex_window(slot, secs)
        reset_raw = signals.get(reset_key)
        reset_at = _moment(reset_raw)
        if reset_at is None and reset_raw is not None:
            reset_at = _num(reset_raw)
        if reset_at is not None and not math.isfinite(reset_at):
            reset_at = None
        if reset_at is not None and reset_at <= now:
            # A reset has passed: allow first use to start the next window.
            percent, reset_at = 0.0, None
        win = OfficialWindow(
            name=norm_name,
            status="ok",
            percent=max(0.0, min(100.0, percent)),
            reset_at=reset_at,
            observed_at=observed_at,
        )
        prev = windows.get(norm_name)
        if prev is None or win.percent > prev.percent:
            windows[norm_name] = win

    is_complete = bool(windows) and (
        (explicit_slots == len(_CODEX_WINDOWS) and not missing_positive_duration_value)
        or {"primary", "secondary"}.issubset(windows)
    )
    return windows, observed_at, missing_observation_time, is_complete


def _parse_cpa_management_inventory(
    payload: Any,
    *,
    now: float,
    admit_max_percent: float = 100.0,
    accounts: Mapping[str, str] | None = None,
    model: str | None = None,
    stale_after_s: float | None = None,
) -> _CpaInventory:
    if not isinstance(payload, Mapping) or not isinstance(payload.get("files"), list):
        raise OfficialUsageError("shape", "CPA auth-files response lacks a files list")

    files = payload["files"]
    eligible_entries: list[tuple[str, Mapping[str, Any]]] = []
    disabled: set[str] = set()
    unavailable: set[str] = set()
    notes: dict[str, str] = {}

    if accounts is not None:
        for prefix, filename in accounts.items():
            key = str(prefix)
            if not isinstance(filename, str) or not filename:
                unavailable.add(key)
                notes[key] = "configured filename empty"
                continue
            file, match_err = _match_cpa_file(files, filename)
            if file is None:
                unavailable.add(key)
                notes[key] = match_err or "credential missing"
                continue
            if not _is_codex_credential(file):
                unavailable.add(key)
                notes[key] = "non-codex credential"
                continue
            if _is_cpa_disabled(file):
                disabled.add(key)
                notes[key] = "disabled"
                continue
            unavail_reason = _cpa_unavailable_reason(file)
            if unavail_reason is not None:
                unavailable.add(key)
                notes[key] = unavail_reason
                continue
            eligible_entries.append((key, file))
    else:
        used_keys: set[str] = set()
        for idx, file in enumerate(files):
            if not isinstance(file, Mapping):
                continue
            if not _is_codex_credential(file):
                continue
            key = _resolve_unconfigured_key(file, idx, used_keys)
            if _is_cpa_disabled(file):
                disabled.add(key)
                notes[key] = "disabled"
                continue
            unavail_reason = _cpa_unavailable_reason(file)
            if unavail_reason is not None:
                unavailable.add(key)
                notes[key] = unavail_reason
                continue
            eligible_entries.append((key, file))

    if not eligible_entries:
        raise OfficialUsageError("no_accounts", "No enabled Codex accounts in CPA")

    passive_accounts: dict[str, dict[str, OfficialWindow]] = {}
    complete_accounts: set[str] = set()
    stale_keys: set[str] = set()
    missing_observation_time = False
    for key, file in eligible_entries:
        windows, observed_at, missing_time, is_complete = _parse_cpa_passive_signals(
            file, now=now, model=model,
        )
        if missing_time:
            missing_observation_time = True
        if not windows:
            notes[key] = "missing observed_at" if missing_time else "no passive observation"
            continue
        passive_accounts[key] = windows
        if is_complete:
            complete_accounts.add(key)
        if stale_after_s is not None and observed_at is not None and (now - observed_at) > stale_after_s:
            stale_keys.add(key)
            notes[key] = "stale passive observation"
        elif max(win.percent for win in windows.values()) >= admit_max_percent:
            notes[key] = "exhausted"

    if not passive_accounts:
        err = OfficialUsageError(
            "no_observation",
            "CPA quota signal lacks observed_at; cached values cannot masquerade as fresh readings"
            if missing_observation_time
            else "Available CPA accounts have no current Codex limit readings",
        )
        return _CpaInventory(
            eligible_entries=eligible_entries,
            accounts={},
            complete_accounts=set(),
            disabled=disabled,
            unavailable=unavailable,
            notes=notes,
            stale_keys=stale_keys,
            windows={},
            observation_error=err,
        )

    # Prefer complete accounts (explicit 0-duration single-window or 2-window);
    # keep legacy single-window fallback only when no account has complete metadata.
    complete_keys = [key for key in passive_accounts if key in complete_accounts]
    if complete_keys:
        fresh_complete_keys = (
            [key for key in complete_keys if key not in stale_keys]
            if stale_after_s is not None
            else complete_keys
        )
        pool_keys = fresh_complete_keys or complete_keys
        known_count = len(complete_keys)
    else:
        observed_windows = set().union(*(set(ws) for ws in passive_accounts.values()))
        legacy_complete = [
            key for key, ws in passive_accounts.items() if set(ws) == observed_windows
        ]
        fresh_legacy = (
            [key for key in legacy_complete if key not in stale_keys]
            if stale_after_s is not None
            else legacy_complete
        )
        pool_keys = fresh_legacy or legacy_complete or list(passive_accounts)
        known_count = len(legacy_complete)

    best_key = min(
        pool_keys,
        key=lambda key: max(win.percent for win in passive_accounts[key].values()),
    )
    best = passive_accounts[best_key]

    obs_error: OfficialUsageError | None = None
    if max(win.percent for win in best.values()) >= admit_max_percent and len(eligible_entries) > known_count:
        # Known-account exhaustion does not prove pool exhaustion when another
        # enabled account has no/partial observation. Preserve unknown instead
        # of inheriting 100% or unlocking paid fallback on its behalf.
        obs_error = OfficialUsageError(
            "no_observation",
            "Known CPA accounts reached admission limits, but enabled accounts with unknown quota prevent declaring pool exhaustion",
        )
        best = {}

    return _CpaInventory(
        eligible_entries=eligible_entries,
        accounts=passive_accounts,
        complete_accounts=complete_accounts,
        disabled=disabled,
        unavailable=unavailable,
        notes=notes,
        stale_keys=stale_keys,
        windows=best,
        observation_error=obs_error,
    )


def parse_cpa_management_read(
    payload: Any,
    *,
    now: float | None = None,
    admit_max_percent: float = 100.0,
    accounts: Mapping[str, str] | None = None,
    model: str | None = None,
    stale_after_s: float | None = None,
) -> UsageRead:
    """Parse CPA management `/v0/management/auth-files` payload into a structured `UsageRead`."""
    now = time.time() if now is None else now
    inv = _parse_cpa_management_inventory(
        payload,
        now=now,
        admit_max_percent=admit_max_percent,
        accounts=accounts,
        model=model,
        stale_after_s=stale_after_s,
    )
    if inv.observation_error is not None:
        raise inv.observation_error
    return UsageRead(
        fetched_at=now,
        windows=inv.windows,
        availability_confirmed=_passive_single_window_confirmed(
            inv, admit_max_percent=admit_max_percent,
        ),
        accounts=inv.accounts,
        complete_accounts=inv.complete_accounts,
        disabled=inv.disabled,
        unavailable=inv.unavailable,
        notes=inv.notes,
    )


def parse_cpa_management_payload(
    payload: Any,
    *,
    now: float | None = None,
    admit_max_percent: float = 100.0,
    accounts: Mapping[str, str] | None = None,
    model: str | None = None,
) -> dict[str, OfficialWindow]:
    """Read one coherent, latest Codex quota snapshot per eligible account.

    Account and model quota blocks are observations of the same credential, not
    extra accounts. Choose the account with the lowest maximum window usage,
    then return that account's windows together. Independent window minima can
    invent a healthy account when every real account has an exhausted window.
    Missing windows remain unknown; no percentages or reset times are invented.
    """
    return parse_cpa_management_read(
        payload,
        now=now,
        admit_max_percent=admit_max_percent,
        accounts=accounts,
        model=model,
    ).windows


def _parse_wham_rate_limit(
    body: Any, *, now: float, admit_max_percent: float
) -> tuple[dict[str, OfficialWindow] | None, bool, str]:
    """Parse wham/usage payload into (windows, is_healthy, note).

    Normalizes primary/secondary using `limit_window_seconds` (300min=primary,
    7d=secondary) so week-only Pro accounts reporting 7d in `primary_window`
    normalize to `secondary` without fabricating a missing 5h window.
    """
    import math

    if not isinstance(body, Mapping):
        return None, False, "wham/usage body is not an object"
    rate = body.get("rate_limit")
    if not isinstance(rate, Mapping):
        return None, False, "wham/usage missing rate_limit"

    windows: dict[str, OfficialWindow] = {}
    for slot in _CODEX_WINDOWS:
        key = f"{slot}_window"
        if key not in rate:
            return None, False, f"wham/usage missing {key}"
        window = rate[key]
        if window is None:  # Officially absent window, not missing data; never fabricate a 0% window.
            continue
        if not isinstance(window, Mapping):
            return None, False, f"wham/usage invalid {key}"
        percent = _num(window.get("used_percent"))
        if percent is None or not math.isfinite(percent) or not 0 <= percent <= 100:
            return None, False, f"wham/usage invalid used_percent in {key}"
        secs: float | None = None
        if "limit_window_seconds" in window and window.get("limit_window_seconds") is not None:
            secs = _num(window.get("limit_window_seconds"))
            if secs is None or not math.isfinite(secs) or secs <= 0:
                return None, False, f"wham/usage invalid limit_window_seconds in {key}"
        norm_name = _normalize_codex_window(slot, secs)
        reset = _moment(window.get("reset_at"))
        if reset is None and window.get("reset_at") is not None:
            reset = _num(window.get("reset_at"))
        if reset is None and percent > 0.0:
            after = _num(window.get("reset_after_seconds"))
            if after is not None and math.isfinite(after) and after > 0:
                reset = now + after
        if reset is not None and (not math.isfinite(reset) or reset <= now):
            reset = None
        win = OfficialWindow(norm_name, "ok", percent, reset, now)
        prev = windows.get(norm_name)
        if prev is None or win.percent > prev.percent:
            windows[norm_name] = win

    if not windows:
        return None, False, "wham/usage returned no windows"

    allowed = rate.get("allowed")
    limit_reached = rate.get("limit_reached")
    if not isinstance(allowed, bool) or not isinstance(limit_reached, bool):
        return None, False, "wham/usage invalid allowed/limit_reached flags"

    max_pct = max(w.percent for w in windows.values())
    if allowed is True and limit_reached is False:
        if max_pct >= 100.0:
            return None, False, "wham/usage contradiction: allowed=True with 100% usage"
        if max_pct >= admit_max_percent:
            return windows, False, "exhausted"
        return windows, True, "ok"

    if max_pct < admit_max_percent and max_pct < 100.0:
        return None, False, "wham/usage contradiction: limit_reached without >=100% window"
    return windows, False, "exhausted"


def _passive_single_window_confirmed(
    inv: _CpaInventory, *, admit_max_percent: float
) -> bool:
    if inv.observation_error is not None or len(inv.windows) != 1:
        return False
    for key in inv.complete_accounts:
        if key in inv.stale_keys:
            continue
        windows = inv.accounts.get(key)
        if windows is inv.windows and max(win.percent for win in windows.values()) < admit_max_percent:
            return True
    return False


def _has_complete_fresh_usable_passive(
    inv: _CpaInventory, *, admit_max_percent: float
) -> bool:
    if inv.observation_error is not None or not inv.complete_accounts:
        return False
    for key in inv.complete_accounts:
        if key in inv.stale_keys:
            continue
        windows = inv.accounts.get(key)
        if not windows:
            continue
        if max(win.percent for win in windows.values()) < admit_max_percent:
            return True
    return False


async def _fetch_cpa_live_usage(
    client: httpx.AsyncClient,
    inv: _CpaInventory,
    *,
    base_url: str,
    headers: dict[str, str],
    deadline: float,
    probed_credentials: dict,
    now: float,
    admit_max_percent: float,
) -> UsageRead | None:
    """Read wham/usage without inference, sharing account probes and a deadline across models."""
    live_accounts: dict[str, dict[str, OfficialWindow]] = {}
    healthy_keys: list[str] = []
    live_unavailable: set[str] = set()
    transient_failures: set[str] = set()
    live_notes: dict[str, str] = {}

    for key, account in inv.eligible_entries:
        claims = account.get("id_token")
        account_id = claims.get("chatgpt_account_id") if isinstance(claims, Mapping) else None
        auth_index = account.get("auth_index")
        if (
            not isinstance(auth_index, str) or not auth_index.strip()
            or not isinstance(account_id, str) or not account_id.strip()
        ):
            live_notes[key] = "missing auth_index or chatgpt_account_id for live probe"
            transient_failures.add(key)
            continue

        cred_key = (auth_index, account_id)
        if cred_key in probed_credentials:
            parsed_windows, is_healthy, note, is_transient = probed_credentials[cred_key]
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                transient_failures.add(key)
                live_notes[key] = "live probe budget exhausted"
                break
            parsed_windows = None
            is_healthy = False
            is_transient = False
            note = "live probe failed"
            try:
                response = await client.post(
                    build_url(base_url, "/v8/management/requests/api-call"),
                    headers=headers,
                    timeout=remaining,
                    json={
                        "auth_index": auth_index,
                        "method": "GET",
                        "url": "https://chatgpt.com/backend-api/wham/usage",
                        "header": {
                            "Authorization": "Bearer $TOKEN$",
                            "Accept": "application/json",
                            "Chatgpt-Account-Id": account_id,
                        },
                    },
                )
                if response.status_code != 200:
                    is_transient = response.status_code >= 500
                    note = f"cpa api-call HTTP {response.status_code}"
                else:
                    wrapper = response.json()
                    if not isinstance(wrapper, Mapping):
                        note = "cpa api-call wrapper not object"
                    else:
                        upstream_status = wrapper.get("status_code")
                        if upstream_status != 200:
                            is_transient = isinstance(upstream_status, int) and upstream_status >= 500
                            note = f"wham/usage HTTP {upstream_status}"
                        else:
                            body = wrapper.get("body")
                            body = json.loads(body) if isinstance(body, str) else body
                            parsed_windows, is_healthy, note = _parse_wham_rate_limit(
                                body, now=now, admit_max_percent=admit_max_percent,
                            )
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                is_transient = True
                note = f"live probe error: {type(exc).__name__}"
            probed_credentials[cred_key] = (parsed_windows, is_healthy, note, is_transient)

        live_notes[key] = note
        if parsed_windows is not None:
            live_accounts[key] = parsed_windows
            if is_healthy:
                healthy_keys.append(key)
        elif is_transient:
            transient_failures.add(key)
        else:
            live_unavailable.add(key)

    merged_accounts: dict[str, dict[str, OfficialWindow]] = {}
    merged_complete: set[str] = set()
    for key, windows in inv.accounts.items():
        if key in live_accounts:
            continue
        if key in live_unavailable:
            continue
        merged_accounts[key] = windows
        if key in inv.complete_accounts:
            merged_complete.add(key)
    merged_accounts.update(live_accounts)
    merged_complete.update(live_accounts)

    merged_unavailable = set(inv.unavailable) | live_unavailable
    merged_notes = {**inv.notes}
    for key, note in live_notes.items():
        if key in inv.stale_keys and key in transient_failures:
            merged_notes[key] = f"stale passive observation; {note}"
        else:
            merged_notes[key] = note

    if healthy_keys:
        best_key = min(
            healthy_keys,
            key=lambda k: max(w.percent for w in live_accounts[k].values()),
        )
        return UsageRead(
            fetched_at=now,
            windows=live_accounts[best_key],
            raw_status=200,
            availability_confirmed=True,
            accounts=merged_accounts,
            complete_accounts=merged_complete,
            disabled=inv.disabled,
            unavailable=merged_unavailable,
            notes=merged_notes,
        )

    if live_accounts and not live_unavailable and not transient_failures and len(live_accounts) == len(inv.eligible_entries):
        best_key = min(
            live_accounts,
            key=lambda k: max(w.percent for w in live_accounts[k].values()),
        )
        return UsageRead(
            fetched_at=now,
            windows=live_accounts[best_key],
            raw_status=200,
            availability_confirmed=False,
            accounts=merged_accounts,
            complete_accounts=merged_complete,
            disabled=inv.disabled,
            unavailable=merged_unavailable,
            notes=merged_notes,
        )

    return None


async def fetch_cpa_management_usage(
    client: httpx.AsyncClient, *, model: str | None = None, **kwargs: Any,
) -> UsageRead:
    reads = await fetch_cpa_management_reads(client, models=(model,), **kwargs)
    return reads[model]


async def fetch_cpa_management_reads(
    client: httpx.AsyncClient,
    *,
    models: tuple[str | None, ...],
    base_url: str,
    api_key: str,
    path: str = "/v0/management/auth-files",
    timeout_s: float = 20.0,
    now: float | None = None,
    admit_max_percent: float = 100.0,
    accounts: Mapping[str, str] | None = None,
    stale_after_s: float | None = _DEFAULT_CPA_STALE_S,
) -> dict[str | None, UsageRead]:
    """Read the ledger once. Parse passive signals per model; the first model supplies the aggregate."""
    if not api_key:
        raise OfficialUsageError("no_key", "Missing CPA Management API key")
    try:
        resp = await client.get(
            build_url(base_url, path),
            headers={"accept": "application/json", "authorization": f"Bearer {api_key}"},
            timeout=timeout_s,
        )
    except httpx.HTTPError as exc:
        raise OfficialUsageError("network", f"{type(exc).__name__}: {exc}") from exc
    if resp.status_code != 200:
        raise _classify(resp.status_code, resp.text[:200])
    try:
        payload = resp.json()
    except (json.JSONDecodeError, ValueError) as exc:
        raise OfficialUsageError("shape", "CPA management response is not JSON") from exc

    fetched_at = time.time() if now is None else now
    inventories = {
        model: _parse_cpa_management_inventory(
            payload, now=fetched_at, admit_max_percent=admit_max_percent,
            accounts=accounts, model=model, stale_after_s=stale_after_s,
        )
        for model in models
    }
    # 账号级主动读数不依赖模型；只在本轮内复用，绝不缓存管理接口原文。
    deadline = time.monotonic() + timeout_s
    probed_credentials: dict[tuple[str, str], tuple[dict[str, OfficialWindow] | None, bool, str, bool]] = {}
    reads = {}
    for model, inv in inventories.items():
        if not _has_complete_fresh_usable_passive(inv, admit_max_percent=admit_max_percent):
            live = await _fetch_cpa_live_usage(
                client, inv, base_url=base_url,
                headers={"accept": "application/json", "authorization": f"Bearer {api_key}"},
                deadline=deadline, probed_credentials=probed_credentials,
                now=fetched_at, admit_max_percent=admit_max_percent,
            )
            if live is not None:
                reads[model] = live
                continue
        if inv.observation_error is not None and model == models[0]:
            raise inv.observation_error
        # 非汇总模型即使缺少百分比，仍须消费禁用、不可用及已知耗尽的账号。
        reads[model] = UsageRead(
            fetched_at=fetched_at, windows=inv.windows, raw_status=resp.status_code,
            availability_confirmed=_passive_single_window_confirmed(
                inv, admit_max_percent=admit_max_percent,
            ),
            accounts=inv.accounts, complete_accounts=inv.complete_accounts,
            disabled=inv.disabled, unavailable=inv.unavailable, notes=inv.notes,
        )
    return reads
