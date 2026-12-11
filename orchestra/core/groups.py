"""路由组（Routing Group）——magpie 的基础对象之一。

一个组是**有序**的成员列表，成员可以是 `provider/model`，也可以是另一个组：

    groups:
      gpt-pool:
        members: [a/gpt-5, b/gpt-5]
        routing: order
      claude-anywhere:
        members: [c/claude-opus, group/gpt-pool, d/deepseek]
        routing: order

与既有 `model_aliases` 的关系：alias 是「一层、隐式 smart」的最小组。组支持
嵌套与显式顺序，展开后仍然是 `(ProviderSpec, model)` 列表 ⇒ 路由层不需要
知道「这是 alias 还是 group」，它只看到一条候选链。

⛔ v1 只支持两种 routing 名：
   order —— 严格按成员顺序（每一条仍走完整的准入/额度/熔断检查）
   smart —— 组内按现有打分排序（与 alias 行为一致）
   其它名字在载入期拒绝：写了一个不生效的策略，比写错更难查。
"""
from __future__ import annotations

from dataclasses import dataclass

SUPPORTED_ROUTING = ("order", "smart")


@dataclass(frozen=True)
class GroupSpec:
    name: str
    members: tuple[tuple[str, str], ...]   # 已展开的 (provider_id, model)
    routing: str = "smart"


class GroupError(ValueError):
    pass


def parse_groups(
    raw: object,
    providers: dict,
    aliases: dict,
) -> dict[str, GroupSpec]:
    """解析 `groups:` 段并**在载入期**展开嵌套。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise GroupError("groups 必须是 mapping")
    declared = raw
    out: dict[str, GroupSpec] = {}
    # 仅复用本次解析中已完成的子图；未完成时不记缓存，环检测仍先执行。
    expanded: dict[str, tuple[tuple[str, str], ...]] = {}

    def expand(name: str, stack: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
        if name in stack:
            raise GroupError(f"group {name}: 嵌套成环 {stack + (name,)}")
        if name in expanded:
            return expanded[name]
        body = declared.get(name)
        if not isinstance(body, dict):
            raise GroupError(f"group {name}: 必须是 mapping")
        unknown = set(body) - {"members", "routing"}
        if unknown:
            # 拼错的键（例如 routin: order）会让策略静默退回 smart —— 载入期拒绝
            raise GroupError(f"group {name}: 未知键 {sorted(unknown)}；只支持 members / routing")
        routing = str(body.get("routing") or "smart")
        if routing not in SUPPORTED_ROUTING:
            raise GroupError(
                f"group {name}: routing={routing!r} 不支持；可用：{list(SUPPORTED_ROUTING)}"
            )
        members = body.get("members")
        if not isinstance(members, list) or not members:
            raise GroupError(f"group {name}: members 必须是非空列表")
        chain: list[tuple[str, str]] = []
        for item in members:
            if not isinstance(item, str) or "/" not in item:
                raise GroupError(f"group {name}: 成员 {item!r} 必须是 provider/model 或 group/<id>")
            head, _, tail = item.partition("/")
            if head == "group":
                if tail not in declared:
                    raise GroupError(f"group {name}: 成员引用了未声明的 group {tail!r}")
                chain.extend(expand(tail, stack + (name,)))
                continue
            if head not in providers:
                raise GroupError(f"group {name}: 未知 provider {head!r}")
            if tail not in providers[head].models:
                raise GroupError(f"group {name}: provider {head!r} 未声明模型 {tail!r}")
            chain.append((head, tail))
        # 去重但保留首次出现的位置：同一个模型在一个组里只该被问一次
        seen: set[tuple[str, str]] = set()
        deduped: list[tuple[str, str]] = []
        for pair in chain:
            if pair not in seen:
                seen.add(pair)
                deduped.append(pair)
        expanded[name] = tuple(deduped)
        return expanded[name]

    for name in declared:
        body = declared[name]
        routing = str((body or {}).get("routing") or "smart") if isinstance(body, dict) else "smart"
        out[name] = GroupSpec(name=name, members=expand(name, ()), routing=routing)
    # 组名与 alias 重名 ⇒ 两个来源给出不同的候选链，必须拒绝
    clash = sorted(set(out) & set(aliases))
    if clash:
        raise GroupError(f"groups 与 model_aliases 重名：{clash}")
    return out
