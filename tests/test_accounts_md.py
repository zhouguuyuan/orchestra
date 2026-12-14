"""Ledger-to-account-pool import tests.

Prevent silent import of the wrong key, not merely nonworking features:
  * Positional columns can import a password when a column is inserted. Wrong keys may not
    raise immediately; the same account can be repeatedly selected and fail.
  * Reporting a missing table as zero new accounts hides a broken import path.
  * Non-idempotent reruns can duplicate one account while both entries share its quota.
  * Persistence must not displace a manually created primary account or overwrite an unreadable pool.

Assertions therefore check counts and negative controls: never import passwords,
duplicate keys or rewrite malformed pool files.
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from orchestra.accounts_md import (
    AccountsMdError,
    import_accounts,
    merge_accounts,
    next_slug,
    parse_accounts_md,
)
from orchestra.cli import main
from orchestra.config import GatewayConfig
from orchestra.pool import PoolError, load_accounts

KEY_A = "oc_sk_111111111111_aaaaaaaaaaaaaaaaaaaaaaaa"
KEY_B = "oc_sk_222222222222_bbbbbbbbbbbbbbbbbbbbbbbb"
KEY_MAIN = "oc_sk_000000000000_mainmainmainmainmainmain"

LEDGER = """# GitHub / OpenCode account material

> WARNING: plaintext credentials. Do not commit.

## Accounts

| # | GitHub | OpenCode | Email | Username | Password | OpenCode API key |
|---|---|---|---|---|---|---|
| 1 | Registered | Registered | `fixture-account@example.invalid` | `fixture-user` | `fixture-password-not-a-real-secret` | `oc_sk_111111111111_aaaaaaaaaaaaaaaaaaaaaaaa` |
| 2 | Pending | - | | | | |
| 3 | Pending | - | | | | |

## Discarded intermediate artifacts: do not reuse

| Email | Username | Source |
|---|---|---|
| `cancelled-account@example.invalid` | `fixture-user` | Workflow `fixture-cancelled` → cancelled |

## Why the automation path failed

