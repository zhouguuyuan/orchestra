"""Account-level session affinity for CLIProxyAPI (CPA) model prefixes.

Preserves the account-level session semantics of ``orchestra/account_affinity.mjs``:
- 5% remaining quota bucketing (QUOTA_BUCKET = 0.05).
- 6-hour active binding window (ACTIVE_BINDING_TTL_S = 21600.0).
- Existing bindings never move ("新 session 才分流，老 session 不搬家").
- Super prioritizes fewer live calls, then fewer recent bindings; other roles keep quota-first ordering.
- Failover when invalid, disabled, model not allowed, or known remaining_fraction <= 0
  (applies to existing bindings as well).
- Short cooldown (<= 120s): returns wait_s without rebinding.
- Cached long cooldown (> 120s): skips bound account during cooldown and fails over
  (or returns earliest wait_s across cooling accounts); never probes per request.
- Cooldowns are model-scoped: a 429/quota/capacity/model error on one model must never
  block the same account for another model. Only a genuine account-level AUTH failure
  is tracked account-wide.
- Unknown quota is never faked as full quota; when all unknown, fallback selects by least
  active bindings and marks unknown=True.
- Persistent binding key is (group, session_hash); model is NOT in binding key.
- Session hash is SHA-256; raw session IDs and request contents are never persisted.
- Legacy databases with an unknown schema are never auto-migrated, renamed, or dropped.
  Use ``import_legacy_bindings()`` with an explicit account->prefix mapping instead.
- SQLite file permission 0600, parent directory permission 0700. Corrupted databases are
  never silently deleted.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
import time
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .quota.collectors import (
    AUTH,
    CAPACITY_SHED,
    EMPTY_TEXT,
    INVALID_REQUEST,
    MODEL_UNAVAILABLE,
    OK,
    QUOTA_EXHAUSTED,
    RATE_LIMIT,
    REGION_BLOCKED,
    SERVER_ERROR,
    TIMEOUT,
    UNKNOWN,
)

ACTIVE_BINDING_TTL_S: float = 6 * 3600.0  # 6 hours
QUOTA_BUCKET: float = 0.05                 # 5% quota buckets
SHORT_COOLDOWN_MAX_S: float = 120.0       # <= 120s: short cooldown wait, no rebind

_BINDING_COLUMNS = frozenset({"group_name", "session_hash", "prefix", "updated_at"})
_LEGACY_BINDING_COLUMNS = frozenset({"session", "account", "updated_at"})
_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")


@dataclass
class AccountState:
    """State of an upstream account prefix for selection.

    ``remaining_fraction`` is either None (unknown) or a finite number in [0, 1].
    Bools, NaN, infinities, and out-of-range values are rejected instead of being
    silently clamped to "full quota".
    """
    remaining_fraction: float | None = None
    disabled: bool = False
    invalid: bool = False
    allowed: bool = True
    cooldown_until: float = 0.0
    last_used: float = 0.0
    live_calls: int = 0

    def __post_init__(self) -> None:
        value = self.remaining_fraction
        if value is None:
            return
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                f"remaining_fraction must be None or a number in [0, 1], got {value!r}"
            )
        fraction = float(value)
        if not math.isfinite(fraction) or not 0.0 <= fraction <= 1.0:
            raise ValueError(
                f"remaining_fraction must be finite and within [0, 1], got {value!r}"
            )
        self.remaining_fraction = fraction


@dataclass
class AccountChoice:
    """Selection result returned by CpaAccountAffinity.select()."""
    prefix: str | None
    wait_s: float = 0.0
    unknown: bool = False
    # True only when every structurally valid account has explicit quota evidence.
    # Temporary capacity/rate-limit cooldowns and unknown/model-unavailable accounts
    # deliberately keep this false so the caller cannot open a paid fallback.
    all_accounts_exhausted: bool = False

    def __iter__(self):
        yield self.prefix
        yield self.wait_s


class CpaAccountAffinity:
    """SQLite-backed persistent account session affinity."""

    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path).resolve()
        self._ensure_storage(self.path)
        self._conn = sqlite3.connect(
            str(self.path),
            timeout=5.0,
            isolation_level=None,  # autocommit mode
            check_same_thread=False,
        )
        self._init_db()
        # (group, prefix, model) -> cooldown_until. model=None means account-wide (AUTH only).
        self._cooldowns: dict[tuple[str, str, str | None], float] = {}
        # Keep the structured producer of each in-memory cooldown next to its
        # timestamp.  A timestamp alone cannot distinguish quota exhaustion from
        # temporary capacity shedding when the selector has to fail over without
        # sending another upstream request.
        self._cooldown_classes: dict[tuple[str, str, str | None], str] = {}

    def _ensure_storage(self, path: Path) -> None:
        parent = path.parent
        if not parent.exists():
            parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
        # Avoid changing existing parent directory permissions.
        # If DB file already exists, ensure private 0600 permissions.
        if path.exists():
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass

    def _init_db(self) -> None:
        cur = self._conn.cursor()
        cur.execute("PRAGMA busy_timeout = 5000;")
        # Check integrity. If malformed or not a database, let DatabaseError raise.
        # NEVER silently delete or wipe a corrupted database!
        cur.execute("PRAGMA quick_check;")
        res = cur.fetchone()
        if res and res[0] != "ok":
            raise sqlite3.DatabaseError(f"Database corruption detected: {res[0]}")

        self._check_schema(cur)
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS bindings (
                group_name TEXT NOT NULL,
                session_hash TEXT NOT NULL,
                prefix TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (group_name, session_hash)
            );
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_bindings_active ON bindings(group_name, prefix, updated_at);"
        )

        # Ensure file permissions 0600
        try:
            if self.path.exists():
                os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _check_schema(self, cur: sqlite3.Cursor) -> None:
        """Reject unknown/legacy schemas instead of migrating or dropping data.

        旧 ``bindings(session, account, updated_at)`` 表里的 session 已是 64 位 hex
        hash、account 是 email，无法在本类内部无歧义地转换。这里明确报错，把数据
        留给调用方通过 ``import_legacy_bindings()`` 显式导入。
        """
        cur.execute("PRAGMA table_info(bindings);")
        cols = {row[1] for row in cur.fetchall()}
        if not cols:
            return
        missing = _BINDING_COLUMNS - cols
        if not missing:
            return
        if _LEGACY_BINDING_COLUMNS <= cols:
            raise sqlite3.DatabaseError(
                "Legacy 'bindings' schema detected (session/account/updated_at). "
                "Refusing to auto-migrate, rename, or drop it. Create a new database "
                "and call import_legacy_bindings(source_db, group, account_prefixes) "
                "with an explicit account->prefix mapping."
            )
        raise sqlite3.DatabaseError(
            "Unsupported 'bindings' schema (missing columns: "
            f"{', '.join(sorted(missing))}). Refusing to migrate or drop existing data."
        )

    def close(self) -> None:
        """Close SQLite database connection."""
        self._conn.close()

    def __enter__(self) -> CpaAccountAffinity:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def get_binding(self, session_id: str, group: str) -> str | None:
        """Return bound prefix for a session if exists, without updating timestamp."""
        if not session_id:
            return None
        session_hash = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
        cur = self._conn.cursor()
        cur.execute(
            "SELECT prefix FROM bindings WHERE group_name = ? AND session_hash = ?",
            (group, session_hash),
        )
        row = cur.fetchone()
        return row[0] if row else None

    def get_active_counts(self, group: str, *, now: float | None = None) -> dict[str, int]:
        """Return map of prefix -> active binding count within the 6h window."""
        now_val = time.time() if now is None else float(now)
        cutoff = now_val - ACTIVE_BINDING_TTL_S
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT prefix, COUNT(*)
            FROM bindings
            WHERE group_name = ? AND updated_at >= ?
            GROUP BY prefix;
            """,
            (group, cutoff),
        )
        return {row[0]: int(row[1]) for row in cur.fetchall()}

    def _touch(self, group: str, session_hash: str, now: float) -> None:
        cur = self._conn.cursor()
        cur.execute(
            "UPDATE bindings SET updated_at = ? WHERE group_name = ? AND session_hash = ?",
            (now, group, session_hash),
        )

    def _put(self, group: str, session_hash: str, prefix: str, now: float) -> None:
        cur = self._conn.cursor()
        cur.execute(
            """
            INSERT INTO bindings (group_name, session_hash, prefix, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(group_name, session_hash) DO UPDATE SET
                prefix = excluded.prefix,
                updated_at = excluded.updated_at;
            """,
            (group, session_hash, prefix, now),
        )

    def _cooldown_until(self, group: str, prefix: str, model: str) -> float:
        """Effective cooldown: model-specific entry plus account-wide (AUTH) entry."""
        model_until = self._cooldowns.get((group, prefix, model), 0.0)
        account_until = self._cooldowns.get((group, prefix, None), 0.0)
        return max(model_until, account_until)

    def _cooldown_class(
        self, group: str, prefix: str, model: str, *, now: float | None = None,
    ) -> str | None:
        """Return the class that produced the currently effective cooldown."""
        model_key = (group, prefix, model)
        account_key = (group, prefix, None)
        model_until = self._cooldowns.get(model_key, 0.0)
        account_until = self._cooldowns.get(account_key, 0.0)
        if now is not None:
            if model_until <= now:
                model_until = 0.0
            if account_until <= now:
                account_until = 0.0
        # An account-wide AUTH cooldown wins ties with a model cooldown.  It is
        # the stricter explanation and must never be downgraded to quota evidence.
        if account_until > 0.0 and account_until >= model_until:
            return self._cooldown_classes.get(account_key)
        if model_until > 0.0:
            return self._cooldown_classes.get(model_key)
        return None

    def _all_accounts_exhausted(
        self,
        group: str,
        model: str,
        accounts: Mapping[str, AccountState],
        now: float,
    ) -> bool:
        """Prove that no structurally valid account has a non-quota explanation.

        This is deliberately stricter than ``all accounts are cooling``.  A
        capacity/rate-limit cooldown, unknown quota, or model-unavailable account
        is not evidence that the Plan is exhausted and must keep PAYG closed.
        """
        considered = 0
        for prefix, state in accounts.items():
            if state.disabled or state.invalid:
                continue
            # Official exhausted readouts set both remaining_fraction=0 and
            # allowed=False.  Consume the explicit quota evidence before the
            # generic model-unavailable check; otherwise known pool exhaustion
            # is silently downgraded to an unknown account failure.
            if state.remaining_fraction is not None and state.remaining_fraction <= 0.0:
                considered += 1
                continue
            if not state.allowed:
                return False
            considered += 1
            until = max(state.cooldown_until, self._cooldown_until(group, prefix, model))
            if (
                until <= now
                or self._cooldown_class(group, prefix, model, now=now) != QUOTA_EXHAUSTED
            ):
                return False
        return considered > 0

    @staticmethod
    def _is_structurally_usable(state: AccountState) -> bool:
        return (
            not state.disabled
            and not state.invalid
            and state.allowed
            and (state.remaining_fraction is None or state.remaining_fraction > 0.0)
        )

    def select(
        self,
        session_id: str | None,
        group: str,
        model: str,
        accounts: Mapping[str, AccountState],
        *,
        now: float | None = None,
        attempt: int = 0,
        excluded: Collection[str] | None = None,
        prefer_low_quota: bool = False,
        prefer_few_bindings: bool = False,
    ) -> AccountChoice:
        """Select an account prefix for a session request.

        - If session_id is empty, performs sharding without saving bindings.
        - ``excluded`` deduplicates accounts already tried in the current request only;
          it never creates persistent disables or cooldowns.
        - Existing binding:
          - Usable (not disabled/invalid/disallowed/exhausted, not excluded, delay <= 0):
            touches binding and returns immediately.
          - Disabled / invalid / disallowed model / remaining_fraction <= 0 / excluded:
            triggers failover to another eligible account.
          - Cooldown <= 120s (and not excluded): returns wait_s without switching or rebinding.
          - Cooldown > 120s: skips the cooling account during cooldown without probing
            and fails over (or returns earliest wait across all cooling accounts).
        - Cooldowns are keyed by (group, prefix, model); only AUTH is account-wide.
        - New session / failover:
          - Filters usable accounts (not excluded, not disabled, not invalid, allowed,
            known quota > 0 or unknown, not in cooldown).
          - Groups into 5% quota buckets (QUOTA_BUCKET = 0.05).
          - Super ranks by live calls, then recent bindings, then highest bucket.
          - Chooses the highest bucket by default (unspecified), or the lowest
            bucket when ``prefer_low_quota`` is set (sub), so the fat accounts stay
            available for super; ties break by fewest active bindings (6h window),
            then least recently used, then index in accounts mapping.
          - If all usable accounts have unknown quota (remaining_fraction is None),
            falls back to least active bindings and returns AccountChoice with unknown=True.
          - If all eligible non-excluded accounts are in cooldown, returns the shortest wait_s.
        """
        _ = attempt  # Kept in signature for API backward compatibility.
        now_val = time.time() if now is None else float(now)
        excluded_set = frozenset(excluded) if excluded else frozenset()

        if not session_id:
            return self._choose_new(
                group, model, accounts, now=now_val, excluded=excluded_set,
                prefer_low_quota=prefer_low_quota, prefer_few_bindings=prefer_few_bindings,
            )

        session_hash = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
        cur = self._conn.cursor()
        cur.execute(
            "SELECT prefix FROM bindings WHERE group_name = ? AND session_hash = ?",
            (group, session_hash),
        )
        row = cur.fetchone()
        bound_prefix = row[0] if row else None

        if (
            bound_prefix is not None
            and bound_prefix in accounts
            and bound_prefix not in excluded_set
        ):
            state = accounts[bound_prefix]
            if self._is_structurally_usable(state):
                effective_cooldown = max(
                    state.cooldown_until,
                    self._cooldown_until(group, bound_prefix, model),
                )
                delay = max(0.0, effective_cooldown - now_val)

                if delay <= 0.0:
                    self._touch(group, session_hash, now_val)
                    state.last_used = now_val
                    return AccountChoice(
                        prefix=bound_prefix,
                        wait_s=0.0,
                        unknown=(state.remaining_fraction is None),
                    )

                # Short cooldown (<= 120s): bounded wait without rebinding
                if delay <= SHORT_COOLDOWN_MAX_S:
                    return AccountChoice(
                        prefix=None,
                        wait_s=delay,
                        unknown=(state.remaining_fraction is None),
                        all_accounts_exhausted=self._all_accounts_exhausted(
                            group, model, accounts, now_val,
                        ),
                    )
                # Long cooldown (> 120s): skip without probing and fail over below.

        # New session, or bound account requires failover / is excluded
        choice = self._choose_new(
            group, model, accounts, now=now_val, excluded=excluded_set,
            prefer_low_quota=prefer_low_quota, prefer_few_bindings=prefer_few_bindings,
        )
        if choice.prefix is not None:
            self._put(group, session_hash, choice.prefix, now_val)
        return choice

    def snapshot(
        self,
        group: str,
        model: str,
        accounts: Mapping[str, AccountState],
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Return a read-only view of account eligibility, cooldowns, and binding counts.

        Uses ``get_active_counts`` directly without touching bindings, mutating state,
        exposing session hashes, or issuing external requests.
        """
        now_val = time.time() if now is None else float(now)
        active_counts = self.get_active_counts(group, now=now_val)
        rows: list[dict[str, Any]] = []
        for prefix, state in accounts.items():
            effective_cooldown = max(
                state.cooldown_until,
                self._cooldown_until(group, prefix, model),
            )
            cooldown_remaining_s = max(0.0, effective_cooldown - now_val)
            cooldown_until = effective_cooldown if cooldown_remaining_s > 0.0 else 0.0

            if state.disabled:
                eligible, reason = False, "disabled"
            elif state.invalid:
                eligible, reason = False, "invalid"
            elif state.remaining_fraction is not None and state.remaining_fraction <= 0.0:
                eligible, reason = False, "quota_exhausted"
            elif not state.allowed:
                eligible, reason = False, "model_unavailable"
            elif cooldown_remaining_s > 0.0:
                eligible, reason = False, "cooldown"
            elif state.remaining_fraction is None:
                eligible, reason = True, "unknown"
            else:
                eligible, reason = True, "ready"

            rows.append(
                {
                    "id": prefix,
                    "remaining_fraction": state.remaining_fraction,
                    "eligible": eligible,
                    "reason": reason,
                    "cooldown_until": cooldown_until,
                    "cooldown_remaining_s": cooldown_remaining_s,
                    "bindings": active_counts.get(prefix, 0),
                }
            )
        return rows

    def _choose_new(
        self,
        group: str,
        model: str,
        accounts: Mapping[str, AccountState],
        *,
        now: float,
        excluded: frozenset[str] = frozenset(),
        prefer_low_quota: bool = False,
        prefer_few_bindings: bool = False,
    ) -> AccountChoice:
        if not accounts:
            return AccountChoice(prefix=None, wait_s=0.0, unknown=False)

        usable_entries: list[tuple[int, str, AccountState]] = []
        cooling_delays: list[float] = []

        for idx, (prefix, state) in enumerate(accounts.items()):
            if prefix in excluded or not self._is_structurally_usable(state):
                continue
            effective_cooldown = max(
                state.cooldown_until,
                self._cooldown_until(group, prefix, model),
            )
            delay = max(0.0, effective_cooldown - now)
            if delay > 0.0:
                cooling_delays.append(delay)
            else:
                usable_entries.append((idx, prefix, state))

        if not usable_entries:
            all_exhausted = self._all_accounts_exhausted(
                group, model, accounts, now,
            )
            if cooling_delays:
                return AccountChoice(
                    prefix=None,
                    wait_s=min(cooling_delays),
                    unknown=False,
                    all_accounts_exhausted=all_exhausted,
                )
            return AccountChoice(
                prefix=None,
                wait_s=0.0,
                unknown=False,
                all_accounts_exhausted=all_exhausted,
            )

        active_counts = self.get_active_counts(group, now=now)

        known_entries = [
            (idx, prefix, state)
            for idx, prefix, state in usable_entries
            if state.remaining_fraction is not None
        ]

        if known_entries:
            best_candidate = None
            best_tuple = None
            for idx, prefix, state in known_entries:
                # AccountState guarantees a finite value within [0, 1].
                bucket = int(round(float(state.remaining_fraction) / QUOTA_BUCKET))
                count = active_counts.get(prefix, 0)
                last_used = float(state.last_used or 0.0)

                # Super 先比实时负载，再比近期绑定数和余量；Sub 仍先选低余量档。
                bucket_rank = -bucket if prefer_low_quota else bucket
                rank = (-state.live_calls, -count, bucket_rank) if prefer_few_bindings else (bucket_rank, -count)
                cand_tuple = (*rank, -last_used, -idx)
                if best_tuple is None or cand_tuple > best_tuple:
                    best_tuple = cand_tuple
                    best_candidate = (prefix, state)

            assert best_candidate is not None
            best_prefix, best_state = best_candidate
            best_state.last_used = now
            return AccountChoice(prefix=best_prefix, wait_s=0.0, unknown=False)
        else:
            # All usable accounts have unknown quota (remaining_fraction is None).
            # Fallback semantics: choose by least active bindings, least recently used, index.
            best_candidate = None
            best_tuple = None
            for idx, prefix, state in usable_entries:
                count = active_counts.get(prefix, 0)
                last_used = float(state.last_used or 0.0)
                cand_tuple = (-state.live_calls if prefer_few_bindings else 0, -count, -last_used, -idx)
                if best_tuple is None or cand_tuple > best_tuple:
                    best_tuple = cand_tuple
                    best_candidate = (prefix, state)

            assert best_candidate is not None
            best_prefix, best_state = best_candidate
            best_state.last_used = now
            return AccountChoice(prefix=best_prefix, wait_s=0.0, unknown=True)

    def note_failure(
        self,
        group: str,
        prefix: str,
        model: str,
        error_class: str,
        retry_after_s: float | None = None,
        *,
        now: float | None = None,
        max_cooldown_s: float | None = None,
    ) -> float:
        """Record an upstream failure for an account prefix and calculate cooldown.

        Consumes classify_error error_class strings.
        Does NOT create a persistent SQLite failure table (in-memory tracking only).
        Quota/capacity/model failures are scoped to (group, prefix, model); only a real
        AUTH failure is tracked account-wide. Returns the cooldown_until epoch timestamp
        (0.0 if no cooldown was applied). 合法的 max_cooldown_s 在解析默认值或
        Retry-After 后封顶；未传或非正/非有限数值保持原有冷却语义。
        """
        now_val = time.time() if now is None else float(now)

        # Client-side / non-account errors: do not penalize account
        if error_class in (INVALID_REQUEST, EMPTY_TEXT, OK):
            return 0.0

        if retry_after_s is not None and retry_after_s > 0:
            duration = float(retry_after_s)
        else:
            if error_class == RATE_LIMIT:
                duration = 60.0
            elif error_class == CAPACITY_SHED:
                duration = 15.0
            elif error_class == QUOTA_EXHAUSTED:
                duration = 3600.0
            elif error_class in (AUTH, REGION_BLOCKED):
                duration = 86400.0
            elif error_class == MODEL_UNAVAILABLE:
                duration = 3600.0
            elif error_class in (SERVER_ERROR, TIMEOUT, UNKNOWN):
                duration = 30.0
            else:
                duration = 30.0

        if (isinstance(max_cooldown_s, (int, float))
                and not isinstance(max_cooldown_s, bool)
                and math.isfinite(max_cooldown_s) and max_cooldown_s > 0):
            duration = min(duration, float(max_cooldown_s))

        cooldown_until = now_val + duration
        # AUTH 是账号级失效（401/403 凭据坏了），可账号级处理；
        # 其余错误（尤其 model 额度/容量）绝不能变成全账号禁令。
        key = (group, prefix, None) if error_class == AUTH else (group, prefix, model)
        self._cooldowns[key] = cooldown_until
        self._cooldown_classes[key] = error_class
        return cooldown_until

    def note_success(self, group: str, prefix: str, model: str | None = None) -> None:
        """Clear failure cooldown(s) for an account prefix.

        With ``model``, only that model's entry is cleared (a success on model B does
        not prove model A's quota recovered). Without ``model``, every entry for the
        account is cleared, including an account-wide AUTH cooldown.
        """
        if model is not None:
            key = (group, prefix, model)
            self._cooldowns.pop(key, None)
            self._cooldown_classes.pop(key, None)
            return
        for key in [k for k in self._cooldowns if k[0] == group and k[1] == prefix]:
            del self._cooldowns[key]
            self._cooldown_classes.pop(key, None)

    def import_legacy_bindings(
        self,
        source_db: str | Path,
        group: str,
        account_prefixes: Mapping[str, str],
    ) -> dict[str, int]:
        """Import legacy ``bindings(session, account, updated_at)`` rows into this DB.

        - The source is opened read-only and is never modified.
        - Legacy ``session`` values are already 64-char SHA-256 hex hashes: they are
          stored as-is and are NOT hashed a second time.
        - ``account`` values are emails; they are translated only through the explicit
          ``account_prefixes`` mapping. Unknown accounts are skipped and counted; no
          prefix is ever fabricated.
        - Node millisecond timestamps are converted to epoch seconds; a NULL legacy
          timestamp is preserved as 0.0 (historical, outside the active window).
        - Rows are streamed one by one (no unbounded fetchall).
        - Existing bindings in the target are never overwritten by the old snapshot.

        Returns ``{"imported": n, "skipped_unknown_account": m}``.
        """
        source_path = Path(source_db).resolve()
        if not source_path.is_file():
            raise FileNotFoundError(f"legacy bindings database not found: {source_path}")

        src = sqlite3.connect(f"{source_path.as_uri()}?mode=ro", uri=True)
        try:
            src_cur = src.cursor()
            src_cur.execute("PRAGMA table_info(bindings);")
            src_cols = {row[1] for row in src_cur.fetchall()}
            if not _LEGACY_BINDING_COLUMNS <= src_cols:
                missing = ", ".join(sorted(_LEGACY_BINDING_COLUMNS - src_cols))
                raise sqlite3.DatabaseError(
                    f"source database has no compatible legacy bindings table (missing: {missing})"
                )

            imported = 0
            skipped_unknown_account = 0
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                src_cur.execute(
                    "SELECT session, account, updated_at FROM bindings ORDER BY updated_at;"
                )
                for session, account, updated_at in src_cur:
                    if not isinstance(session, str) or not _SHA256_HEX_RE.fullmatch(session):
                        # 原文 session 不落库，也不在这里重新 hash 掩盖问题。
                        raise ValueError(
                            "legacy session is not a 64-char lowercase SHA-256 hex digest; "
                            "refusing to persist a raw session or hash it twice"
                        )
                    prefix = account_prefixes.get(account) if isinstance(account, str) else None
                    if not isinstance(prefix, str) or not prefix:
                        skipped_unknown_account += 1
                        continue

                    if updated_at is None:
                        updated_epoch = 0.0
                    else:
                        try:
                            raw_ts = float(updated_at)
                        except (TypeError, ValueError) as exc:
                            raise ValueError(
                                f"invalid legacy updated_at for session {session}: {updated_at!r}"
                            ) from exc
                        # Node Date.now() is milliseconds; older snapshots may already be seconds.
                        updated_epoch = raw_ts / 1000.0 if abs(raw_ts) > 1e11 else raw_ts

                    cur.execute(
                        """
                        INSERT OR IGNORE INTO bindings
                            (group_name, session_hash, prefix, updated_at)
                        VALUES (?, ?, ?, ?);
                        """,
                        (group, session, prefix, updated_epoch),
                    )
                    if cur.rowcount > 0:
                        imported += 1
                cur.execute("COMMIT")
            except BaseException:
                cur.execute("ROLLBACK")
                raise
        finally:
            src.close()

        return {"imported": imported, "skipped_unknown_account": skipped_unknown_account}
