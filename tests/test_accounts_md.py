"""台账 → 账号池：导入这一层的测试。

这一层要挡的是**静默导入错的 key**，不是「功能不工作」：
  · 按列号读表 ⇒ 台账中间加一列就把密码那一格当 key 写进池子。错的 key 不会
    报错，它只会让一个账号在轮换里被反复选中、然后反复失败。
  · 「表结构没找到」被报成「0 条新账号」⇒ 导入这条路断了却看不出来。
  · 重跑不幂等 ⇒ 同一个账号进池两次，两份额度其实是同一份。
  · 写盘顺手把人工建的主账号挤掉 / 覆盖一份读不懂的池文件。

所以断言里除了「并进去了几条」，还有几条**反向**的：密码那格不许进池、
重复的 key 不许进池、坏池文件不许被改写。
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

LEDGER = """# GitHub / OpenCode 账号材料

> ⚠️ **明文凭据。** 别提交。

## 账号表

| # | GitHub | OpenCode | 邮箱 | 用户名 | 密码 | OpenCode API key |
|---|---|---|---|---|---|---|
| 1 | ✅ 已注册 | ✅ 已注册 | `fixture-account@example.invalid` | `fixture-user` | `fixture-password-not-a-real-secret` | `oc_sk_111111111111_aaaaaaaaaaaaaaaaaaaaaaaa` |
| 2 | ⬜ 待注册 | — | | | | |
| 3 | ⬜ 待注册 | — | | | | |

## 已作废的中间产物（不要再用）

| 邮箱 | 用户名 | 来源 |
|---|---|---|
| `cancelled-account@example.invalid` | `fixture-user` | 流程 `fixture-cancelled` → cancelled |

## 附：为什么自动化那条路跑不通

DataDome 在页面加载阶段就出判决。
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


# --------------------------------------------------------------------------- 读表

def test_reads_rows_with_key_and_counts_the_rest():
    r = parse_accounts_md(LEDGER)

    assert r.tables == 2, "两张表都要被扫到"
    assert r.key_tables == 1
    assert len(r.rows) == 1, "只有第 1 行有 key"
    row = r.rows[0]
    assert row.api_key == KEY_A
    assert row.email == "fixture-account@example.invalid"
    assert row.username == "fixture-user", "反引号要剥掉，⛔ 不能带进池文件"
    assert r.keyless == 2, "「待注册」的行要留痕，⛔ 不静默丢"


def test_voided_table_is_not_scanned():
    """「已作废」那张表没有 key 列 —— 按列号硬读会把邮箱当 key。"""
    only_voided = LEDGER.split("## 已作废的中间产物（不要再用）")[1]

    with pytest.raises(AccountsMdError):
        parse_accounts_md(only_voided)


def test_key_column_position_does_not_matter():
    """列序变了照样读对 —— 这是「不按列号读」的全部意义。"""
    text = (
        "| OpenCode API key | 密码 | 用户名 |\n"
        "|---|---|---|\n"
        f"| `{KEY_A}` | `fixture-password-not-a-real-secret` | `fixture-user` |\n"
    )

    r = parse_accounts_md(text)

    assert [x.api_key for x in r.rows] == [KEY_A]
    assert r.rows[0].username == "fixture-user"


def test_a_password_is_never_mistaken_for_a_key():
    """反向：密码那一格长得像 key（纯 ASCII 够长）时，也不许被读成 key。"""
    text = (
        "| 用户名 | 密码 | OpenCode API key |\n"
        "|---|---|---|\n"
        "| `fixture-user` | `NoSuchKeyAtAll123` | ⬜ 还没取 |\n"
    )

    r = parse_accounts_md(text)

    assert r.rows == [] and r.keyless == 1


def test_missing_key_column_is_unestimable_not_zero():
    """⛔ 「表没找到」与「表里 0 条」必须是两个读数。"""
    with pytest.raises(AccountsMdError, match="没有找到"):
        parse_accounts_md("# 台账\n\n| 邮箱 | 用户名 |\n|---|---|\n| a@b.c | u |\n")


