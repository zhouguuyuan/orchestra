"""Local SQLite quota ledger.

Design for reservation before request completion:
    available = limit - (settled charges + unexpired open reservations)

Reserve and settle separately; intermediate funds are frozen, with transactional
writes. QuotaManager separately reads admission through can_reserve; this class provides no
cross-process atomic check-and-reserve guarantee. Atomic SQLite writes do not prove no overselling.

Single-file multiprocess SQLite with check_same_thread=False and WAL.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path


def read_disabled_providers(path: str | Path | None) -> frozenset[str]:
    """Read native disabled state only; an explicit unreadable ledger fails without creating/modifying it."""
    if path is None:
        return frozenset()
    try:
        connection = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        try:
            return frozenset(row[0] for row in connection.execute(
                "SELECT provider_id FROM provider_controls WHERE disabled=1"
            ))
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as exc:
        raise ValueError("Cannot read production channel disabled state; inspect ledger path/read permissions") from exc


SCHEMA = """
CREATE TABLE IF NOT EXISTS charges (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    ts      REAL NOT NULL,
    amount  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_charges_provider_ts ON charges(provider, ts);

CREATE TABLE IF NOT EXISTS reservations (
    id          TEXT PRIMARY KEY,
    provider    TEXT NOT NULL,
    ts          REAL NOT NULL,
    amount      REAL NOT NULL,
    expires_at  REAL NOT NULL,
    state       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_res_provider_state ON reservations(provider, state);

-- Manual controls persist disabled providers only.
-- Missing row means enabled, avoiding backfill for historical/first-start ledgers.
CREATE TABLE IF NOT EXISTS provider_controls (
    provider_id TEXT PRIMARY KEY,
    disabled    INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1))
);

-- Request-attempt records are audit/provenance only, not quota inputs.
-- Preserve the entire caller record JSON, including usage=null without inference.
CREATE TABLE IF NOT EXISTS request_attempts (
    id          TEXT PRIMARY KEY,
    request_id  TEXT NOT NULL,
    project_id  TEXT,
    mission_id  TEXT,
    task_id     TEXT,
    run_id      TEXT,
    role        TEXT,
    ts          REAL NOT NULL,
    payload     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_request_attempts_project ON request_attempts(project_id);
CREATE INDEX IF NOT EXISTS idx_request_attempts_run ON request_attempts(run_id);
CREATE INDEX IF NOT EXISTS idx_request_attempts_task ON request_attempts(task_id);
"""

# Persistable safe IDs: ASCII allowlist, at most 128 characters, no controls/path separators/injection.
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def _validated_id(value: object, field: str) -> str:
    """Validate and return a safe ID; None/nonstrings/invalid characters raise ValueError."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a nonempty string")
    if not _SAFE_ID_RE.fullmatch(value):
        raise ValueError(
            f"{field} allows ASCII [A-Za-z0-9_.:-] only, at most 128 characters: {value!r}"
        )
    return value


def _optional_id(value: object, field: str) -> str | None:
    """Nullable ID: retain None, otherwise validate."""
    if value is None:
        return None
    return _validated_id(value, field)


