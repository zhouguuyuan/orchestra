"""Tests for CpaAccountAffinity.

Verifies:
- Real SQLite reopening across instances
- Cross-model persistence using same (group, session) binding
- Sharding across accounts by 5% quota buckets and least active bindings
- Short cooldown wait (<= 120s) without rebinding
- Long cached cooldown (> 120s) skips bound account without probing and fails over
- Earliest wait returned when all eligible accounts are in cooldown
- Failover on invalid, disabled, disallowed model, or known zero remaining_fraction
- Single-request excluded deduplication without persistent disable
- Read-only snapshot view and binding isolation
- Switch account after real failure (note_failure)
- Cooldowns are model-scoped; only AUTH is account-wide
- Unknown quota is never faked as full quota; fallback marks unknown=True
- AccountState rejects bool/NaN/inf/out-of-range remaining_fraction
- 6-hour active binding window expiration and preservation of old sessions
- Raw session ID never persisted to disk (only SHA-256 hash)
- Corrupted database is never silently deleted
- DB file permissions 0600
- Pure time injection (now=...), zero sleep
- Legacy schema is rejected (never auto-migrated/dropped)
- import_legacy_bindings streams a real legacy DB with explicit account mapping
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path

import pytest

from orchestra.cliproxy_affinity import (
    ACTIVE_BINDING_TTL_S,
    AccountState,
    CpaAccountAffinity,
)


@pytest.fixture
def temp_db_path(tmp_path: Path) -> Path:
    db_dir = tmp_path / "affinity_store"
    return db_dir / "cpa_sessions.sqlite"


def _create_legacy_db(path: Path, rows: list[tuple[str, str | None, float | None]]) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE bindings (session TEXT PRIMARY KEY, account TEXT, updated_at REAL);"
    )
    conn.executemany(
        "INSERT INTO bindings (session, account, updated_at) VALUES (?, ?, ?);", rows
    )
    conn.commit()
    conn.close()


def test_reopen_sqlite_and_cross_model_same_prefix(temp_db_path: Path) -> None:
    """Sessions survive restart, stay on bound prefix, and persist across models."""
    now = 1700000000.0
    group = "cpa-google"
    accounts = {
        "acc_1": AccountState(remaining_fraction=0.9),
        "acc_2": AccountState(remaining_fraction=0.9),
    }

    # 1. First selection creates binding
    affinity = CpaAccountAffinity(temp_db_path)
    choice1 = affinity.select("session-alpha", group, "gemini-2.5-flash", accounts, now=now)
    assert choice1.prefix in ("acc_1", "acc_2")
    bound = choice1.prefix
    assert choice1.wait_s == 0.0

    # 2. Cross-model call with same session uses same prefix
    choice2 = affinity.select("session-alpha", group, "gemini-3.8-flash-tiered", accounts, now=now + 5)
    assert choice2.prefix == bound

    # 3. Close and reopen with fresh instance
    affinity.close()
    affinity2 = CpaAccountAffinity(temp_db_path)
    choice3 = affinity2.select("session-alpha", group, "claude-opus-4-6-thinking", accounts, now=now + 10)
    assert choice3.prefix == bound
    affinity2.close()


def test_sharding_and_quota_buckets(temp_db_path: Path) -> None:
    """New sessions spread by quota bucket and least active count; bindings never move."""
    now = 1700000000.0
    group = "cpa-google"
    accounts = {
        "low": AccountState(remaining_fraction=0.05, last_used=1.0),
        "high_a": AccountState(remaining_fraction=0.90, last_used=2000.0),
        "high_b": AccountState(remaining_fraction=0.90, last_used=1000.0),
    }

    affinity = CpaAccountAffinity(temp_db_path)

    # high_b has smaller last_used (1000 vs 2000) -> selected first
    c1 = affinity.select("s1", group, "model-x", accounts, now=now)
    assert c1.prefix == "high_b"

    # high_a now has 0 active bindings while high_b has 1 -> high_a selected
    c2 = affinity.select("s2", group, "model-x", accounts, now=now + 1)
    assert c2.prefix == "high_a"

    # s1 calls again -> stays on high_b even if another account is touched
    c1_again = affinity.select("s1", group, "model-x", accounts, now=now + 2)
    assert c1_again.prefix == "high_b"

    # s3 arrives: high_a and high_b are bucket 18 (0.9), low is bucket 1 (0.05)
    c3 = affinity.select("s3", group, "model-x", accounts, now=now + 3)
    assert c3.prefix in ("high_a", "high_b")
    assert c3.prefix != "low"

    # When high accounts run out of quota, low account is selected
    accounts["high_a"].remaining_fraction = 0.0
    accounts["high_b"].remaining_fraction = 0.0
    c4 = affinity.select("s4", group, "model-x", accounts, now=now + 4)
    assert c4.prefix == "low"

    affinity.close()


def test_short_cooldown_returns_wait_without_rebinding(temp_db_path: Path) -> None:
    """Short cooldown (<= 120s) returns wait_s and does not rebind session."""
    now = 1700000000.0
    group = "cpa-google"
    accounts = {
        "acc_a": AccountState(remaining_fraction=0.9),
        "acc_b": AccountState(remaining_fraction=0.9),
    }

    affinity = CpaAccountAffinity(temp_db_path)
    c1 = affinity.select("sess_short", group, "model-m", accounts, now=now)
    assert c1.prefix == "acc_a"

    # acc_a enters short cooldown of 15 seconds (<= 120s)
    accounts["acc_a"].cooldown_until = now + 15.0

    # select returns wait_s=15.0 and prefix=None without switching to acc_b
    waiting = affinity.select("sess_short", group, "model-m", accounts, now=now)
    assert waiting.prefix is None
    assert waiting.wait_s == 15.0

    # Verify session is still bound to acc_a in DB
    assert affinity.get_binding("sess_short", group) == "acc_a"

    # Once cooldown expires, acc_a is returned again
    resumed = affinity.select("sess_short", group, "model-m", accounts, now=now + 16.0)
    assert resumed.prefix == "acc_a"
    assert resumed.wait_s == 0.0

    affinity.close()


def test_long_cooldown_skips_without_probe_and_fails_over(temp_db_path: Path) -> None:
    """Cached long limit (> 120s) skips bound account without probing and fails over."""
    now = 1700000000.0
    group = "cpa-google"
    accounts = {
        "acc_a": AccountState(remaining_fraction=0.9),
        "acc_b": AccountState(remaining_fraction=0.9),
    }

    affinity = CpaAccountAffinity(temp_db_path)
    c1 = affinity.select("sess_long", group, "model-m", accounts, now=now)
    assert c1.prefix == "acc_a"

    # Cached limit indicates 300s cooldown (> 120s)
    accounts["acc_a"].cooldown_until = now + 300.0

    # attempt=0 skips acc_a without probing, switches to acc_b, and rebinds
    failover = affinity.select("sess_long", group, "model-m", accounts, now=now, attempt=0)
    assert failover.prefix == "acc_b"
    assert failover.wait_s == 0.0

    # Session is now permanently rebound to acc_b
    assert affinity.get_binding("sess_long", group) == "acc_b"

    # Even if acc_a cooldown expires later, sess_long stays on acc_b
    accounts["acc_a"].cooldown_until = 0.0
    stable = affinity.select("sess_long", group, "model-m", accounts, now=now + 400.0)
    assert stable.prefix == "acc_b"

    affinity.close()


def test_failover_on_disabled_invalid_and_model_not_allowed(temp_db_path: Path) -> None:
    """Invalid, disabled, or model-not-allowed triggers necessary failover."""
    now = 1700000000.0
    group = "cpa-google"
    accounts = {
        "acc_1": AccountState(remaining_fraction=0.9),
        "acc_2": AccountState(remaining_fraction=0.9),
    }

    affinity = CpaAccountAffinity(temp_db_path)
    c1 = affinity.select("s_dis", group, "m1", accounts, now=now)
    assert c1.prefix == "acc_1"

    # Case 1: disabled
    accounts["acc_1"].disabled = True
    c_dis = affinity.select("s_dis", group, "m1", accounts, now=now + 1)
    assert c_dis.prefix == "acc_2"

    # Reset
    accounts["acc_1"].disabled = False
    accounts["acc_2"].disabled = False

    # Case 2: invalid
    affinity.select("s_inv", group, "m1", accounts, now=now)
    assert affinity.get_binding("s_inv", group) == "acc_1"
    accounts["acc_1"].invalid = True
    c_inv = affinity.select("s_inv", group, "m1", accounts, now=now + 2)
    assert c_inv.prefix == "acc_2"

    # Case 3: model not allowed
    accounts["acc_1"].invalid = False
    accounts["acc_2"].allowed = False
    # acc_2 is bound to s_inv now, but not allowed for m2 -> fails over back to acc_1
    c_allow = affinity.select("s_inv", group, "m2", accounts, now=now + 3)
    assert c_allow.prefix == "acc_1"

    affinity.close()


def test_note_failure_and_switch_after_real_failure(temp_db_path: Path) -> None:
    """note_failure calculates cooldowns correctly and facilitates switching."""
    now = 1700000000.0
    group = "cpa-google"
    accounts = {
        "acc_a": AccountState(remaining_fraction=0.9),
        "acc_b": AccountState(remaining_fraction=0.9),
    }

    affinity = CpaAccountAffinity(temp_db_path)
    c1 = affinity.select("s_fail", group, "m", accounts, now=now)
    assert c1.prefix == "acc_a"

    # 1. Client error (invalid_request) does NOT penalize account
    until_inv = affinity.note_failure(group, "acc_a", "m", "invalid_request", retry_after_s=None, now=now)
    assert until_inv == 0.0

    # 2. Long rate limit with retry_after_s=200 switches immediately on next select (no probe)
    until_rl = affinity.note_failure(group, "acc_a", "m", "rate_limit", retry_after_s=200.0, now=now)
    assert until_rl == now + 200.0

    c_switch = affinity.select("s_fail", group, "m", accounts, now=now, attempt=0)
    assert c_switch.prefix == "acc_b"
    assert affinity.get_binding("s_fail", group) == "acc_b"

    # note_success with model clears only that model's cooldown
    affinity.note_success(group, "acc_a", "m")
    assert (group, "acc_a", "m") not in affinity._cooldowns

    affinity.close()


def test_cooldown_is_model_scoped_not_account_wide(temp_db_path: Path) -> None:
    """A model quota/rate limit must not block the same account for another model."""
    now = 1700000000.0
    group = "cpa-google"
    accounts = {
        "acc_a": AccountState(remaining_fraction=0.9),
        "acc_b": AccountState(remaining_fraction=0.9),
    }

    affinity = CpaAccountAffinity(temp_db_path)
    assert affinity.select("s_model", group, "m_a", accounts, now=now).prefix == "acc_a"

    # Short rate-limit cooldown on m_a only.
    affinity.note_failure(group, "acc_a", "m_a", "rate_limit", retry_after_s=60.0, now=now)
    short_a = affinity.select("s_model", group, "m_a", accounts, now=now)
    assert short_a.prefix is None
    assert short_a.wait_s == 60.0

    # Same session, different model: acc_a is NOT blocked (negative control).
    other_model = affinity.select("s_model", group, "m_b", accounts, now=now)
    assert other_model.prefix == "acc_a"
    assert other_model.wait_s == 0.0

    # Long cached limit on m_a: skip without probing and fail over immediately.
    affinity.note_failure(group, "acc_a", "m_a", "rate_limit", retry_after_s=300.0, now=now)
    failed_over = affinity.select("s_model", group, "m_a", accounts, now=now, attempt=0)
    assert failed_over.prefix == "acc_b"
    assert affinity.get_binding("s_model", group) == "acc_b"

    # note_success(model) clears only that model entry.
    affinity.note_failure(group, "acc_b", "m_b", "server_error", now=now + 1)
    affinity.note_success(group, "acc_b", "m_b")
    assert (group, "acc_b", "m_b") not in affinity._cooldowns
    assert (group, "acc_a", "m_a") in affinity._cooldowns

    # AUTH is a genuine account-level failure: it blocks every model on acc_b without probing.
    affinity.note_failure(group, "acc_b", "m_c", "auth", now=now + 2)
    assert (group, "acc_b", None) in affinity._cooldowns
    fresh_session = affinity.select("s_fresh_auth", group, "m_b", accounts, now=now + 2)
    assert fresh_session.prefix == "acc_a"

    # The bound session also fails over for a different model without probing acc_b.
    switched = affinity.select("s_model", group, "m_b", accounts, now=now + 2, attempt=0)
    assert switched.prefix == "acc_a"

    # Account-level cleanup without a model also clears the AUTH cooldown.
    affinity.note_success(group, "acc_b")
    assert (group, "acc_b", None) not in affinity._cooldowns

    affinity.close()


@pytest.mark.parametrize("error_class", ["quota_exhausted", "model_unavailable"])
@pytest.mark.parametrize("retry_after_s", [None, 482711.0])
def test_model_failure_caps_resolved_default_or_header_cooldown(
    temp_db_path, error_class, retry_after_s,
):
    affinity = CpaAccountAffinity(temp_db_path)
    try:
        until = affinity.note_failure(
            "google", "alpha", "gemini-3", error_class, retry_after_s,
            max_cooldown_s=180.0, now=1000.0,
        )
        assert until == 1180.0
        assert affinity._cooldowns[("google", "alpha", "gemini-3")] == until
    finally:
        affinity.close()


@pytest.mark.parametrize("error_class,expected", [
    ("quota_exhausted", 3600.0), ("model_unavailable", 3600.0),
    ("auth", 86400.0), ("region_blocked", 86400.0),
])
def test_note_failure_without_cap_keeps_original_defaults(temp_db_path, error_class, expected):
    affinity = CpaAccountAffinity(temp_db_path)
    try:
        assert affinity.note_failure(
            "google", "alpha", "gemini-3", error_class, now=1000.0,
        ) == 1000.0 + expected
    finally:
        affinity.close()


def test_account_auth_cooldown_wins_equal_model_quota_cooldown(temp_db_path):
    affinity = CpaAccountAffinity(temp_db_path)
    try:
        now = 1000.0
        affinity.note_failure(
            "google", "alpha", "gemini-3", "quota_exhausted", 100.0, now=now,
        )
        affinity.note_failure(
            "google", "alpha", "gemini-3", "auth", 100.0, now=now,
        )
        states = {"alpha": AccountState(remaining_fraction=1.0)}
        choice = affinity.select("session", "google", "gemini-3", states, now=now)
        assert choice.prefix is None
        assert not choice.all_accounts_exhausted
    finally:
        affinity.close()


@pytest.mark.parametrize("cap", [None, 0, -1, float("nan"), float("inf"), True, "180"])
def test_note_failure_ignores_invalid_cooldown_cap(temp_db_path, cap):
    affinity = CpaAccountAffinity(temp_db_path)
    try:
        assert affinity.note_failure(
            "google", "alpha", "gemini-3", "quota_exhausted",
            max_cooldown_s=cap, now=1000.0,
        ) == 4600.0
    finally:
        affinity.close()


def test_cooldown_cap_does_not_extend_short_retry_after(temp_db_path):
    affinity = CpaAccountAffinity(temp_db_path)
    try:
        assert affinity.note_failure(
            "google", "alpha", "gemini-3", "quota_exhausted", 30.0,
            max_cooldown_s=180.0, now=1000.0,
        ) == 1030.0
    finally:
        affinity.close()


def test_account_state_rejects_invalid_remaining_fraction() -> None:
    """Bool/NaN/inf/out-of-range values raise instead of silently becoming full quota."""
    for bad in (-0.01, 1.01, float("nan"), float("inf"), float("-inf"), True, False, "0.5", object()):
        with pytest.raises(ValueError):
            AccountState(remaining_fraction=bad)

    assert AccountState(remaining_fraction=None).remaining_fraction is None
    assert AccountState(remaining_fraction=0).remaining_fraction == 0.0
    assert AccountState(remaining_fraction=1).remaining_fraction == 1.0
    assert AccountState(remaining_fraction=0.05).remaining_fraction == 0.05


def test_unknown_quota_fallback_semantics(temp_db_path: Path) -> None:
    """Unknown quota is never faked as full quota; fallback marks unknown=True."""
    now = 1700000000.0
    group = "cpa-google"

    # Subcase A: Mixed known and unknown accounts
    # Accounts with known quota are preferred over unknown
    mixed = {
        "unknown_acc": AccountState(remaining_fraction=None),
        "known_acc": AccountState(remaining_fraction=0.5),
    }
    affinity = CpaAccountAffinity(temp_db_path)
    c_known = affinity.select("s_mixed", group, "m", mixed, now=now)
    assert c_known.prefix == "known_acc"
    assert c_known.unknown is False

    # Subcase B: All accounts have unknown quota
    all_unknown = {
        "unk_1": AccountState(remaining_fraction=None, last_used=100.0),
        "unk_2": AccountState(remaining_fraction=None, last_used=50.0),
    }
    c_unk = affinity.select("s_unk1", group, "m", all_unknown, now=now)
    # unk_2 has smaller last_used (50 vs 100) -> selected first
    assert c_unk.prefix == "unk_2"
    assert c_unk.unknown is True
    assert c_unk.wait_s == 0.0

    # Next session chooses unk_1 because unk_2 now has 1 active binding
    c_unk2 = affinity.select("s_unk2", group, "m", all_unknown, now=now + 1)
    assert c_unk2.prefix == "unk_1"
    assert c_unk2.unknown is True

    affinity.close()


def test_active_counts_and_expired_binding_window(temp_db_path: Path) -> None:
    """Bindings older than 6h do not count towards active count, but session survives."""
    now = 1700000000.0
    group = "cpa-google"
    accounts = {
        "acc_1": AccountState(remaining_fraction=0.9),
        "acc_2": AccountState(remaining_fraction=0.9),
    }

    affinity = CpaAccountAffinity(temp_db_path)

    # Bind s_old at t = now - 25000s (> 6 hours ago, TTL is 21600s)
    old_time = now - (ACTIVE_BINDING_TTL_S + 3400.0)
    c_old = affinity.select("s_old", group, "m", accounts, now=old_time)
    assert c_old.prefix == "acc_1"

    # Check active counts at current time: should be 0 because 6h expired
    counts = affinity.get_active_counts(group, now=now)
    assert counts.get("acc_1", 0) == 0

    # A new session s_new at t = now treats acc_1 as having 0 active bindings
    c_new = affinity.select("s_new", group, "m", accounts, now=now)
    assert c_new.prefix in ("acc_1", "acc_2")

    # But s_old returning at t = now still gets its bound acc_1 ("老 session 不搬家")
    c_old_resumed = affinity.select("s_old", group, "m", accounts, now=now + 1)
    assert c_old_resumed.prefix == "acc_1"

    # Now s_old has refreshed its binding on acc_1, making it active again
    counts_after = affinity.get_active_counts(group, now=now + 2)
    assert counts_after.get("acc_1") == 1
    if c_new.prefix == "acc_2":
        assert counts_after.get("acc_2") == 1

    affinity.close()


def test_raw_session_id_never_persisted_to_disk(temp_db_path: Path) -> None:
    """Verify raw session string does not appear in database file; only SHA-256 hash."""
    secret_session = "sensitive-user-token-secret-xyz-987654321"
    expected_hash = hashlib.sha256(secret_session.encode("utf-8")).hexdigest()
    group = "cpa-google"
    accounts = {"acc_sec": AccountState(remaining_fraction=0.8)}

    affinity = CpaAccountAffinity(temp_db_path)
    choice = affinity.select(secret_session, group, "m", accounts, now=1700000000.0)
    assert choice.prefix == "acc_sec"
    affinity.close()

    # Verify directly via sqlite3 and raw file bytes
    conn = sqlite3.connect(str(temp_db_path))
    rows = conn.execute("SELECT group_name, session_hash, prefix FROM bindings").fetchall()
    conn.close()

    assert len(rows) == 1
    grp, s_hash, pref = rows[0]
    assert grp == group
    assert s_hash == expected_hash
    assert pref == "acc_sec"

    # Inspect raw database file bytes: sensitive string must not exist
    raw_content = temp_db_path.read_bytes()
    assert secret_session.encode("utf-8") not in raw_content
    assert expected_hash.encode("ascii") in raw_content


def test_corrupted_database_never_silently_deleted(temp_db_path: Path) -> None:
    """A corrupted database raises an error and is never silently wiped/deleted."""
    temp_db_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    temp_db_path.write_bytes(b"corrupted-sqlite-header-and-garbage-data-that-is-not-valid")

    with pytest.raises(sqlite3.DatabaseError):
        CpaAccountAffinity(temp_db_path)

    # File must still exist! Not silently deleted.
    assert temp_db_path.exists()
    assert temp_db_path.read_bytes().startswith(b"corrupted-sqlite-header")


def test_db_file_and_parent_permissions(tmp_path: Path) -> None:
    """DB file is set to 0600 mode; parent dir 0700."""
    target_dir = tmp_path / "private_state"
    target_db = target_dir / "affinity.sqlite"

    affinity = CpaAccountAffinity(target_db)
    affinity.select("s_perm", "g", "m", {"a": AccountState(remaining_fraction=1.0)}, now=1700000000.0)
    affinity.close()

    dir_mode = os.stat(target_dir).st_mode & 0o777
    file_mode = os.stat(target_db).st_mode & 0o777

    assert dir_mode == 0o700
    assert file_mode == 0o600


def test_unknown_legacy_schema_raises_without_dropping(tmp_path: Path) -> None:
    """A legacy/unknown bindings schema raises and is left byte-for-byte untouched."""
    db_file = tmp_path / "legacy.sqlite"
    _create_legacy_db(db_file, [("a" * 64, "old@example.com", 1600000000000.0)])
    before = db_file.read_bytes()

    with pytest.raises(sqlite3.DatabaseError):
        CpaAccountAffinity(db_file)

    assert db_file.read_bytes() == before
    conn = sqlite3.connect(f"{db_file.as_uri()}?mode=ro", uri=True)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(bindings)").fetchall()}
    rows = conn.execute("SELECT session, account FROM bindings").fetchall()
    conn.close()
    # Original table was not renamed, rewritten, or dropped.
    assert cols == {"session", "account", "updated_at"}
    assert rows == [("a" * 64, "old@example.com")]


def test_unknown_bindings_columns_raise(tmp_path: Path) -> None:
    """Any unknown bindings table shape is rejected rather than migrated."""
    db_file = tmp_path / "unexpected.sqlite"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE bindings (session_hash TEXT, prefix TEXT);")
    conn.commit()
    conn.close()
    before = db_file.read_bytes()

    with pytest.raises(sqlite3.DatabaseError):
        CpaAccountAffinity(db_file)

    assert db_file.read_bytes() == before


def test_import_legacy_bindings_into_new_db(tmp_path: Path) -> None:
    """Legacy rows are streamed with an explicit mapping; source stays untouched."""
    group = "cpa-google"
    source = tmp_path / "legacy_source.sqlite"

    h_known = hashlib.sha256(b"session-known").hexdigest()
    h_null_ts = hashlib.sha256(b"session-null-ts").hexdigest()
    h_unknown = hashlib.sha256(b"session-unknown-account").hexdigest()
    h_existing = hashlib.sha256(b"session-existing").hexdigest()
    _create_legacy_db(
        source,
        [
            (h_known, "person@example.com", 1700000000123.0),   # Node ms
            (h_null_ts, "person@example.com", None),             # historical NULL
            (h_unknown, "stranger@example.com", 1600000000000.0),  # unmapped account
            (h_existing, "person@example.com", 1500000000000.0),  # must not overwrite
        ],
    )
    source_before = source.read_bytes()

    target = tmp_path / "affinity_new.sqlite"
    affinity = CpaAccountAffinity(target)
    # Pre-existing target binding for the same session hash must be preserved.
    pre = affinity.select(
        "session-existing", group, "m", {"acc_existing": AccountState(remaining_fraction=0.9)}, now=100.0
    )
    assert pre.prefix == "acc_existing"

    result = affinity.import_legacy_bindings(
        source, group, {"person@example.com": "acc_mapped"}
    )
    assert result == {"imported": 2, "skipped_unknown_account": 1}

    # Sessions are already SHA-256 hex and were not hashed a second time.
    assert affinity.get_binding("session-known", group) == "acc_mapped"
    assert affinity.get_binding("session-null-ts", group) == "acc_mapped"
    # Old snapshot never overwrites an existing target binding.
    assert affinity.get_binding("session-existing", group) == "acc_existing"

    conn = sqlite3.connect(str(target))
    rows = {
        row[0]: (row[1], row[2])
        for row in conn.execute(
            "SELECT session_hash, updated_at, group_name FROM bindings;"
        ).fetchall()
    }
    conn.close()

    assert rows[h_known] == (1700000000.123, group)
    assert rows[h_null_ts] == (0.0, group)
    assert rows[h_existing] == (100.0, group)  # untouched by the older snapshot
    assert h_unknown not in rows  # unknown account skipped, no prefix fabricated

    # Email addresses are never persisted in the target.
    assert b"person@example.com" not in target.read_bytes()
    assert b"stranger@example.com" not in target.read_bytes()
    # Source DB bytes are unchanged.
    assert source.read_bytes() == source_before
    affinity.close()

    # Reopen: imported bindings are really durable.
    reopened = CpaAccountAffinity(target)
    assert reopened.get_binding("session-known", group) == "acc_mapped"
    assert reopened.get_binding("session-null-ts", group) == "acc_mapped"
    reopened.close()


def test_empty_or_anonymous_session(temp_db_path: Path) -> None:
    """Anonymous or empty session performs sharding without saving to DB."""
    affinity = CpaAccountAffinity(temp_db_path)
    accounts = {"a": AccountState(remaining_fraction=0.8)}

    choice_none = affinity.select(None, "g", "m", accounts, now=1700000000.0)
    assert choice_none.prefix == "a"

    choice_empty = affinity.select("", "g", "m", accounts, now=1700000000.0)
    assert choice_empty.prefix == "a"

    # Database bindings table should remain empty
    conn = sqlite3.connect(str(temp_db_path))
    count = conn.execute("SELECT count(*) FROM bindings").fetchone()[0]
    conn.close()
    assert count == 0
    affinity.close()


def test_all_accounts_cooling_down_returns_min_wait(temp_db_path: Path) -> None:
    """When all candidate accounts are in cooldown, returns min wait_s."""
    now = 1700000000.0
    group = "cpa-google"
    accounts = {
        "acc1": AccountState(remaining_fraction=0.9, cooldown_until=now + 50.0),
        "acc2": AccountState(remaining_fraction=0.9, cooldown_until=now + 20.0),
    }

    affinity = CpaAccountAffinity(temp_db_path)
    choice = affinity.select("new_session", group, "m", accounts, now=now)
    assert choice.prefix is None
    assert choice.wait_s == 20.0
    affinity.close()


def test_unpacking_and_context_manager(temp_db_path: Path) -> None:
    """Verify tuple unpacking and context manager support."""
    with CpaAccountAffinity(temp_db_path) as affinity:
        accounts = {"a": AccountState(remaining_fraction=0.8)}
        choice = affinity.select("s_unpack", "g", "m", accounts, now=1700000000.0)
        prefix, wait_s = choice
        assert prefix == "a"
        assert wait_s == 0.0


def test_repeated_select_no_probe_for_long_cooldown_and_auth(temp_db_path: Path) -> None:
    """Repeated select() calls during long cooldown or AUTH never probe the cooling account."""
    now = 1700000000.0
    group = "cpa-google"

    with CpaAccountAffinity(temp_db_path) as affinity:
        accounts = {
            "acc_a": AccountState(remaining_fraction=0.9),
            "acc_b": AccountState(remaining_fraction=0.9),
        }
        assert affinity.select("s_rep", group, "m", accounts, now=now).prefix == "acc_a"

        # Long cooldown on acc_a with acc_b also in longer cooldown: returns earliest wait, never probes.
        affinity.note_failure(group, "acc_a", "m", "quota_exhausted", retry_after_s=300.0, now=now)
        affinity.note_failure(group, "acc_b", "m", "auth", now=now)
        for offset in (0.0, 5.0, 10.0):
            choice = affinity.select("s_rep", group, "m", accounts, now=now + offset, attempt=0)
            assert choice.prefix is None
            assert choice.wait_s == pytest.approx(300.0 - offset)

        # Repeated select for new sessions also never probes acc_a or AUTH-blocked acc_b.
        for i in range(3):
            fresh = affinity.select(f"s_new_{i}", group, "m", accounts, now=now + i, attempt=0)
            assert fresh.prefix is None
            assert fresh.wait_s == pytest.approx(300.0 - i)


def test_zero_remaining_fraction_ineligible_including_existing_binding(temp_db_path: Path) -> None:
    """Known remaining_fraction <= 0 is ineligible for both new and previously bound sessions."""
    now = 1700000000.0
    group = "cpa-google"

    with CpaAccountAffinity(temp_db_path) as affinity:
        accounts = {
            "acc_a": AccountState(remaining_fraction=0.8),
            "acc_b": AccountState(remaining_fraction=0.2),
        }
        assert affinity.select("s_zero", group, "m", accounts, now=now).prefix == "acc_a"

        # acc_a drops to 0.0 -> bound session fails over to acc_b and never probes acc_a.
        accounts["acc_a"].remaining_fraction = 0.0
        for offset in (1.0, 2.0):
            choice = affinity.select("s_zero", group, "m", accounts, now=now + offset, attempt=0)
            assert choice.prefix == "acc_b"
        assert affinity.get_binding("s_zero", group) == "acc_b"

        # New session skips exhausted acc_a even if acc_b has unknown quota.
        accounts["acc_b"].remaining_fraction = None
        fresh = affinity.select("s_new_unk", group, "m", accounts, now=now + 3)
        assert fresh.prefix == "acc_b"
        assert fresh.unknown is True

        # If all accounts are exhausted (<= 0.0), nothing is selected (no probe, no wait).
        accounts["acc_b"].remaining_fraction = 0.0
        none_left = affinity.select("s_zero", group, "m", accounts, now=now + 4)
        assert none_left.prefix is None
        assert none_left.wait_s == 0.0


def test_excluded_deduplicates_single_request_without_persistent_disable(temp_db_path: Path) -> None:
    """excluded skips tried accounts in one request without persisting disables or cooldowns."""
    now = 1700000000.0
    group = "cpa-google"

    with CpaAccountAffinity(temp_db_path) as affinity:
        accounts = {
            "acc_a": AccountState(remaining_fraction=0.9, last_used=10.0),
            "acc_b": AccountState(remaining_fraction=0.9, last_used=20.0),
        }
        # Bind s_ex to acc_a.
        assert affinity.select("s_ex", group, "m", accounts, now=now).prefix == "acc_a"

        # Even if acc_a is in short cooldown or healthy, excluded={"acc_a"} forces failover to acc_b.
        accounts["acc_a"].cooldown_until = now + 15.0
        c_failover = affinity.select(
            "s_ex", group, "m", accounts, now=now + 1, excluded={"acc_a"}
        )
        assert c_failover.prefix == "acc_b"

        # Clear transient cooldown on acc_a; excluded did NOT create any persistent cooldown/disable.
        accounts["acc_a"].cooldown_until = 0.0
        snap = {row["id"]: row for row in affinity.snapshot(group, "m", accounts, now=now + 2)}
        assert snap["acc_a"]["eligible"] is True
        assert snap["acc_a"]["reason"] == "ready"
        assert affinity._cooldowns == {}

        # Anonymous request also respects excluded without persisting anything.
        c_anon = affinity.select(None, group, "m", accounts, now=now + 2, excluded={"acc_a"})
        assert c_anon.prefix == "acc_b"

        # Excluding all accounts yields prefix=None, wait_s=0.0.
        c_none = affinity.select(
            "s_ex", group, "m", accounts, now=now + 2, excluded={"acc_a", "acc_b"}
        )
        assert c_none.prefix is None
        assert c_none.wait_s == 0.0


def test_snapshot_reasons_and_isolation(temp_db_path: Path) -> None:
    """snapshot returns exact read-only per-account view without touching bindings or probing."""
    now = 1700000000.0
    group = "cpa-google"

    with CpaAccountAffinity(temp_db_path) as affinity:
        # Bind an active session on acc_ready and an expired (> 6h) session on acc_unknown.
        affinity.select(
            "s_active", group, "m", {"acc_ready": AccountState(remaining_fraction=0.8)}, now=now - 10.0
        )
        affinity.select(
            "s_expired",
            group,
            "m",
            {"acc_unknown": AccountState(remaining_fraction=None)},
            now=now - (ACTIVE_BINDING_TTL_S + 100.0),
        )
        affinity.note_failure(group, "acc_cool", "m", "rate_limit", retry_after_s=45.0, now=now)

        conn = sqlite3.connect(str(temp_db_path))
        before_rows = conn.execute(
            "SELECT session_hash, prefix, updated_at FROM bindings ORDER BY session_hash;"
        ).fetchall()
        conn.close()

        accounts = {
            "acc_dis": AccountState(remaining_fraction=0.9, disabled=True, last_used=1.0),
            "acc_inv": AccountState(remaining_fraction=0.9, invalid=True, last_used=2.0),
            # remaining_fraction <= 0 must report quota_exhausted even when allowed=False.
            "acc_exhausted_disallowed": AccountState(
                remaining_fraction=0.0, allowed=False, cooldown_until=now + 500.0, last_used=3.0
            ),
            "acc_unavail": AccountState(remaining_fraction=0.5, allowed=False, last_used=4.0),
            "acc_cool": AccountState(remaining_fraction=0.7, last_used=5.0),
            "acc_unknown": AccountState(remaining_fraction=None, last_used=6.0),
            "acc_ready": AccountState(remaining_fraction=0.8, last_used=7.0),
        }

        snap = affinity.snapshot(group, "m", accounts, now=now)
        assert [row["id"] for row in snap] == list(accounts.keys())
        by_id = {row["id"]: row for row in snap}

        assert by_id["acc_dis"]["eligible"] is False
        assert by_id["acc_dis"]["reason"] == "disabled"
        assert by_id["acc_inv"]["eligible"] is False
        assert by_id["acc_inv"]["reason"] == "invalid"
        assert by_id["acc_exhausted_disallowed"]["eligible"] is False
        assert by_id["acc_exhausted_disallowed"]["reason"] == "quota_exhausted"
        assert by_id["acc_exhausted_disallowed"]["cooldown_until"] == now + 500.0
        assert by_id["acc_exhausted_disallowed"]["cooldown_remaining_s"] == 500.0
        assert by_id["acc_unavail"]["eligible"] is False
        assert by_id["acc_unavail"]["reason"] == "model_unavailable"
        assert by_id["acc_cool"]["eligible"] is False
        assert by_id["acc_cool"]["reason"] == "cooldown"
        assert by_id["acc_cool"]["cooldown_until"] == now + 45.0
        assert by_id["acc_cool"]["cooldown_remaining_s"] == 45.0
        assert by_id["acc_unknown"]["eligible"] is True
        assert by_id["acc_unknown"]["reason"] == "unknown"
        assert by_id["acc_unknown"]["bindings"] == 0
        assert by_id["acc_ready"]["eligible"] is True
        assert by_id["acc_ready"]["reason"] == "ready"
        assert by_id["acc_ready"]["bindings"] == 1
        assert by_id["acc_ready"]["cooldown_until"] == 0.0
        assert by_id["acc_ready"]["cooldown_remaining_s"] == 0.0

        expected_keys = {
            "id",
            "remaining_fraction",
            "eligible",
            "reason",
            "cooldown_until",
            "cooldown_remaining_s",
            "bindings",
        }
        for row in snap:
            assert set(row.keys()) == expected_keys
            assert isinstance(row["bindings"], int)

        # Isolation: snapshot must not touch DB bindings or mutate AccountState.last_used.
        conn = sqlite3.connect(str(temp_db_path))
        after_rows = conn.execute(
            "SELECT session_hash, prefix, updated_at FROM bindings ORDER BY session_hash;"
        ).fetchall()
        conn.close()
        assert after_rows == before_rows
        assert accounts["acc_dis"].last_used == 1.0
        assert accounts["acc_ready"].last_used == 7.0
