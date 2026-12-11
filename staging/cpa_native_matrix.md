# 官方 CPA 原生 Google（antigravity）协议矩阵

本切片只证明**协议形状与失败语义**：固定官方 CLIProxyAPI binary 在 Landlock
只放行 loopback 的条件下，把 Anthropic `/v1/messages` 请求翻译成 CPA 的
`/v1internal:generateContent` 与 `/v1internal:streamGenerateContent?alt=sse`，
再把上游响应翻译回 Anthropic。它**不**证明 Google 真实签发/验签，也**不**替代
逐腿真实凭据验证。

## 固定版本

| 项 | 值 |
| --- | --- |
| 上游版本 | CLIProxyAPI `v8.0.57`（tag commit `c2f402b45643f0740d70b9010fd7d8d0aab7ef65`） |
| binary | `staging/cliproxyapi-official-v8.0.57-XQuw0c4S/binary/cli-proxy-api` |
| SHA256 | `047e384525c93abe1c98cdf3769ed5b720f621030f9777254c2985c11904c985` |
| 隔离 | 私有运行目录 0700 / config 0600；Landlock 仅放行 mock 端口；literal `127.0.0.1` |
| 凭据 | 全部 `fake-` 前缀合成值；不读取、不生成、不落盘任何真实凭据 |

## 一条命令

```bash
cd AgentOS/orchestra && \
  .venv/bin/python -B -m pytest -o addopts= -q tests/test_cpa_native_matrix.py
```

矩阵本身也可单独运行（失败同样写证据，退出码非 0）：

```bash
cd AgentOS/orchestra && \
  .venv/bin/python -B staging/cpa_native_matrix.py \
    --timeout 5 --output staging/results/cpa-native-matrix.json
```

pytest 中的真实用例会**实际执行**上述 binary（不 skip、不 mock 掉 binary），
证据写入 pytest `tmp_path`；纯负控只调用现有公开函数接口。

## 仅复验 SSE 消费判据（不启动 binary）

```bash
cd AgentOS/orchestra && \
  .venv/bin/python -B -m pytest -o addopts= -q tests/test_cpa_native_matrix_sse.py
```

该文件用内存 HTTP 替身把合成 SSE 交给真实 `post_messages`／`case_text_sse`，
再通过替身 stack 和其他九项用例验证 `run_matrix` 的聚合、退出码和 JSON 落盘。
它不启动 CPA、CLI、Landlock 或网络，也不构成上述十项真实矩阵的运行验收。

## 10 项必过矩阵

1. `native_google_to_anthropic_nonstream`：非流式正文、`stop_reason`、上游
   `project` / `requestType=agent` / `userAgent=antigravity`。
2. `native_google_to_anthropic_sse`：SSE 正文、`end_turn`、`message_stop`、
   `alt=sse`、完整正数 usage，且没有显式错误或截断。
   `event: error`、`type: error` 或非 null 的 `error` 字段不能被正文和终止帧抵消。
3. `two_tool_use_and_tool_result_roundtrip`：两个 `tool_use` 与回传
   `tool_result` 的 id/name/args/result 一一对应，上游记录可见双 `functionCall`
   与双 `functionResponse`。
4. `thinking_signature_history_replay`：thinking 文本与合成签名进入历史后，
   上游收到 `thought=true` 与同一合成 `thoughtSignature`。
5. `two_isolated_prefixes`：两个 prefix 使用不同 project / token，互不串用。
6. `wrong_prefix_rejected_without_upstream`：坏 prefix 本地 400，且上游
   `generateContent` 计数不增加。
7. `upstream_401_not_success`：上游 401 不被伪装成成功。
8. `upstream_429_not_success`：上游 429 不被伪装成成功。
9. `upstream_500_not_success`：上游 500 不被伪装成成功。
10. `truncated_sse_not_success`：提前断流必须出现 `error` 且没有
    `message_stop`，不能当作干净结束。

负控（纯函数，不起 binary）：

- `_evidence_ok` 对缺项、`ok=False`、空列表一律返回 `False`；额外用例不能掩盖缺项。
- `parse_anthropic_sse` 对缺 `message_stop` 的流返回
  `saw_message_stop=False`；只有 thinking 的流不产生可见 `text`；
  `error` 事件返回 `saw_error=True`。

## usage 契约（首轮 null 的根因与收口）

首轮证据 `cases[0].detail.usage` 是 `null`，不能用绿灯掩盖记账缺失。核对官方源码后确认：

- `internal/translator/gemini/claude/gemini_claude_response.go` 的非流式分支读取
  flat `usageMetadata`，并在 `input_tokens == 0 && output_tokens == 0` 且
  `usageMetadata` 不存在时**删除** `usage` 字段；
- executor 负责拆掉上游的 `{"response": ...}` 包装，因此假上游必须显式返回
  `response.usageMetadata`，不能省略；
- 根因是本仓库假上游非流式分支漏写 usage，不是官方 binary 不返 usage。

最小修正只在假上游补 `response.usageMetadata`（合成值），并在非流式与 SSE
用例中要求 `input_tokens > 0`、`output_tokens > 0`。这些 token 数是**合成**的，
只用于证明翻译链路没有丢记账，**不是** Google 真实计费或配额读数。
SSE usage 按字段合并 `message_start` 与后续累计更新：末帧只含
`output_tokens` 时保留起始 `input_tokens`；重复累计值覆盖、不相加，缺失值不伪造。

## 合成签名边界

Gemini `thoughtSignature` 是本仓库按源码校验器支持的 field-2 → field-1 形状
构造的**合成 protobuf envelope**。它只证明 CPA 的签名透传/回放路径工作，
**没有**经过 Google 签发或验签；文档与证据都不得声称“真实 Google 签名通过”。

## 零真实凭据 / 不替代逐腿真实验证

- 除固定 binary 与 loopback 假上游外，不连接 Google、OAuth 或任何外部地址。
- 不包含真实 token、refresh token、project、账户或生产配置。
- 本矩阵通过 ≠ 真实账号可用。真实可用性仍需在各自批准范围内逐腿验证模型、
  配额、签名与结算；本切片不构成部署或生产可用性声明。

## 失败时下一步 / 清理

1. 先读证据里的 `error`、失败 case 的 `detail` 与 `cpa_log_tail`；退出码非 0
   不得当作 skip 或部分通过。即使逐项用例已经通过，stack 清理异常仍使整体
   `ok=false`、退出码为 1，保留逐项结果与实际错误，不自动重跑矩阵。
2. binary SHA 不符时停止，不替换、不降级、不绕过 `verify_binary`。
3. Landlock / loopback 失败时按报错处理；不放宽为任意网络或真实上游。
4. `native_stack` 回收本次独立 session 的 CPA 整组；CPA 清理异常也会尝试关闭
   mock 与日志读者。任一清理回调失败时保留私有运行目录，不删除可能仍在写入的
   状态；只有清理回调均正常返回后才默认删除目录。主动脱离 session 的后代不在
   此组回收保证内。用 `--keep-runtime` 诊断后，确认无在途写者再手工删除私有临时
   目录，不把临时 auth/kv/catalog 留在仓库或 HOME。
5. 任何“只有 thinking / 缺 `message_stop` / usage 为 0 或 null”都应视为待查项，
   不得改判据或伪造 usage 换绿灯。