def _finite_number(value: object, field: str) -> float:
    """Convert numbers before write transactions so NaN-to-NULL/overflow cannot leave partial writes."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} must be a finite number")
    return number


class Ledger:
    def __init__(
        self, path: str | Path, default_ttl_s: float = 900.0, *, read_only: bool = False,
    ) -> None:
        self.path = str(path)
        self.default_ttl_s = _finite_number(default_ttl_s, "default_ttl_s")
        self._lock = threading.Lock()
        if read_only:
            if self.path == ":memory:":
                raise ValueError("Read-only ledger must be an existing database file")
            uri = Path(self.path).expanduser().resolve().as_uri() + "?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            return
        # Default ./.orchestra/ledger.db may have no parent directory on first run.
        # SQLite does not create directories and otherwise emits "unable to open database file" --
        # an unrelated-looking error that blocks first startup.
        if self.path != ":memory:":
            Path(self.path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------------ Writes

    def purge_expired(self, now: float | None = None) -> int:
        """Release expired reservations; a crashed request must not permanently leak quota."""
        now = _finite_number(time.time() if now is None else now, "now")
        with self._lock:
            cur = self._conn.execute(
                "UPDATE reservations SET state='released' "
                "WHERE state='open' AND expires_at <= ?",
                (now,),
            )
            self._conn.commit()
            return cur.rowcount

    def reserve(
        self, provider: str, amount: float, ttl_s: float | None = None,
        now: float | None = None,
    ) -> str:
        """Reserve quota atomically after caller can_reserve checks; the preceding check is separate."""
        now = _finite_number(time.time() if now is None else now, "now")
        amount = _finite_number(amount, "amount")
        ttl = _finite_number(self.default_ttl_s if ttl_s is None else ttl_s, "ttl_s")
        expires_at = _finite_number(now + ttl, "expires_at")
        rid = uuid.uuid4().hex
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(
                "INSERT INTO reservations(id, provider, ts, amount, expires_at, state) "
                "VALUES(?,?,?,?,?,'open')",
                (rid, provider, now, amount, expires_at),
            )
            self._conn.commit()
        return rid

    def settle(self, rid: str, actual: float, now: float | None = None) -> None:
        """Settle reserved funds into actual charges from upstream usage, or estimates when usage is absent."""
        now = _finite_number(time.time() if now is None else now, "now")
        actual = _finite_number(actual, "actual")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT provider FROM reservations WHERE id=? AND state='open'", (rid,)
            ).fetchone()
            if row is None:
                self._conn.rollback()
                return
            self._conn.execute(
                "UPDATE reservations SET state='settled' WHERE id=?", (rid,)
            )
            self._conn.execute(
                "INSERT INTO charges(provider, ts, amount) VALUES(?,?,?)",
                (row[0], now, actual),
            )
            self._conn.commit()

    def release(self, rid: str) -> None:
        """Failure path: return the full reservation."""
        with self._lock:
            self._conn.execute(
                "UPDATE reservations SET state='released' WHERE id=? AND state='open'",
                (rid,),
            )
            self._conn.commit()

    def record(self, provider: str, amount: float, now: float | None = None) -> None:
        """Direct settled consumption for external reconciliation/manual backfill."""
        now = _finite_number(time.time() if now is None else now, "now")
        amount = _finite_number(amount, "amount")
        with self._lock:
            self._conn.execute(
                "INSERT INTO charges(provider, ts, amount) VALUES(?,?,?)",
                (provider, now, amount),
            )
            self._conn.commit()

    # ------------------------------------------------------- Request-attempt records

    def record_request(self, record: dict) -> str:
        """Persist one request attempt, including retries, and return its record ID.

        - `id` Default uuid4 hex; explicitly duplicated IDs reject with ValueError,
          keeping retry records independent without double counting.
        - `request_id` Required safe ID; project/mission/task/run/role may be null.
        - `ts` Default time.time(); explicit timestamps must be finite numbers, rejecting NaN/inf/bool,
          while allowing zero and finite negative epochs.
        - `payload` Preserve full record JSON and retain usage=null as None,
          never guess or fill missing values.
        """
        if not isinstance(record, dict):
            raise TypeError("record must be dict")
        raw = dict(record)

        rid = raw.get("id")
        rid = uuid.uuid4().hex if rid is None else _validated_id(rid, "id")
        request_id = _validated_id(raw.get("request_id"), "request_id")
        project_id = _optional_id(raw.get("project_id"), "project_id")
        mission_id = _optional_id(raw.get("mission_id"), "mission_id")
        task_id = _optional_id(raw.get("task_id"), "task_id")
        run_id = _optional_id(raw.get("run_id"), "run_id")
        role = _optional_id(raw.get("role"), "role")
        ts = raw.get("ts")
        if ts is None:
            ts = time.time()
        else:
            # Reject nonfinite timestamps before any transaction/write: NaN becomes SQLite NULL,
            # inf corrupts ordering/windows, and bool is rejected despite being an int subclass.
            if isinstance(ts, bool):
                raise ValueError("ts must be finite; bool rejected")
            try:
                ts = float(ts)
            except (TypeError, ValueError) as exc:
                raise ValueError("ts must be finite") from exc
            if not math.isfinite(ts):
                raise ValueError("ts must be finite")

        # ensure_ascii=False preserves original text; sort_keys makes equal content stable/comparable.
        payload = json.dumps(raw, ensure_ascii=False, sort_keys=True)

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "INSERT INTO request_attempts("
                    "id, request_id, project_id, mission_id, task_id, run_id, role, ts, payload"
                    ") VALUES(?,?,?,?,?,?,?,?,?)",
                    (rid, request_id, project_id, mission_id, task_id, run_id,
                     role, ts, payload),
                )
            except sqlite3.IntegrityError as exc:
                self._conn.rollback()
                # Only primary-key conflicts mean duplicate IDs; other integrity failures
                # such as NOT NULL/CHECK retain actual SQLite reasons rather than false duplicate claims.
                message = str(exc)
                is_duplicate_id = (
                    getattr(exc, "sqlite_errorname", "") == "SQLITE_CONSTRAINT_PRIMARYKEY"
                    or "UNIQUE constraint failed: request_attempts.id" in message
                )
                if is_duplicate_id:
                    raise ValueError(f"Duplicate request-attempt ID: {rid}") from exc
                raise
            except Exception:
                self._conn.rollback()
                raise
            self._conn.commit()
        return rid

    def request_records(
        self, *, project_id: str | None = None, run_id: str | None = None,
        task_id: str | None = None, limit: int = 100,
    ) -> list[dict]:
        """Read attempts by filters, newest timestamp first, then descending ID.

        Bind every filter parameter, never interpolate into SQL; `limit` must be int, not bool,
        within 1..1000. Parsed payloads return dictionaries, retaining usage=null as None.
        """
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise TypeError("limit must be int; bool rejected")
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be within 1..1000")

        clauses: list[str] = []
        params: list[object] = []
        for column, value in (
            ("project_id", project_id),
            ("run_id", run_id),
            ("task_id", task_id),
        ):
            if value is None:
                continue
            clauses.append(f"{column}=?")  # column comes from a fixed allowlist, never user input.
            params.append(_validated_id(value, column))

        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            "SELECT id, request_id, project_id, mission_id, task_id, run_id, role, ts, payload "
            "FROM request_attempts" + where + " ORDER BY ts DESC, id DESC LIMIT ?"
        )
        params.append(limit)

        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()

        out: list[dict] = []
        for row in rows:
            try:
                payload = json.loads(row[8])
            except (TypeError, ValueError):
                payload = row[8]
            out.append({
                "id": row[0],
                "request_id": row[1],
                "project_id": row[2],
                "mission_id": row[3],
                "task_id": row[4],
                "run_id": row[5],
                "role": row[6],
                "ts": row[7],
                "payload": payload,
            })
        return out

    # ------------------------------------------------------------------ Reads

    def usage(self, provider: str, start: float, end: float,
              now: float | None = None) -> float:
        """Window consumption equals settled charges plus unexpired reservations."""
        now = time.time() if now is None else now
        with self._lock:
            c = self._conn.execute(
                "SELECT COALESCE(SUM(amount),0) FROM charges "
                "WHERE provider=? AND ts>=? AND ts<=?",
                (provider, start, end),
            ).fetchone()[0]
            r = self._conn.execute(
                "SELECT COALESCE(SUM(amount),0) FROM reservations "
                "WHERE provider=? AND state='open' AND expires_at>? AND ts>=? AND ts<=?",
                (provider, now, start, end),
            ).fetchone()[0]
        return float(c) + float(r)

    def oldest_charge_ts(self, provider: str, start: float, end: float,
                         now: float | None = None) -> float | None:
        """Oldest charge time within the window determines rolling reset_at."""
        now = time.time() if now is None else now
        with self._lock:
            a = self._conn.execute(
                "SELECT MIN(ts) FROM charges WHERE provider=? AND ts>=? AND ts<=?",
                (provider, start, end),
            ).fetchone()[0]
            b = self._conn.execute(
                "SELECT MIN(ts) FROM reservations "
                "WHERE provider=? AND state='open' AND expires_at>? AND ts>=? AND ts<=?",
                (provider, now, start, end),
            ).fetchone()[0]
        vals = [v for v in (a, b) if v is not None]
        return min(vals) if vals else None

    def stats(self) -> dict[str, int]:
        with self._lock:
            ch = self._conn.execute("SELECT COUNT(*) FROM charges").fetchone()[0]
            op = self._conn.execute(
                "SELECT COUNT(*) FROM reservations WHERE state='open'"
            ).fetchone()[0]
        return {"charges": int(ch), "open_reservations": int(op)}

    # ------------------------------------------------------------------ Maintenance

    def providers(self) -> list[str]:
        """Sorted ledger-subject names seen in charges or reservations.

        Not provider names: one quota subject may serve several protocol legs.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT provider FROM charges "
                "UNION SELECT provider FROM reservations ORDER BY 1"
            ).fetchall()
        return [r[0] for r in rows]

    # ------------------------------------------------------------------ Manual controls

    def is_provider_disabled(self, provider_id: str) -> bool:
        """Whether the channel is manually disabled.

        Missing record means enabled, preserving historical/first-start behavior. State
        persists in existing SQLite across app rebuild/page refresh without silent reactivation.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT disabled FROM provider_controls WHERE provider_id=?",
                (provider_id,),
            ).fetchone()
        return bool(row[0]) if row is not None else False

    def set_provider_disabled(self, provider_id: str, disabled: bool) -> None:
        """Idempotent manual enable/disable.

        Accept actual bool only: treating `"false"` as True would make unchecking
        keep a channel disabled. Enabling deletes the record, avoiding divergent
        zero-row and missing-row defaults.
        """
        if not isinstance(disabled, bool):
            raise TypeError("disabled must be bool")
        with self._lock:
            if disabled:
                self._conn.execute(
                    "INSERT OR REPLACE INTO provider_controls(provider_id, disabled) "
                    "VALUES(?, 1)",
                    (provider_id,),
                )
            else:
                self._conn.execute(
                    "DELETE FROM provider_controls WHERE provider_id=?", (provider_id,)
                )
            self._conn.commit()

    def migrate_keys(self, mapping: dict[str, str]) -> tuple[int, int]:
        """Merge every row under old names into new ledger keys in one transaction.

        This merge is irreversible: per-leg historical spending cannot be separated afterward.
        Callers must first `backup_to` first.

        :param mapping (dict): old keys to new keys; `old == new` entries are skipped
        :return: (changed charges rows, changed reservations rows)
        """
        ch = rv = 0
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            for old, new in mapping.items():
                if old == new:
                    continue
                ch += self._conn.execute(
                    "UPDATE charges SET provider=? WHERE provider=?", (new, old)
                ).rowcount
                rv += self._conn.execute(
                    "UPDATE reservations SET provider=? WHERE provider=?", (new, old)
                ).rowcount
            self._conn.commit()
        return ch, rv

    def backup_to(self, path: str | Path) -> Path:
        """Consistent snapshot.

        Never merely `cp ledger.db` because WAL may hold recent writes in `-wal`;
        copying only the main file silently loses the newest, most important ledger records.
        Use SQLite’s backup API regardless of WAL state.
        """
        dst_path = Path(path).expanduser()
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        dst = sqlite3.connect(str(dst_path))
        try:
            with self._lock:
                self._conn.backup(dst)
        finally:
            dst.close()
        return dst_path
