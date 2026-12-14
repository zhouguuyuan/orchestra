"""Sole conversion boundary between IR Usage and ledger Usage.

Field names differ but semantics must match exactly, so translated/native paths
record the same request cost:

    IR           Ledger (types.Usage)
    input    ->   input_tokens        (both exclude cache reads/writes)
    output   →   output_tokens
    cache_read → cache_read_tokens
    cache_write→ cache_write_tokens

Codecs own input/cache separation: OpenAI prompt_tokens includes
cached_tokens, subtracted on decode and added on encode. This module transfers fields without further arithmetic.
"""
from __future__ import annotations

from ..types import Usage as LedgerUsage
from .ir import Usage as IRUsage


def to_ledger(u: IRUsage) -> LedgerUsage:
    return LedgerUsage(
        input_tokens=u.input,
        output_tokens=u.output,
        cache_read_tokens=u.cache_read,
        cache_write_tokens=u.cache_write,
    )


def from_ledger(u: LedgerUsage) -> IRUsage:
    return IRUsage(
        input=u.input_tokens,
        output=u.output_tokens,
        cache_read=u.cache_read_tokens,
        cache_write=u.cache_write_tokens,
    )


def merge_max(into: IRUsage, other: IRUsage) -> IRUsage:
    """Merge cumulative readings by fieldwise maxima; streams repeatedly report cumulative values."""
    into.input = max(into.input, other.input)
    into.output = max(into.output, other.output)
    into.cache_read = max(into.cache_read, other.cache_read)
    into.cache_write = max(into.cache_write, other.cache_write)
    into.reasoning = max(into.reasoning, other.reasoning)
    return into