DataDome decides during page loading.
"""


def write_ledger(tmp_path: Path, text: str = LEDGER) -> Path:
    p = tmp_path / "GITHUB_ACCOUNTS.md"
    p.write_text(text, encoding="utf-8")
    return p


def write_pool(tmp_path: Path, accounts: list[dict]) -> Path:
    p = tmp_path / "accounts.json"
    p.write_text(
        json.dumps({"version": 1, "generated_at": "2026-10-06T23:36:04+08:00",
                    "accounts": accounts}, ensure_ascii=False),
        encoding="utf-8",
    )
    return p


def acct(slug: str, key: str, status: str = "active") -> dict:
    return {"slug": slug, "label": slug, "workspace_id": "", "api_key": key,
            "status": status}


MAIN = acct("opencode-go", KEY_MAIN)


# --------------------------------------------------------------------------- Table parsing

def test_reads_rows_with_key_and_counts_the_rest():
    r = parse_accounts_md(LEDGER)

    assert r.tables == 2, "Both tables must be scanned"
    assert r.key_tables == 1
    assert len(r.rows) == 1, "Only the first row has a key"
    row = r.rows[0]
    assert row.api_key == KEY_A
    assert row.email == "fixture-account@example.invalid"
    assert row.username == "fixture-user", "Strip backticks; never persist them in the pool"
    assert r.keyless == 2, "Retain pending-row diagnostics rather than silently dropping them"


def test_voided_table_is_not_scanned():
    """The discarded table lacks a key column; positional parsing would mistake email for a key."""
    only_voided = LEDGER.split("## Discarded intermediate artifacts: do not reuse")[1]

    with pytest.raises(AccountsMdError):
        parse_accounts_md(only_voided)


def test_key_column_position_does_not_matter():
    """Reordered columns must still parse correctly: that is the point of header-based lookup."""
    text = (
        "| OpenCode API key | Password | Username |\n"
        "|---|---|---|\n"
        f"| `{KEY_A}` | `fixture-password-not-a-real-secret` | `fixture-user` |\n"
    )

    r = parse_accounts_md(text)

    assert [x.api_key for x in r.rows] == [KEY_A]
    assert r.rows[0].username == "fixture-user"


def test_a_password_is_never_mistaken_for_a_key():
    """Negative control: even a long ASCII password resembling a key must not be imported."""
    text = (
        "| Username | Password | OpenCode API key |\n"
        "|---|---|---|\n"
        "| `fixture-user` | `NoSuchKeyAtAll123` | Not obtained yet |\n"
    )

    r = parse_accounts_md(text)

    assert r.rows == [] and r.keyless == 1


def test_missing_key_column_is_unestimable_not_zero():
    """A missing table and an empty table must produce different readings."""
    with pytest.raises(AccountsMdError, match="No table with a .* column was found"):
        parse_accounts_md("# Ledger\n\n| Email | Username |\n|---|---|\n| a@b.c | u |\n")


def test_zero_keys_is_reported_as_zero_rows():
    text = "| # | Username | Email | OpenCode API key |\n|---|---|---|---|\n| 1 | `u1` | `a@b.c` | |\n"

    r = parse_accounts_md(text)

    assert r.key_tables == 1 and r.rows == [] and r.keyless == 1


# --------------------------------------------------------------------------- Merge

def test_new_account_lands_after_the_main_one():
    rows = parse_accounts_md(LEDGER).rows

    accounts, added, already = merge_accounts([MAIN], rows)

    assert [a["slug"] for a in accounts] == ["opencode-go", "opencode-go2"]
    assert added[0]["api_key"] == KEY_A
    assert added[0]["status"] == "active"
    assert added[0]["label"] == "fixture-user / fixture-account@example.invalid"
    assert already == []
    # Preserve the manually created primary account exactly; importing must not change its quota entry.
    assert accounts[0] == MAIN


def test_the_main_accounts_key_in_the_ledger_is_skipped():
    """A repeated primary-account key in the ledger must not enter the pool twice."""
    text = LEDGER.replace(KEY_A, KEY_MAIN)

    accounts, added, already = merge_accounts([MAIN], parse_accounts_md(text).rows)

    assert added == [] and len(accounts) == 1
    assert [r.api_key for r in already] == [KEY_MAIN]


def test_slug_numbers_are_never_recycled():
    used = {"opencode-go", "opencode-go2", "opencode-go4"}

    assert next_slug(used) == "opencode-go3"
    assert next_slug({"opencode-go"}) == "opencode-go2"


def test_rerun_is_idempotent(tmp_path):
    md = write_ledger(tmp_path)
    pool = write_pool(tmp_path, [MAIN])

    first = import_accounts(md, pool, now="2026-10-07T00:00:00+08:00")
    body_after_first = pool.read_text(encoding="utf-8")
    second = import_accounts(md, pool, now="2026-10-08T00:00:00+08:00")

    assert [len(first.added), len(second.added)] == [1, 0]
    assert second.already and second.already[0].api_key == KEY_A
    assert not second.written, "No new entries means no disk write"
    assert pool.read_text(encoding="utf-8") == body_after_first, "Reruns must preserve bytes exactly"
    assert len(load_accounts(pool)) == 2


def test_dry_run_touches_nothing(tmp_path):
    md = write_ledger(tmp_path)
    pool = write_pool(tmp_path, [MAIN])
    before = pool.read_text(encoding="utf-8")

    rep = import_accounts(md, pool, dry_run=True)

    assert len(rep.added) == 1 and rep.after == 2
    assert not rep.written and rep.backup is None
    assert pool.read_text(encoding="utf-8") == before
    assert not list(tmp_path.glob("*.bak-*"))


# --------------------------------------------------------------------------- Persistence

def test_write_backs_up_the_old_file_and_stays_0600(tmp_path):
    md = write_ledger(tmp_path)
    pool = write_pool(tmp_path, [MAIN])
    old = pool.read_text(encoding="utf-8")

    rep = import_accounts(md, pool, now="2026-10-07T00:00:00+08:00")

    assert rep.written and rep.backup is not None
    bak = Path(rep.backup)
    assert bak.read_text(encoding="utf-8") == old, "Backup must contain the original pre-change text"
    assert stat.S_IMODE(pool.stat().st_mode) == 0o600, "Files containing plaintext keys require mode 0600"
    assert stat.S_IMODE(bak.stat().st_mode) == 0o600

    written = json.loads(pool.read_text(encoding="utf-8"))
    assert written["generated_at"] == "2026-10-07T00:00:00+08:00"
    assert [a["slug"] for a in written["accounts"]] == ["opencode-go", "opencode-go2"]


def test_creating_the_pool_file_from_scratch_works(tmp_path):
    md = write_ledger(tmp_path)

    rep = import_accounts(md, tmp_path / "pool.json")

    assert rep.before == 0 and rep.after == 1 and rep.backup is None
    assert stat.S_IMODE((tmp_path / "pool.json").stat().st_mode) == 0o600


def test_a_pool_file_that_does_not_validate_is_not_overwritten(tmp_path):
    """An unreadable pool must not be silently repaired, turning corruption into missing entries."""
    md = write_ledger(tmp_path)
    pool = write_pool(tmp_path, [acct("dup", KEY_MAIN), acct("dup", KEY_B)])
    before = pool.read_text(encoding="utf-8")

    with pytest.raises(PoolError, match="duplicate slug"):
        import_accounts(md, pool)

    assert pool.read_text(encoding="utf-8") == before


def test_missing_ledger_is_an_error(tmp_path):
    with pytest.raises(AccountsMdError, match="does not exist"):
        import_accounts(tmp_path / "nope.md", tmp_path / "pool.json")


# --------------------------------------------------------------------------- Gateway integration

GATEWAY_YAML = """
providers:
  go_x:
    adapter: openai_compatible
    base_url: https://example.invalid/zen/go
    api_key_env: GO_KEY
    cache_domain: dom_go
    billing: plan
    priority: 80
    windows:
      - {name: 5h, seconds: 18000, limit: 3.0, mode: rolling}
    models:
      deepseek-flash: {capabilities: [tool_calling], context: 200000}
  fallback:
    adapter: openai_compatible
    base_url: https://backup.invalid
    api_key_env: BACKUP_KEY
    cache_domain: dom_backup
    billing: payg
    priority: -100
    models:
      deepseek-flash: {capabilities: [tool_calling], context: 100000}

