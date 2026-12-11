"""把人工台账（`GITHUB_ACCOUNTS.md`）里的 OpenCode 账号并进账号池文件。

为什么要有这一层
----------------
`pool.py` 把「一个渠道模板 × N 个账号」展开成 N 份，池文件
（默认 `~/.orchestra_accounts.json`）里就是那 N 份 key。此前它的唯一写入者是
`OpenCode-Register/backend/export_gateway_pool.py`（读自己主密码加密的
`accounts.db` 导出）。注册改成**手工作业**之后（DataDome 在页面加载阶段就出
判决，自动化那条路的实测读数见 `GITHUB_ACCOUNTS.md` 末尾），材料落在了一张
markdown 表里 —— 于是缺的正是这一段：**台账 → 池文件**。

两件刻意不做的事
----------------
1. **不联网校验 key。** 这里只做文件操作；key 好不好用交给既有的 `probe`
   子命令报 —— 它走的是和真实调用**同一条**出网路径（含按渠道的代理），
   在这里另造一套校验只会得到「probe 通、实际调用不通」的假绿。
2. **不碰台账。** 密码、邮箱、作废记录都留在原处，这里只读。

⚠️ 台账与池文件里都有明文 key ⇒ 两者都在仓库外 / `.gitignore`，权限 0600。
本模块的任何输出**只印 slug 与身份，⛔ 不印 key**。

表怎么读（⛔ 不按列号）
----------------------
按**表头名**找列。理由：这张表是人手改的，中间加一列「付款状态」就会把后面
所有列号推移一格，而按列号读会**静默**把密码那一格当成 key 写进池子 ——
错的 key 不会报错，它只会让一个账号在轮换里被反复选中然后失败。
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

# 表头里认哪一列。用**子串**匹配（大小写不敏感），台账把这一列写成
# `OpenCode API key`。
KEY_HEADER = "api key"
USER_HEADER = "用户名"
MAIL_HEADER = "邮箱"

# 什么样的格子算「一把 key」：无空格、够长、纯 ASCII。占位符（`⬜ 待注册`、
# `—`、`TBD`）都进不来 —— 池子会拒绝空 key，但**不会**拒绝一把打错的 key。
KEY_VALUE = re.compile(r"^[A-Za-z0-9_.\-]{12,}$")

# slug 沿用 pool.py 里写下的命名法（稳定、可读、纯 ASCII）：
# `opencode-go`（主账号，人工建的那把）/ `opencode-go2` / `opencode-go3` …
# ⛔ 不用行号也不用邮箱：slug 会进 provider id 与 cache_domain，账本的历史
# 按它归档，换一次名历史就断了。
SLUG_STEM = "opencode-go"
SLUG_FIRST_N = 2

_SEPARATOR = re.compile(r"^\|[\s:\-|]+\|$")


class AccountsMdError(ValueError):
    """台账里**读不出账号**。

    与「读出来了但一条都没有」是两件事，必须分开报：前者是**不可估**
    （表被改名/拆走 ⇒ 该去看那份文档），后者是**未检出**（账号还没注册到取
    key 那一步 ⇒ 什么都不用做）。合成一个「0 条新账号」既不能行动、又会
    把「导入这条路断了」伪装成「还没有新账号」。
    """


@dataclass(frozen=True)
class MdRow:
    """台账里一条**带 key** 的记录。"""

    line_no: int
    username: str
    email: str
    api_key: str

    @property
    def identity(self) -> str:
        """给人看的身份串（进池文件的 `label`，⛔ 不含 key）。"""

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


# --------------------------------------------------------------------------- 读表

def _cells(line: str) -> list[str]:
    """一行 markdown 表格 → 格子列表；不是表格行 ⇒ 空列表。"""

    s = line.strip()
    if not s.startswith("|"):
        return []
    s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _is_separator(line: str) -> bool:
    return bool(_SEPARATOR.match(line.strip()))


def _col(header: list[str], needle: str) -> int | None:
    for idx, name in enumerate(header):
        if needle.lower() in name.lower():
            return idx
    return None


def _clean(cell: str) -> str:
    """台账里的身份是 `code` 包起来的 —— 反引号不能跟进池文件。"""

    return cell.strip().strip("`").strip()


def _cell_at(cells: list[str], idx: int | None) -> str:
    if idx is None or idx >= len(cells):
        return ""
    return _clean(cells[idx])


def parse_accounts_md(text: str) -> ParseResult:
    """扫出台账里带 API key 列的表，并按表头名取出每一行的账号。

    :param text (str): 台账全文

    :return ParseResult: 扫过的表数、带 key 列的表数、带 key 的行、没 key 的行

    :raises AccountsMdError: 一张带 key 列的表都没找到（= 不可估，别报成「0 条」）
    """

    lines = text.splitlines()
    result = ParseResult(tables=0, key_tables=0)
    i = 0
    while i < len(lines):
        header = _cells(lines[i])
        # 表头 = 一行表格 + 紧跟一行分隔行。少了后半句，正文里随便一行带 `|`
        # 的字都会被当成表头。
        if not header or i + 1 >= len(lines) or not _is_separator(lines[i + 1]):
            i += 1
            continue
        result.tables += 1
        key_col = _col(header, KEY_HEADER)
        if key_col is None:
            # 别的表（例如「已作废的中间产物」）没有 key 列，整张跳过 ——
            # 按列号硬读会把邮箱当 key。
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
                # 还没走到取 key 那一步（`⬜ 待注册`）—— 计数留痕，⛔ 不静默丢。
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
            f"没有找到带 {KEY_HEADER!r} 列的表（扫过 {result.tables} 张表）"
            "—— 表头被改名或拆走了，别把它读成「还没有新账号」"
        )
    return result


# --------------------------------------------------------------------------- 合并

def next_slug(used: set[str]) -> str:
    """挑一个没被占用的 slug：`opencode-go2` / `opencode-go3` / …

    ⛔ 不回收已用过的号：slug 进 provider id 与 cache_domain，账本按它归档，
    回收 = 把两个账号的额度历史接成一条。
    """

    n = SLUG_FIRST_N
    while f"{SLUG_STEM}{n}" in used:
        n += 1
    return f"{SLUG_STEM}{n}"


def merge_accounts(existing: list[dict], rows: list[MdRow]) -> tuple[list[dict], list[dict], list[MdRow]]:
    """把台账里的行并进池里的账号表。

    去重按 **api_key 逐字符**，不按 slug/邮箱：换了 slug 仍是同一个账号，
    而两把不同的 key 才是两份额度。已在池里的（含人工建的主账号）原样不动。

    :param existing (list): 池文件里现有账号（原样字典，未知字段一并保留）
    :param rows (list): 台账里带 key 的行

    :return tuple: (合并后的全量, 本次新增, 已在池中而跳过的行)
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


