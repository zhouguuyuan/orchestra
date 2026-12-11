"""网关基础层（照 magpie 的分层重建）。

- `ir`       协议中立表示：所有 codec 之间唯一的交换格式
- `protocols` 各协议的 codec（Anthropic Messages / OpenAI Chat Completions）
- `sessions` 会话身份聚合（粘滞、用量、路由共用同一个 id）
- `rest`     上游失败 → Rest（到何时、为什么、作用域）
- `middleware` 请求/回复的改写钩子链
- `candidates` provider × 模型 × 进出协议 的候选与排序

⛔ 本包只放**纯逻辑**：不 import FastAPI / httpx / ledger。
   任何需要 IO 的东西留在 engine / router / quota 里。
"""
