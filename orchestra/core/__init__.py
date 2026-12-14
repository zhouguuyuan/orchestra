"""Gateway foundations following magpie’s layering.

- `ir`       Protocol-neutral representation shared by all codecs
- `protocols` Protocol codecs (Anthropic Messages / OpenAI Chat Completions)
- `sessions` Shared session identity for affinity, usage and routing
- `rest`     Upstream failures to Rest state with deadline/reason/scope
- `middleware` Request/response rewrite Hook chains
- `candidates` Provider/model/inbound-outbound protocol candidates and ranking

Pure logic only: no FastAPI/httpx/ledger imports in this package.
   Keep I/O in engine/router/quota.
"""
