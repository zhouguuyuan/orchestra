# 用 magpie 的基础重建网关核心

> 参照对象：[`yetone/magpie`](https://github.com/yetone/magpie)（Go，本地 LLM 网关）。
> 本文只记录**本仓采纳了它的哪些基础**、**哪些没搬**、以及**怎么验证**。

## 1. 为什么重构

旧基础的四个身份被焊在一个 `ProviderSpec` 上：

| 身份 | 旧基础 | magpie 基础 |
|---|---|---|
| 厂商账号（额度） | `provider` + `quota_key` | Account |
| 凭据 | `api_key_env` | Key |
| 协议腿 | `adapter`（一个 provider 只能说一种协议） | Provider 的 per-protocol Endpoints |
| 路由单位 | `(provider, model)` | Candidate = 账号 × key × 模型 × 进出协议 |

后果是具体的：生产配置里同一个 cliproxy 账号被迫写成 `cliproxy_codex` 与
`cliproxy_codex_anthropic` 两个 provider（两条腿、两本额度账），而路由层再用
「协议不匹配」把它们互相挡掉。magpie 的 `candidate / group / rest / IR`
把这几件事拆开，本仓照此重建。

## 2. 新分层

```
orchestra/core/          纯逻辑，不 import FastAPI / httpx / ledger
├── ir.py                  协议中立表示：Part / Message / Tool / Request / Event / Usage / Result / Collector
├── protocols/
│   ├── base.py            Codec 契约 + SSE 工具
│   ├── anthropic.py       Anthropic Messages ⇄ IR（含流式）
│   └── openai.py          OpenAI Chat Completions ⇄ IR（含流式）
├── candidates.py          一条腿能否接这次请求：native / 原生入口 / translate
├── groups.py              有序、可嵌套的路由组（order / smart）
├── rest.py                失败 → Rest（到何时、为什么、作用域）
├── sessions.py            会话身份：原生头 > metadata.user_id > 稳定前缀哈希
├── tools.py               工具交换不变式：配对修复 + 可逆 id 编码
├── usage.py               IR Usage ⇄ 账本 Usage 的唯一换算边界
├── fidelity.py            跨协议无法表达的字段（记录，不静默丢）
├── middleware.py          请求/回复改写钩子链（作用在 IR 上，失败开放）
└── stream.py              SSE 切帧 + 跨协议实时翻译
```

引擎只在新引入的边界上使用它们：

- **同协议**（含 `protocols` 声明的原生入口）：仍然**原样转发字节**，旧行为逐位不变。
- **跨协议**：`入口 codec → IR → 出口 codec`；流式走 `StreamTranslator`，
  一条事件进、一批帧出，不整段缓冲。
- **路由**：`Decision` 多带 `protocol` / `base_url`；同一档内**精确协议候选优先于翻译腿**。

## 3. 行为契约（没变的部分）

以下全部保持原样，并由既有测试钉住：

- HTTP 入口 `/v1/messages`、`/v1/chat/completions`、`/v1/models`、`/admin/*` 的路径与形状。
- `x-gateway-request-id / provider / model / reason` 响应头。
- 重试预算 `min(8, max(max_attempts, 候选数))`、救援重试、鉴权失败压过瞬时失败。
- 额度账本、官方读数、CPA/cliproxy、pool、生命周期、钱闸、通知。
- YAML 字段：`providers / model_aliases / pool / control / settings`；新字段全部可选。
- 默认**不**开跨协议翻译：既有配置的路由结果不变。

## 4. 新配置

### 4.1 一个账号多协议原生入口

```yaml
providers:
  deepseek:
    adapter: openai_compatible
    base_url: https://api.deepseek.com
    api_key_env: DEEPSEEK_API_KEY
    cache_domain: deepseek
    protocols:
      anthropic: https://api.deepseek.com/anthropic
    models: {deepseek-flash: {capabilities: [tool_calling]}}
```

同一个 provider / 同一把 key / 同一本额度账，Anthropic 请求直接走
`https://api.deepseek.com/anthropic/v1/messages`，**不经过 IR**。

### 4.2 跨协议翻译（显式开启）

```yaml
providers:
  openai_only:
    adapter: openai_compatible
    base_url: https://api.example.com
    api_key_env: EXAMPLE_KEY
    cache_domain: example
    translate: true
    models: {some-model: {}}
```

开启后，Anthropic 客户端可以把它当作候选（OpenAI Chat 上游），经 IR 转换。
它**永远排在同协议候选之后**；只有精确候选全部不可用时才会被选中。

### 4.3 路由组

```yaml
groups:
  inner:
    members: [b/m, c/n]
    routing: order
  claude-anywhere:
    members: [a/m, group/inner, d/deepseek]
    routing: order
```

- `order`：严格按成员顺序（每条仍走完整的准入/额度/熔断检查）。
- `smart`：组内沿用既有打分（与 `model_aliases` 行为一致）。
- 载入期拒绝：未知成员、成环、与 alias 重名、不支持的 routing 名。

### 4.4 中间件

```yaml
middleware:
  - max_tokens_floor
```

v1 只有一个内置钩子 `max_tokens_floor`（推理模型流式请求的最小答案预算）。
钩子异常只废它自己，不影响请求。

⚠️ **中间件只作用于跨协议翻译路径**：钩子的输入是 IR，而同协议直通按设计
逐字节转发、不构造 IR。要影响原生腿，请用 provider 自己的出站头/适配器配置。

## 5. 迁移：把分裂的腿合回一个账号

```yaml
# 旧：同一账号两条腿、两本账
providers:
  deepseek:            {adapter: openai_compatible, base_url: https://api.deepseek.com, ...}
  deepseek_anthropic:  {adapter: anthropic,         base_url: https://api.deepseek.com/anthropic, ...}

# 新：一个 provider，两种原生入口
providers:
  deepseek:
    adapter: openai_compatible
    base_url: https://api.deepseek.com
    protocols: {anthropic: https://api.deepseek.com/anthropic}
```

别名里把 `deepseek_anthropic/deepseek-flash` 换成 `deepseek/deepseek-flash` 即可。
⚠️ 额度账本键会变（两条腿合成一个）：历史账本不迁移，切换后当日用量从新键起算。

## 6. 验证

```bash
# 基础层纯逻辑
.venv/bin/python -m pytest tests/test_codec_anthropic.py tests/test_codec_openai.py \
  tests/test_core_translation.py tests/test_core_usage.py tests/test_core_tools.py \
  tests/test_groups.py -q

# 引擎端到端（假上游，证明 Anthropic 客户端 → OpenAI 上游往返）
.venv/bin/python -m pytest tests/test_gateway_translation.py -q

# 既有行为回归
.venv/bin/python -m pytest tests/test_router.py tests/test_config.py \
  tests/test_gateway_e2e.py tests/test_quota.py -q

# 配置仍可解析
.venv/bin/python -m orchestra.cli check --config config/providers.live.yaml
```

## 7. 没搬的部分（诚实清单）

magpie 的以下能力**没有**进入本次基础层，理由是没有真实需求或成本高于收益：

- 路由策略 `rotate / usage / pace / weight / drain / cheapest / fastest`：
  组只支持 `order` 与 `smart`。
- Rest 的全部台账细节（sink、guessed 延迟、按窗口续期、手动 Unrest）：
  本仓只采纳「失败带到期时刻 + 作用域」这一个契约，冷却仍由既有 Breaker 管。
- 插件运行时（JS 中间件、MCP 工具、插件账号）与 GUI/TUI。
- Responses / Gemini 协议 codec：只做了 Anthropic Messages ⇄ OpenAI Chat。
- 厂商私有语义（cache_control 断点、sealed thinking、reasoning_content）跨协议时
  按「无法表达就丢弃」处理；同协议直通仍然逐字节保留。

## 8. 回退

新字段全部是可选的；不写 `translate / protocols / groups / middleware` 时，
路由与转发路径与重构前逐位一致。要整体退回：把 `orchestra/core/` 从
import 图里摘掉即可（引擎对它的依赖只有 `candidates/sessions/middleware/stream` 四处）。
