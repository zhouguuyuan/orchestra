"""Routing groups, a foundational object adapted from magpie.

A group is an ordered member list containing `provider/model` or another group:

    groups:
      gpt-pool:
        members: [a/gpt-5, b/gpt-5]
        routing: order
      claude-anywhere:
        members: [c/claude-opus, group/gpt-pool, d/deepseek]
        routing: order

Relationship to existing `model_aliases` : an alias is a minimal, single-layer implicit smart group. Groups support
nesting and explicit order; expansion still produces a `(ProviderSpec, model)` list, so routing need not
know whether candidates came from an alias or group.

Version 1 accepts only two routing names:
   order -- strict member order, retaining complete admission/quota/breaker checks per member
   smart -- existing within-group scoring, matching alias behavior
   Reject other names at load time; silently ineffective policy is harder to diagnose than an explicit error.
"""
from __future__ import annotations

from dataclasses import dataclass

SUPPORTED_ROUTING = ("order", "smart")


@dataclass(frozen=True)
class GroupSpec:
    name: str
    members: tuple[tuple[str, str], ...]   # Expanded (provider_id, model) pairs
    routing: str = "smart"


class GroupError(ValueError):
    pass


def parse_groups(
    raw: object,
    providers: dict,
    aliases: dict,
) -> dict[str, GroupSpec]:
    """Parse the `groups:` section and expand nesting at load time."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise GroupError("groups must be a mapping")
    declared = raw
    out: dict[str, GroupSpec] = {}
    # Reuse only completed subgraphs from this parse; check cycles before consulting unfinished work.
    expanded: dict[str, tuple[tuple[str, str], ...]] = {}

    def expand(name: str, stack: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
        if name in stack:
            raise GroupError(f"group {name}: cyclic nesting {stack + (name,)}")
        if name in expanded:
            return expanded[name]
        body = declared.get(name)
        if not isinstance(body, dict):
            raise GroupError(f"group {name}: must be a mapping")
        unknown = set(body) - {"members", "routing"}
        if unknown:
            # Reject misspelled keys such as routin: order rather than silently reverting to smart.
            raise GroupError(f"group {name}: unknown keys {sorted(unknown)}; supported keys are members / routing")
        routing = str(body.get("routing") or "smart")
        if routing not in SUPPORTED_ROUTING:
            raise GroupError(
                f"group {name}: routing={routing!r} is unsupported; available:{list(SUPPORTED_ROUTING)}"
            )
        members = body.get("members")
        if not isinstance(members, list) or not members:
            raise GroupError(f"group {name}: members must be a nonempty list")
        chain: list[tuple[str, str]] = []
        for item in members:
            if not isinstance(item, str) or "/" not in item:
                raise GroupError(f"group {name}: member {item!r} must be provider/model or group/<id>")
            head, _, tail = item.partition("/")
            if head == "group":
                if tail not in declared:
                    raise GroupError(f"group {name}: member references an undeclared group {tail!r}")
                chain.extend(expand(tail, stack + (name,)))
                continue
            if head not in providers:
                raise GroupError(f"group {name}: unknown provider {head!r}")
            if tail not in providers[head].models:
                raise GroupError(f"group {name}: provider {head!r} has no declared model {tail!r}")
            chain.append((head, tail))
        # Deduplicate while retaining first appearance: ask a model only once per group.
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
    # Reject group/alias name collisions, which would define conflicting candidate chains.
    clash = sorted(set(out) & set(aliases))
    if clash:
        raise GroupError(f"groups conflict with model_aliases:{clash}")
    return out
