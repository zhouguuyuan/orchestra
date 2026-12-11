# CPA 固定 provider/model 隔离验证器

`staging/cpa_verify.py` 是**传输验证器**，不是迁移/发布器：它只回答「候选配置里
每一个 provider/model，经隔离 Gateway 的公开 HTTP 面调用时，身份、文本与流终止
是否真实正确」。它不启动服务、不连生产、不读真实 key、不执行 promote；最终晋升
仍由 `stage.sh` 与 owner 完成。

## 为什么需要它

旧 `stage.sh verify` 只发 `smart-cc` / `gemini-cc` / `go` 等聚合别名。聚合池
会回退到别的 provider/model，即使目标腿不可用也可能拿到 200 与可见文本，形成
**伪 PASS**。本验证器为每个 `provider/model` 生成唯一单腿 alias，逐腿验证；
`fallback`、`GET /v1/models`、`/healthz` 都不算通过。

## 三步流程

### 1. 生成 probe 配置

```bash
cd AgentOS/orchestra
.venv/bin/python staging/cpa_verify.py config \
  --candidate staging/providers.candidate.yaml \
  --output /tmp/cpa-probe-<stamp>.yaml
```

- 从候选 YAML **语义克隆**，保留所有 providers/models、原始 alias 与 settings。
- 为每个 `provider/model` 追加 `cpa-probe-<sha256(provider/model)>`，每个 alias
  恰好一条目标：`["provider/model"]`。
- 原候选文件只读，一个字节都不改；输出原子写且权限 `0600`。
- 拒绝覆盖候选源、生产 `config/providers.live.yaml` 或同名文件。
- 输出只包含环境变量名，绝不写入 key 值；本工具也不会加载 `settings.env_files`。

### 2. 启动隔离 Gateway（由 owner/父进程执行）

```bash
.venv/bin/python -m orchestra.cli serve \
  --config /tmp/cpa-probe-<stamp>.yaml \
  --host 127.0.0.1 --port 8010 \
  --ledger staging/ledger.db --log-level warning
```

验证器只接受**字面 loopback** `http://127.0.0.1:<port>`（或 `[::1]`），并拒绝
`8000` / `8080` / `8317` 这些生产/旧入口端口。它不会自己起服务，也不会做健康
检查来「证明可用」。

### 3. 跑完整必需用例

```bash
.venv/bin/python staging/cpa_verify.py run \
  --candidate staging/providers.candidate.yaml \
  --base-url http://127.0.0.1:8010 \
  --output staging/results/cpa-verify-<stamp>.json \
  [--with-paid] [--cpa-manifest PATH] [--control-ledger PATH]

带 `--control-ledger` 时，只读生产原生停用状态，经管理 API 同步并核对隔离实例，
再对启用渠道执行用例。停用项保留 `excluded_by_policy`、`error=provider_disabled`、
`ok=false`，不发推理，也不伪造成 PASS。显式账本不可读或状态同步失败即拒绝。
不带该参数仍按原来的全部 Plan 必需策略。`stage.sh` 自动传入真实生产账本，
并在别名探测前调用 `sync-controls`；无需人工维护另一份排除清单。
```

按候选**原始顺序枚举全部 provider/model**（不是取前 N 个），每个模型各跑：

| adapter | 路径 | 用例 |
| --- | --- | --- |
| `anthropic` | `POST /v1/messages` | 非流式 + SSE |
| `openai` / `openai_compatible` | `POST /v1/chat/completions` | 非流式 + SSE |

每个 case 使用全新的 `x-session-id`，避免粘滞/账号绑定把不同用例串线。

## PASS 判据（全部满足）

