"""Share a subgraph within one group expansion; separate loads must not reuse stale results."""
from __future__ import annotations

import pytest

from orchestra.core.groups import GroupError, parse_groups


class CountingProvider:
    def __init__(self):
        self.lookups = 0

    @property
    def models(self):
        self.lookups += 1
        return {"m": object(), "n": object()}


def _shared_graph(depth):
    raw = {"g0": {"members": ["p/m"], "routing": "order"}}
    for level in range(1, depth + 1):
        raw[f"g{level}"] = {"members": [f"group/g{level - 1}", f"group/g{level - 1}"],
                            "routing": "order"}
    return raw


@pytest.mark.parametrize("depth", [4, 7])
@pytest.mark.parametrize("reverse", [False, True])
def test_shared_subgraph_is_validated_once_per_parse(depth, reverse):
    raw = _shared_graph(depth)
    if reverse:
        raw = dict(reversed(list(raw.items())))
    provider = CountingProvider()
    groups = parse_groups(raw, {"p": provider}, {})
    assert list(groups) == list(raw)
    assert all(group.members == (("p", "m"),) and group.routing == "order"
               for group in groups.values())
    assert provider.lookups == 1, "Do not revalidate the same leaf declaration for every reference path"


def test_reuse_is_local_to_one_parse_and_does_not_mutate_old_results():
    raw = _shared_graph(4)
    provider = CountingProvider()
    first = parse_groups(raw, {"p": provider}, {})
    raw["g0"]["members"] = ["p/n"]
    second = parse_groups(raw, {"p": provider}, {})
    assert first["g4"].members == (("p", "m"),)
    assert second["g4"].members == (("p", "n"),)
    assert provider.lookups == 2


def test_completed_shared_group_does_not_mask_a_later_cycle():
    raw = {"leaf": {"members": ["p/m"]},
           "left": {"members": ["group/leaf", "group/right"]},
           "right": {"members": ["group/leaf", "group/left"]}}
    with pytest.raises(GroupError, match="cyclic nesting"):
        parse_groups(raw, {"p": CountingProvider()}, {})


def test_completed_shared_group_does_not_mask_invalid_reference():
    raw = {"leaf": {"members": ["p/m"]},
           "broken": {"members": ["group/leaf", "missing/m"]}}
    with pytest.raises(GroupError, match="unknown provider"):
        parse_groups(raw, {"p": CountingProvider()}, {})