# --------------------------------------------------------------------------- 写盘

def _read_pool(path: Path) -> dict:
    """读池文件原文。

    先过一遍 `load_accounts`（池子自己的校验器）再取原文：一份本来就坏的池文件
    不该在这里被「顺手修好」，也不该被覆盖 —— 那会把「文件读不懂」变成
    「账号少了几条」，而后者看不出是坏。
    """

    load_accounts(path)
    return json.loads(path.read_text(encoding="utf-8"))


def _write_atomic(path: Path, payload: dict) -> None:
    """同目录临时文件 + `os.replace`：写一半被打断时旧文件仍然完整。"""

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
    """台账 → 池文件。

    **没新增就不写盘**：一次重跑不该改 `generated_at`、也不该多出一个备份 ——
    否则「文件被动过」这个信号会被每次空跑淹没。

    :param md_path (str | Path): 台账路径（`GITHUB_ACCOUNTS.md`）
    :param accounts_path (str | Path): 池文件路径
    :param dry_run (bool): 只算不写
    :param now (str | None): 覆盖 `generated_at`（测试用）

    :return ImportReport: 读数（新增/已跳过/条数前后）

    :raises AccountsMdError: 台账读不出账号，或读不出身份列
    :raises PoolError: 池文件不合法（⛔ 不覆盖一个读不懂的文件）
    """

    md = Path(md_path).expanduser()
    if not md.is_file():
        raise AccountsMdError(f"台账文件不存在：{md}")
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
    """本地时区、秒级 ISO —— 写成 `2026-10-07T02:32:00+08:00`，
    与既有池文件里那一行同形（`%z` 会印成 `+0800`，不是同一种写法）。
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
