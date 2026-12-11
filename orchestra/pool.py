"""账号池：把**一个渠道模板**展开成「每账号一份」。

为什么需要它
------------
`config/providers.live.yaml` 里一个渠道只有一把 key（`api_key_env`）——
就是一个账号、一份额度。而 OpenCode Go 的额度是**按账号**给的
（5h = 月限的 20% / 周 50% / 月 100%），多账号就是多份额度。

网关的路由、粘滞、额度账本本来就是**按 provider** 组织的，所以「多账号」
在这里唯一需要的动作是：把同一个模板渠道复制成 N 份，每份换一把 key、
换一个 cache_domain。

cache_domain 为什么必须随账号变
------------------------------
上游的 prompt 缓存是**按账号隔离**的：两个账号共用同一个 domain，网关会
以为缓存是共享的，实际每次都 miss —— 而粘滞（sticky）正是拿 domain 做键的
（`router.py` 把 `sticky:{cache_domain}` 写进 `x-gateway-reason`）。
共用一个 domain = 把「换账号」伪装成「没换账号」。

quota_key 为什么是 slug 而不是展开后的 id
----------------------------------------
一个账号可能有多条**协议腿**：同一个 base_url 上同时开 openai 与 anthropic
两个入口（Go 就是这样），配置里就得写两条模板渠道。两条各自展开 ⇒ 同一个账号
展开成两个 provider id（`…__opencode-go2` 与 `…_anthropic__opencode-go2`），
而**上游给的额度只有一份**。

所以展开时填 `quota_key=a.slug`：每条腿都把自己的账记在「账号」这个键上
（`ProviderSpec.ledger_key`），两条腿共用一本。⛔ 这不是洁癖 —— 分开记时
两条腿各自只看得见自己那一半用量、**双双低估**，闸门迟迟不关，最后靠上游
402 兜底（实测：go2 的 anthropic 腿记 0.2566、openai 腿记 0.0000，
真实消耗是两者之和）。

⚠️ 两个字段的方向是**反的**，别顺手对齐：cache_domain **按腿**（两条腿是
两个上游入口，prompt 缓存不共享），额度 **按账号**（一份订阅一份额度）。

账号文件是谁写的
----------------
现在是 `accounts_md.import_accounts`（`cli import-accounts`）：把人工台账
`GITHUB_ACCOUNTS.md` 里带 key 的行并进来，按 key 逐字符去重。
此前是 `OpenCode-Register/backend/export_gateway_pool.py`（从那套主密码加密的
`accounts.db` 导出）—— 那个工具已随注册流程改成手工作业而退役。

⛔ 这个文件里**有明文 key**，按用户策略放在 `toolbox/secret/opencodego/accounts.json`，权限 0600；各服务环境变量分别保存在对应目录。

失效方向（刻意选的）
--------------------
配了 `pool:` 但文件不存在、或文件里一个 active 账号都没有 ⇒ **抛错**，
⛔ 不静默退回模板渠道。理由：退回模板 = 拿一个池子不知道的账号去答，
而这条请求的额度、粘滞、账本全都记在错误的实体上 —— 那是本仓最忌讳的
「静默改答别的渠道」。要回退就**删掉 `pool:` 段**，那是显式动作。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from pathlib import Path

from .types import ProviderSpec, parse_moment

# provider id 会进 `x-gateway-provider` 响应头（见 app.ascii_header），
# 所以 slug 必须是纯 ASCII。32 字符够长且一眼能读完。
SLUG_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")

ACTIVE = "active"


class PoolError(ValueError):
    """账号池文件不合法。

    与 ConfigError 分开，是为了让调用方能只对这一类错误给出「去跑导出脚本」
    这种具体处置 —— 别的配置错误没有这个动作。
    """


@dataclass(frozen=True)
class PoolAccount:
    """池里一个账号。

    slug 同时充当：provider id 后缀、cache_domain 后缀、**额度账本键**（`quota_key`）、
    看板上的可读标签。
    它必须是**稳定**的 —— 用 `opencode_provider_name`（`opencode-go`,
    `opencode-go2`, …）而不是行号或 uuid，否则账号一变、账本的历史就读不出来了。
    """

    slug: str
    api_key: str
    label: str = ""
    workspace_id: str = ""
    status: str = ""
    # 这个账号的订阅到期时刻（epoch 秒）。None ⇒ 继承模板 provider 的 expires_at。
    # 必须**按账号**存：同一个模板展开出来的账号是分别买的，到期日各不相同，
    # 用模板上的一个日期盖住全部账号，会让最早到期的那一个把整条渠道拖下水。
    expires_at: float | None = None


def load_accounts(path: str | Path) -> list[PoolAccount]:
    """读账号文件，**不过滤**状态。

    过滤留给调用方：它需要同时知道「文件里几条」和「active 几条」，
    否则「池子空了」和「文件没了」在读数上同形。

    :param path (str | Path): 账号文件路径

    :return list: 文件里全部账号，按文件顺序

    :raises PoolError: 文件不存在、不是合法 JSON、结构或字段不合法
    """

    p = Path(path).expanduser()
    if not p.is_file():
        raise PoolError(
            f"账号池文件不存在：{p}\n"
            f"  生成它：python -m orchestra.cli import-accounts --accounts {p}\n"
            f"  不想用池子：删掉配置里的 pool: 段（会退回模板渠道自己的 api_key_env）"
        )
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PoolError(f"{p}: 不是合法 JSON：{exc}") from exc
    if not isinstance(raw, dict):
        raise PoolError(f"{p}: 顶层必须是 object")
    entries = raw.get("accounts")
    if not isinstance(entries, list):
        raise PoolError(f"{p}: 缺 accounts 数组")

    out: list[PoolAccount] = []
    seen: set[str] = set()
    active_keys: dict[str, str] = {}
    for idx, item in enumerate(entries):
        if not isinstance(item, dict):
            raise PoolError(f"{p}: accounts[{idx}] 必须是 object")
        slug = item.get("slug")
        key = item.get("api_key")
        if not isinstance(slug, str) or SLUG_PATTERN.fullmatch(slug) is None:
            raise PoolError(
                f"{p}: accounts[{idx}].slug 必须是 {SLUG_PATTERN.pattern} 且为纯 ASCII，实得 {slug!r}"
            )
        if not isinstance(key, str) or not key.strip():
            raise PoolError(f"{p}: accounts[{idx}] ({slug}) 的 api_key 为空")
        if slug in seen:
            # 重名会让两个账号共用 id 与 cache_domain ⇒ 账本把两份额度混成一份，
            # 且看板上看不出是两个人。这是必须硬拦的。
            raise PoolError(f"{p}: slug 重复 {slug!r} —— id 与 cache_domain 都会撞在一起")
        seen.add(slug)
        if item.get("status") == ACTIVE:
            # 不同 slug 不能把同一有效凭据变成两份容量；历史非 active 记录保留。
            normalized_key = key.strip()
            if normalized_key in active_keys:
                raise PoolError(
                    f"{p}: active 账号 {active_keys[normalized_key]!r} 与 {slug!r} 使用重复凭据；"
                    "不能将同一凭据计为两份账号容量"
                )
            active_keys[normalized_key] = slug
        try:
            expires_at = parse_moment(item.get("expires_at"))
        except ValueError as exc:
            raise PoolError(
                f"{p}: accounts[{idx}] ({slug}).expires_at 无法解析：{exc}"
            ) from exc
        out.append(
            PoolAccount(
                slug=slug,
                api_key=key.strip(),
                label=str(item.get("label") or ""),
                workspace_id=str(item.get("workspace_id") or ""),
                status=str(item.get("status") or ""),
                expires_at=expires_at,
            )
        )
    return out


def build_variants(template: ProviderSpec, accounts: list[PoolAccount]) -> dict[str, ProviderSpec]:
    """把一个模板渠道复制成「每账号一份」。

    改四样：id、api_key、cache_domain、**quota_key**，外加**账号自己**的到期时刻。
    别的（base_url / 出站头 / 单价 / 额度窗口 / 模型表）**逐字继承** ——
    它们是渠道属性，不是账号属性。

    ⭐ `quota_key=a.slug`：同一个账号的多条协议腿（openai 腿 + anthropic 腿）
    展开后 id 不同、cache_domain 不同，但账本键**相同** ⇒ 共用一份额度账。
    单腿渠道（模板只被展开一次）填了也无害：键仍是这个账号，与 id 一一对应。
    原因见模块 docstring。

    到期时刻算最后一样：账号文件里写了就用它，没写才继承模板的。方向不能反 ——
    模板上的日期是「不知道各账号情况时」的默认，账号自己写的才是事实。

    :param template (ProviderSpec): 配置里写好的模板渠道
    :param accounts (list): 池里要展开的账号

    :return dict: 变体 id ⇒ 变体规格
    """

    return {
        f"{template.id}__{a.slug}": replace(
            template,
            id=f"{template.id}__{a.slug}",
            api_key=a.api_key,
            cache_domain=f"{template.cache_domain}__{a.slug}",
            quota_key=a.slug,
            expires_at=a.expires_at if a.expires_at is not None else template.expires_at,
        )
        for a in accounts
    }