- HTTP 200；
- `x-gateway-provider` **严格等于**目标 provider id；
- `x-gateway-model` **严格等于**目标 model 名；
- 非流式：响应体里有可见 text（只有 thinking/reasoning 不算）；
- Anthropic SSE：必须出现 `message_stop` 且累计到可见 text；
- OpenAI SSE：必须出现 `data: [DONE]` 且累计到可见 text；
- 截断、无终止标记、错身份、只有 thinking、坏 JSON 一律 FAIL；
- SSE 的 `event: error`、`type: error` 或非 `null` 的 `error` 字段一律为 `upstream_sse_error`，
  即使已有可见文本并出现终止帧也不能 PASS；错误正文不进入结果，不按 HTTP 降级处理；
- 只允许 `POST` 指定的两个协议面；不把 `GET /v1/models`、健康检查或 fallback
  当作 PASS。

体积与时间有界：单次响应 ≤ 2 MiB、单行 SSE ≤ 256 KiB、全部用例共享总 deadline
（默认 240 s）。deadline 到期时**未跑项保留为 `not_run` 失败**，不会静默省略。

从网关源码目录离线复验错误帧、既有传输与发布绑定（不发真实推理）：

```bash
.venv/bin/python -m pytest tests/test_cpa_verify_sse_error.py tests/test_cpa_verify.py tests/test_cpa_release.py -o addopts= -q
```

新增反例只使用 MockTransport；HTTP 200、文本与终止帧均存在但带错误时，持久结果必须为 FAIL。
候选不改、响应与客户端关闭、错误正文不落盘也有断言。这不是实际渠道或业务任务验收。

## 付费腿策略

`billing: payg`（及其它非 `plan`）的用例默认标记 `excluded_by_policy`，不属于
required，也**不会发出任何请求**。只有显式 `--with-paid` 才把它们加入 required；
不能借聚合 alias 自动付费。

## 输出与退出码

输出 JSON 只含白名单字段：

```json
{
  "candidate_sha256": "...",
  "required": [{"provider":"...","model":"...","protocol":"anthropic","stream":false}],
  "excluded_by_policy": [ ... ],
  "cases": [{
    "provider":"...", "model":"...", "protocol":"anthropic", "stream":false,
    "status":"pass|fail|not_run|excluded_by_policy",
    "observed_provider":"...", "observed_model":"...",
    "visible_text":"...", "terminated":true, "ok":true, "error":""
  }],
  "result": "PASS|FAIL",
  "cpa_manifest": {"sha256":"...", "binary_sha256":"...", "...":"..."}
}
```

`error` 只放稳定机器码（如 `http_500`、`provider_identity_mismatch`、
`sse_not_terminated`），**不落**原始 headers/body/secret。`--cpa-manifest PATH`
只绑定 manifest 文件 SHA-256 与其顶层/一层 `binary`/`config`/`runtime` 中声明的
身份字段（sha、路径、端口、时间等），不导入任何 runtime 模块。

退出码：required 全部通过 `0`；任何 required 失败 `1`；参数/候选形状错误 `2`。

## 失败后的下一步

1. 确认隔离实例确实用**上一步生成的 probe 配置**启动，端口与 `--base-url` 一致；
2. 看失败用例的 `provider/model/protocol/stream`：`provider_identity_mismatch` /
   `model_identity_mismatch` 说明聚合/回退或 alias 配错；`sse_not_terminated`
   说明上游或网关截断；`no_visible_text` 说明只有 thinking 或空响应；
3. 修候选或上游后，重新 `config` → 重启隔离实例 → `run`；**不要**用旧的
   `verify-*.txt` 结论直接 promote；
4. 真实晋升仍走 `stage.sh accept/verify/promote` 与 owner 审批；本工具不替代
   gate/审批，也不证明非传输层（额度、路由、结算）正确。

## 边界

- 单元测试全部使用进程内假 HTTP server，不启动真实服务、不碰 CPA/账户。
- 真实验证需要真实隔离服务与最小推理；本工具不自行发起、不重播会话。
- 这是一次**传输层**验证：provider/model 身份与流完整性通过，不等于候选可以
  上线；配额、计费、路由策略与晋升仍需既有门禁。
