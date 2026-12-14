"""Merge the OpenCode accounts from the manually maintained ledger (`GITHUB_ACCOUNTS.md`) into the account pool file.

Why this layer exists
----------------
`pool.py` expands "one channel template x N accounts" into N copies; the pool file
(default `~/.orchestra_accounts.json`) holds those N keys. Its only writer used to be
`OpenCode-Register/backend/export_gateway_pool.py` (which exported from its own
master-password-encrypted `accounts.db`). After registration became **manual work**
(DataDome issues its verdict during page load, so the automated path is dead; the measured
readings are at the end of `GITHUB_ACCOUNTS.md`), the material lives in a markdown table, so the missing piece is exactly this step: **ledger -> pool file**.

Two things deliberately not done
----------------
1. **No online key validation.** This module only does file operations; whether a key works is left to the existing `probe`
   subcommand, which takes the **same** egress path as real calls (including the per-channel proxy).
   Building a second validator here would only yield a false green: "probe passes, real calls fail".
2. **The ledger is never modified.** Passwords, emails and revocation records stay where they are; this module only reads.

WARNING: both the ledger and the pool file hold plaintext keys, so both live outside the repo / in `.gitignore`, with mode 0600.
Any output of this module **prints only the slug and identity, never the key**.

How the table is read (never by column index)
----------------------
Columns are found by **header name**. The table is hand-edited: inserting a "payment status" column in the middle
shifts every later column by one, and reading by index would **silently** write the password cell into the pool as a key.
A wrong key raises no error; it just makes one account get picked over and over in rotation and fail.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .pool import ACTIVE, load_accounts

_CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "orchestra"
DEFAULT_MD = os.environ.get("GW_ACCOUNTS_MD", str(_CONFIG_HOME / "accounts.md"))
DEFAULT_ACCOUNTS = os.environ.get("GW_ACCOUNTS_FILE", str(_CONFIG_HOME / "accounts.json"))

# Which column to use is decided by the header. Matching is by **substring** (case-insensitive); the ledger writes this column as
# `OpenCode API key`.
KEY_HEADER = "api key"
USER_HEADER = ("username", "用户名")  # the Chinese header is an accepted alias for existing ledgers
MAIL_HEADER = ("email", "邮箱")  # the Chinese header is an accepted alias for existing ledgers

# What counts as "a key" cell: no spaces, long enough, pure ASCII. Placeholders (`⬜ pending registration`,
# `—`, `TBD`) are rejected. The pool refuses empty keys but **not** a mistyped key.
KEY_VALUE = re.compile(r"^[A-Za-z0-9_.\-]{12,}$")

# The slug follows the naming already written in pool.py (stable, readable, pure ASCII):
# `opencode-go` (the main account, created by hand) / `opencode-go2` / `opencode-go3` ...
# Never use the row number or the email: the slug goes into the provider id and cache_domain, and the ledger history
# is filed under it, so renaming would break that history.
SLUG_STEM = "opencode-go"
SLUG_FIRST_N = 2

_SEPARATOR = re.compile(r"^\|[\s:\-|]+\|$")


class AccountsMdError(ValueError):
    """No account could be read from the ledger.

    This is different from "read fine but there are zero rows" and must be reported separately: the former is **not estimable**
    (table renamed/split away, so look at that document), the latter is **not detected** (accounts have not yet reached the key-collection
    step, so nothing needs doing). Collapsing both into "0 new accounts" is neither actionable nor honest,
    since it disguises "the import path is broken" as "no new accounts yet".
    """


@dataclass(frozen=True)
class MdRow:
    """One ledger record **that has a key**."""

    line_no: int
    username: str
    email: str
    api_key: str

    @property
    def identity(self) -> str:
        """Human-readable identity string (goes into the pool file's `label`; never contains the key)."""

        parts = [p for p in (self.username, self.email) if p]
        return " / ".join(parts)


@dataclass
class ParseResult:
    tables: int
    key_tables: int
    rows: list[MdRow] = field(default_factory=list)
    keyless: int = 0


@dataclass(frozen=True)
class ImportReport:
    md_path: str
    accounts_path: str
    tables: int
    key_tables: int
    md_rows: int
    keyless: int
    before: int
    after: int
    added: tuple[dict, ...]
    already: tuple[MdRow, ...]
    written: bool
    backup: str | None


# --------------------------------------------------------------------------- reading tables

def _cells(line: str) -> list[str]:
    """One markdown table row -> list of cells; not a table row -> empty list."""

    s = line.strip()
    if not s.startswith("|"):
        return []
    s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _is_separator(line: str) -> bool:
    return bool(_SEPARATOR.match(line.strip()))


def _col(header: list[str], needles: str | tuple[str, ...]) -> int | None:
    if isinstance(needles, str):
        needles = (needles,)
    for idx, name in enumerate(header):
        if any(n.lower() in name.lower() for n in needles):
            return idx
    return None


def _clean(cell: str) -> str:
    """Identities in the ledger are wrapped in `code`; the backticks must not follow into the pool file."""

    return cell.strip().strip("`").strip()


def _cell_at(cells: list[str], idx: int | None) -> str:
    if idx is None or idx >= len(cells):
        return ""
    return _clean(cells[idx])


def parse_accounts_md(text: str) -> ParseResult:
    """Scan the ledger for tables with an API key column and extract each row's account by header name.

    :param text (str): full ledger text

    :return ParseResult: tables scanned, tables with a key column, rows with a key, rows without a key

    :raises AccountsMdError: no table with a key column was found (= not estimable; do not report it as "0 rows")
    """

    lines = text.splitlines()
    result = ParseResult(tables=0, key_tables=0)
    i = 0
    while i < len(lines):
        header = _cells(lines[i])
        # A header = one table row immediately followed by a separator row. Without the second half, any line of
        # prose containing a `|` would be taken as a header.
        if not header or i + 1 >= len(lines) or not _is_separator(lines[i + 1]):
            i += 1
            continue
        result.tables += 1
        key_col = _col(header, KEY_HEADER)
        if key_col is None:
            # Other tables (e.g. "revoked intermediates") have no key column; skip the whole table,
            # since reading by index would take the email for a key.
            i += 2
            while i < len(lines) and _cells(lines[i]):
                i += 1
            continue
        result.key_tables += 1
        user_col = _col(header, USER_HEADER)
        mail_col = _col(header, MAIL_HEADER)
        i += 2
        while i < len(lines):
            cells = _cells(lines[i])
            if not cells:
                break
            raw = _cell_at(cells, key_col)
            if not KEY_VALUE.match(raw):
                # Has not reached the key-collection step (`⬜ pending registration`): count it and leave a trace; never drop silently.
                result.keyless += 1
            else:
                result.rows.append(
                    MdRow(
                        line_no=i + 1,
                        username=_cell_at(cells, user_col),
                        email=_cell_at(cells, mail_col),
                        api_key=raw,
                    )
                )
            i += 1

    if result.key_tables == 0:
        raise AccountsMdError(
            f"No table with a {KEY_HEADER!r} column was found (scanned {result.tables} tables)"
            " -- the header was renamed or split away; do not read this as \"no new accounts yet\""
        )
    return result


# --------------------------------------------------------------------------- merging

def next_slug(used: set[str]) -> str:
    """Pick an unused slug: `opencode-go2` / `opencode-go3` / ...

    Never reuse numbers that were used before: the slug goes into the provider id and cache_domain and the ledger files history under it,
    so reuse would splice two accounts' quota histories into one.
    """

    n = SLUG_FIRST_N
    while f"{SLUG_STEM}{n}" in used:
        n += 1
    return f"{SLUG_STEM}{n}"


def merge_accounts(existing: list[dict], rows: list[MdRow]) -> tuple[list[dict], list[dict], list[MdRow]]:
    """Merge the ledger rows into the pool's account table.

    De-duplication is by **api_key, character for character**, not by slug/email: a changed slug is still the same account,
    while two different keys are two quotas. Accounts already in the pool (including the hand-made main account) are left untouched.

    :param existing (list): accounts currently in the pool file (raw dicts; unknown fields are preserved)
    :param rows (list): ledger rows that have a key

    :return tuple: (merged full list, newly added this run, rows skipped because already in the pool)
    """

    accounts = [dict(a) for a in existing]
    keys = {str(a.get("api_key") or "").strip() for a in accounts}
    keys.discard("")
    slugs = {str(a.get("slug") or "") for a in accounts}

    added: list[dict] = []
    already: list[MdRow] = []
    for row in rows:
        if row.api_key in keys:
            already.append(row)
            continue
        slug = next_slug(slugs)
        slugs.add(slug)
        keys.add(row.api_key)
        entry = {
            "slug": slug,
            "label": row.identity or slug,
            "workspace_id": "",
            "api_key": row.api_key,
            "status": ACTIVE,
        }
        accounts.append(entry)
        added.append(entry)
    return accounts, added, already


# --------------------------------------------------------------------------- writing to disk

def _read_pool(path: Path) -> dict:
    """Read the raw pool file.

    Pass it through `load_accounts` (the pool's own validator) first, then take the raw text: a pool file that is already broken
    must not be "helpfully fixed" here, nor overwritten, since that would turn "file unreadable" into
    "a few accounts missing", and the latter does not look broken.
    """

    load_accounts(path)
    return json.loads(path.read_text(encoding="utf-8"))


def _write_atomic(path: Path, payload: dict) -> None:
    """Temp file in the same directory + `os.replace`: if interrupted mid-write, the old file stays intact."""

    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def import_accounts(
    md_path: str | Path,
    accounts_path: str | Path = DEFAULT_ACCOUNTS,
    *,
    dry_run: bool = False,
    now: str | None = None,
) -> ImportReport:
    """Ledger -> pool file.

    **No write when nothing was added**: a re-run must not change `generated_at` or leave an extra backup,
    otherwise the "file was touched" signal drowns in no-op runs.

    :param md_path (str | Path): ledger path (`GITHUB_ACCOUNTS.md`)
    :param accounts_path (str | Path): pool file path
    :param dry_run (bool): compute only, do not write
    :param now (str | None): override `generated_at` (for tests)

    :return ImportReport: readings (added / skipped / counts before and after)

    :raises AccountsMdError: no accounts, or no identity columns, could be read from the ledger
    :raises PoolError: the pool file is invalid (never overwrite a file that cannot be understood)
    """

    md = Path(md_path).expanduser()
    if not md.is_file():
        raise AccountsMdError(f"Ledger file does not exist: {md}")
    parsed = parse_accounts_md(md.read_text(encoding="utf-8"))

    pool_path = Path(accounts_path).expanduser()
    existed = pool_path.is_file()
    raw = _read_pool(pool_path) if existed else {"version": 1}
    existing = list(raw.get("accounts") or [])

    accounts, added, already = merge_accounts(existing, parsed.rows)

    written = False
    backup: str | None = None
    if added and not dry_run:
        if existed:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            bpath = pool_path.with_name(f"{pool_path.name}.bak-{stamp}")
            shutil.copy2(pool_path, bpath)
            os.chmod(bpath, 0o600)
            backup = str(bpath)
        payload = {
            "version": raw.get("version", 1),
            "generated_at": now or _stamp(),
            "accounts": accounts,
        }
        _write_atomic(pool_path, payload)
        written = True

    return ImportReport(
        md_path=str(md),
        accounts_path=str(pool_path),
        tables=parsed.tables,
        key_tables=parsed.key_tables,
        md_rows=len(parsed.rows),
        keyless=parsed.keyless,
        before=len(existing),
        after=len(accounts),
        added=tuple(added),
        already=tuple(already),
        written=written,
        backup=backup,
    )


def _stamp() -> str:
    """Local timezone, second precision ISO, written as `2026-10-07T02:32:00+08:00`,
    the same form as the line in existing pool files (`%z` would print `+0800`, a different notation).
    """

    return datetime.now().astimezone().isoformat(timespec="seconds")


__all__ = [
    "AccountsMdError",
    "DEFAULT_ACCOUNTS",
    "DEFAULT_MD",
    "ImportReport",
    "MdRow",
    "ParseResult",
    "import_accounts",
    "merge_accounts",
    "next_slug",
    "parse_accounts_md",
]