model_aliases:
  go: [go_x/deepseek-flash, fallback/deepseek-flash]
"""


def test_imported_account_expands_into_its_own_variant(tmp_path, monkeypatch):
    """This is the actual integration: import makes another provider selectable by the Gateway."""
    monkeypatch.setenv("GO_KEY", "sk-should-not-be-used")
    md = write_ledger(tmp_path)
    pool = write_pool(tmp_path, [MAIN])
    import_accounts(md, pool)

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(
        GATEWAY_YAML + f"\npool:\n  accounts_file: {pool}\n  providers: [go_x]\n",
        encoding="utf-8",
    )
    cfg = GatewayConfig.load(cfg_path)

    assert [a.slug for a in cfg.pool_accounts] == ["opencode-go", "opencode-go2"]
    assert [p.id for p, _ in cfg.candidates("go")] == [
        "go_x__opencode-go", "go_x__opencode-go2", "fallback",
    ]
    keys = {cfg.api_key(cfg.providers[pid]) for pid in ("go_x__opencode-go", "go_x__opencode-go2")}
    assert keys == {KEY_MAIN, KEY_A}, "Each quota entry must have its own key"
    domains = {cfg.providers[pid].cache_domain
               for pid in ("go_x__opencode-go", "go_x__opencode-go2")}
    assert domains == {"dom_go__opencode-go", "dom_go__opencode-go2"}


# --------------------------------------------------------------------------- CLI

def test_cli_prints_slugs_and_identities_but_never_the_key(tmp_path, capsys):
    md = write_ledger(tmp_path)
    pool = write_pool(tmp_path, [MAIN])

    rc = main(["import-accounts", "--md", str(md), "--accounts", str(pool)])

    out = capsys.readouterr().out
    assert rc == 0
    assert "opencode-go2" in out and "fixture-user" in out
    assert KEY_A not in out, "A key appearing in a transcript is a leak"
    assert KEY_MAIN not in out
    assert "1 existing entries" in out


def test_cli_exits_nonzero_when_the_table_is_missing(tmp_path, capsys):
    md = write_ledger(tmp_path, "# Ledger\n\nNo table yet.\n")

    rc = main(["import-accounts", "--md", str(md), "--accounts", str(tmp_path / "pool.json")])

    assert rc == 2
    assert "Cannot read accounts from the register" in capsys.readouterr().err


# --------------------------------------------------------------------------- Explicit test ledger

def test_the_real_ledger_is_still_parseable():
    """Consume only an explicitly selected test ledger; never discover instance credential files."""
    explicit = os.environ.get("GW_TEST_ACCOUNTS_MD")
    if not explicit:
        pytest.skip("GW_TEST_ACCOUNTS_MD is not explicitly set; do not read an instance ledger")
    real = Path(explicit).expanduser()
    assert real.is_file(), "Explicit test ledger does not exist; this is not a default skip"

    r = parse_accounts_md(real.read_text(encoding="utf-8"))

    assert r.key_tables >= 1
    assert r.rows, "No keyed account could be read; ledger headers/columns may have changed"