def test_zero_keys_is_reported_as_zero_rows():
    text = "| # | 用户名 | 邮箱 | OpenCode API key |\n|---|---|---|---|\n| 1 | `u1` | `a@b.c` | |\n"

    r = parse_accounts_md(text)

    assert r.key_tables == 1 and r.rows == [] and r.keyless == 1


# --------------------------------------------------------------------------- 合并

def test_new_account_lands_after_the_main_one():
    rows = parse_accounts_md(LEDGER).rows

    accounts, added, already = merge_accounts([MAIN], rows)

    assert [a["slug"] for a in accounts] == ["opencode-go", "opencode-go2"]
    assert added[0]["api_key"] == KEY_A
    assert added[0]["status"] == "active"
    assert added[0]["label"] == "fixture-user / fixture-account@example.invalid"
    assert already == []
    # 主账号逐字不动：这是人工建的那一份额度，导入不该碰它。
    assert accounts[0] == MAIN


def test_the_main_accounts_key_in_the_ledger_is_skipped():
    """台账里再出现一次主账号那把 key ⇒ 跳过，⛔ 不进池第二遍。"""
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
    assert not second.written, "没有新增就不该写盘"
    assert pool.read_text(encoding="utf-8") == body_after_first, "重跑必须逐字节不变"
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


# --------------------------------------------------------------------------- 写盘

def test_write_backs_up_the_old_file_and_stays_0600(tmp_path):
    md = write_ledger(tmp_path)
    pool = write_pool(tmp_path, [MAIN])
    old = pool.read_text(encoding="utf-8")

    rep = import_accounts(md, pool, now="2026-10-07T00:00:00+08:00")

    assert rep.written and rep.backup is not None
    bak = Path(rep.backup)
    assert bak.read_text(encoding="utf-8") == old, "备份必须是改动前那份原文"
    assert stat.S_IMODE(pool.stat().st_mode) == 0o600, "明文 key 的文件只能 0600"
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
    """一份读不懂的池文件不能被「顺手修好」——那会把「坏了」变成「少了几条」。"""
    md = write_ledger(tmp_path)
    pool = write_pool(tmp_path, [acct("dup", KEY_MAIN), acct("dup", KEY_B)])
    before = pool.read_text(encoding="utf-8")

    with pytest.raises(PoolError, match="slug 重复"):
        import_accounts(md, pool)

    assert pool.read_text(encoding="utf-8") == before


def test_missing_ledger_is_an_error(tmp_path):
    with pytest.raises(AccountsMdError, match="不存在"):
        import_accounts(tmp_path / "nope.md", tmp_path / "pool.json")


# --------------------------------------------------------------------------- 接进网关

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
    """这一条才是「接入」本身：导入后网关真的多出一个可选的 provider。"""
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
    assert keys == {KEY_MAIN, KEY_A}, "两份额度必须各有各的 key"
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
    assert KEY_A not in out, "⛔ key 一旦进了转录就等于泄漏"
    assert KEY_MAIN not in out
    assert "原有 1 条" in out


def test_cli_exits_nonzero_when_the_table_is_missing(tmp_path, capsys):
    md = write_ledger(tmp_path, "# 台账\n\n还没建表。\n")

    rc = main(["import-accounts", "--md", str(md), "--accounts", str(tmp_path / "pool.json")])

    assert rc == 2
    assert "台账读不出账号" in capsys.readouterr().err


# --------------------------------------------------------------------------- 真台账

def test_the_real_ledger_is_still_parseable():
    """只消费显式指定的测试台账，不自动探测实例的凭据文件。"""
    explicit = os.environ.get("GW_TEST_ACCOUNTS_MD")
    if not explicit:
        pytest.skip("未显式指定 GW_TEST_ACCOUNTS_MD，不读取实例台账")
    real = Path(explicit).expanduser()
    assert real.is_file(), "显式指定的测试台账不存在，不能作为缺省跳过"

    r = parse_accounts_md(real.read_text(encoding="utf-8"))

    assert r.key_tables >= 1
    assert r.rows, "台账里一条带 key 的账号都读不出来 ⇒ 表头或列名被改动了"
