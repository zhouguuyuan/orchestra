"""IR Usage ⇄ 账本 Usage 的唯一换算边界。

两套字段名不同，但语义必须**逐位一致**，否则同一条请求走翻译腿与走原生腿
会在额度账上记出两个价：

    IR           账本（types.Usage）
    input    →   input_tokens        （都**不含**缓存读/写）
    output   →   output_tokens
    cache_read → cache_read_tokens
    cache_write→ cache_write_tokens

⛔ 这里的 input/cache 拆分口径由 codec 负责（OpenAI 的 prompt_tokens 含
cached_tokens，codec 读入时减、写出时加）。本模块只做字段搬运，不再二次加减。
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
    """累计读数合并：取各字段最大值（流式里同一字段会反复上报累计值）。"""
    into.input = max(into.input, other.input)
    into.output = max(into.output, other.output)
    into.cache_read = max(into.cache_read, other.cache_read)
    into.cache_write = max(into.cache_write, other.cache_write)
    into.reasoning = max(into.reasoning, other.reasoning)
    return into
