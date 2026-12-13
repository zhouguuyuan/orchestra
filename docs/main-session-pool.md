# 当前主会话的原生模型池

## 入口与启用

当前 CC 作为前端继续负责消息展示、权限、业务工具和会话历史；Orchestra 作为其已有 Messages 端点选择 Super 池。不是启动另一个需要用户操作的主会话，也不把子任务结果复制进前端。

先安装 [CliWeave](https://github.com/zhouguuyuan/cliweave) 原生插件（Python 3.11+；可安装其 wheel 或 Orchestra 的 `native` extra）。连接、认证、进程清理与模型桥只有 CliWeave 一份实现；Orchestra 保留池策略、费用门禁和服务端工具适配。缺少插件时普通 HTTP 网关仍可运行，显式启用原生桥会返回可操作的安装错误。

在实例候选配置的 `settings` 中显式启用，经 `orchestra publish` 发布：

```yaml
settings:
  native_claude_bridge: true
```

池顺序仍只有一份真源：`model_pools.agentos-superior`。`claude-official` 目标仍为 `provider: null`；它通过未修改的本机 Claude Code 连接官方服务，不成为持有订阅 token 的 HTTP provider。关闭开关并发布即可回退到原来的原生 CLI/API 分离行为。未启用时旧配置行为不变。

启用后，`orchestra super` 让交互 CC 连接完整的 `agentos-superior` 网关入口，而不是 exec 池首位。已经连接同一实例、请求该池的 CC 不需要重新开终端；服务升级后后续请求消费新路径。它不能改变连接其他端点或固定其他模型入口的会话，也不能在一次已在生成的模型推理中途迁移隐藏状态。

## 回复和工具路径

1. 当前 CC 的 Messages 请求进入网关。
2. 选中官方目标后，网关在私有临时目录启动官方 CLI。认证、刷新与模型请求留在 CLI；不读取或复制原生凭据，不改 HOME、登录、托管策略或嵌套保护。
3. CLI 的 partial `stream-json` 文本事件转换为同一 HTTP 连接上的 SSE，前端增量显示，不等待完成后粘贴 `result`。
4. CLI 仅拥有显式声明的 MCP 中继工具，没有内置业务工具。每个调用通过私有 Unix socket 交回网关，再以原始名称及新 `tool_use_id` 返回当前 CC。工具输入按调用方 JSON Schema 校验。
5. 当前 CC 执行自己的权限流程和工具，把 `tool_result` 发回。网关按会话及完整待处理 ID 集合唯一匹配，唤醒原来的 MCP 调用；不重新提交业务任务。续接身份优先使用显式会话头或 `metadata.user_id`，缺失时使用首条用户消息，不把会变化的 system、缓存标记或工具目录放入执行匹配键。HTTP 后继可以更新工具目录；活动原生会话的工具定义仍须单独保持一致，真正变化返回 `tool_catalog_changed`，不冒充会话丢失。
6. 原生 CLI 的有效成功终态与退出码共同决定完成；HTTP 200、进程启动或文本本身不算成功。取消、断连、超时和服务关闭回收本次自有进程组、待处理调用和临时目录。

只允许中继工具不等于批准业务工具：内部 MCP 回调不执行文件、Shell 或网络业务操作；真正授权仍在当前 CC。原生拒绝不能通过换目标绕过。

## 额度顺流与不重放

官方 CLI 明确返回限流或额度拒绝，且当前模型回合尚未交出文字或工具时，网关冷却该目标并继续 canonical 池。调用方已执行的工具及结果作为历史交给后继。已有 CC 从 HTTP 后端接入时，也可导入完整配对的外部工具历史。缺少重置时间时冷却 60 秒。连续 HTTP 后继沿用有序路由、用量和付费门禁。

普通工具结果继续按会话及完整 ID 集合交回活动进程。原生进程过期或因网关重启退出后，若历史中最后一批 Claude 工具调用与回传结果完整配对，且没有活动进程持有这些调用，网关可用这些历史启动一次文本回复。Claude 明确限流时，可用已配置且通过准入检查的 Plan HTTP 目标完成回复。恢复回合关闭工具，下一条用户消息恢复正常工具选择。旧工具结果中的图片由文字占位，原始图片保存在前端历史中。

认证失败、权限拒绝、超时、协议损坏、未知启动状态，以及已交出文字或工具后的错误，不跨目标重放。错误保留为 HTTP 错误或 SSE error，不补成功终态。

## 当前边界

- 首次导入的是调用方完整有序历史的 JSON 表示，并把文本 system 作为 CLI 系统指令；不是原生 Messages 字节直通，不迁移模型隐藏状态或内部缓存。
- 原生工具按 MCP 名称映射，工具调用及结果回到原前端。调用方扩展结果块（如 `tool_reference`）以 JSON 文本完整交给内部 CLI，不伪称其为 CLI 原生扩展协议。
- 首版对直接图片、文档、音视频历史显式报 `unsupported_native_content`，不会把 base64 当文本后声称视觉成功。系统指令须为文本。
- 原生工具轮被暂停时，不能重启网关来保住那个子进程；升级应在当前请求结束后进行。未经服务端终态证明的切换保持未验证。
- 客户端按原池别名显示模型，不能把别名当 served-model 证明。响应 `x-gateway-provider`、`x-gateway-model` 与服务日志的 `native_bridge_selected` 用于核对实际路径；实际模型只取原生事件，未返回则未知。

## `/btw` 与只读侧问

侧问可以复制主会话的历史，但不能消费主会话的待处理调用。客户端没有工具访问（工具目录为空或 `tool_choice: none`），历史中的最后一组工具调用和结果完整配对，且最后新增了独立用户问题时（独立 user 消息，或与历史 tool_result 合并在同一 user content 中的顶层 text；工具结果内部的文字不算新问题），网关将其作为新的只读推理执行，而不是主任务的工具续接。主会话正在推理或等待工具，都不影响这个隔离；侧问成功、取消或失败也不能清空主会话的 pending、唤醒原 MCP 调用或释放主会话锁。

仅有 `tool_result`、没有新问题时，优先续接唯一匹配的原活动会话。完整配对的外部已完成历史若被同一 owner 下的无关活动任务阻断，可进入关闭工具的文本恢复；它不能占用或删除那个活动任务。丢失的原生调用也只能按上述完整历史恢复规则完成文本，不能借只读模式重跑工具。活动 ID 冲突、不完整结果、强制工具选择及无效桥接 ID 仍拒绝。侧问历史和主任务均保留原始顺序，不删除已执行工具，不重放业务工具。

连续 assistant 文本与工具条目先按原顺序组装为同一逻辑回合，再检查调用/结果配对；连续纯工具结果也可合并，但不跨越独立用户问题或系统消息边界。Orchestra 原生 Messages 入口直接消费 CliWeave 的同一组装函数，不依赖插件独立 HTTP 服务。

## 故障定位与升级

- 官方 CLI 的结构化错误保留类别：额度/限速为 `429 rate_limit`，认证为 `401 authentication_failed`，权限为 `403 permission_denied`，账单为 `402 billing_error`，过载为 `529 overloaded`；未知协议或内部错误才按 `502` 处理。日志 `native_bridge_failed` 带 request ID、target、code，以及白名单过滤后的 `diagnostic_stage` 和 `exception_type`，不记录账号正文、原始异常或凭据。原生成功 result 之后仍须排空输出并确认退出码为零；退出受会话超时约束，超时报告 `native_exit_timeout`，不伪造成功或重放。分类不扩大顺流条件，已输出内容或工具后仍不自动重放。
- HTTP 后继已开始流式输出后失败，保留上游的 SSE `error`；上游没有错误帧时补一个明确失败帧。不抛成无说明的 ASGI 断流，不添加成功终态，不再次提交请求。即使已经宣布 `tool_use`，后续失败仍须撤销本轮失效的待续接状态；若前端已进入下一轮，旧流只能清理自己的资源，不能释放下一轮的锁或删除其 pending。
- Anthropic HTTP 透明流只有明确的 `message_stop` 或非空字符串 `stop_reason` 才可确认完成；仅心跳、半截正文或无效停止原因后的干净 EOF 都按失败处理，不记为成功，已开始转发后不重新请求。没有任何 SSE 事件的纯空流保留原有发头前有界错误处理。合法原始字节和没有末尾空行的终态保持透传。
- 无效或非有限原生用量读数按未知处理，不把它变成实测零，也不让计数转换异常打断有效回复。
- `invalid_tool_result` 仍可能代表结果集合不完整、活动 ID 冲突或不符合恢复契约。拒绝日志记录原因、ID 家族及数量、工具数量和选择类型，不记录原始 ID、owner、问题、结果或凭据。这些情况不以重启原任务来“恢复”。升级前须确认没有正在等待前端结果的原生子进程；代码回退使用保留的上一版安装包，仅重启本实例，不改账号、权限或模型池。

## 针对性验证

```bash
python -m pytest -o addopts= -q tests/test_claude_bridge.py tests/test_claude_tool_relay.py tests/test_native_messages.py
python -m pytest -o addopts= -q tests/test_native_continuation_recovery.py tests/test_native_concurrency.py tests/test_request_disconnect.py
python -m pytest -o addopts= -q tests/test_native_usage_validation.py tests/test_stream_response_close.py tests/test_invalid_native_usage.py
python -m pytest -o addopts= -q tests/test_config_safety_boundaries.py tests/test_transient_payg_safety.py tests/test_payg_limits.py
```

合成测试覆盖流式文字、同一前端工具往返、完整历史传给 HTTP 后继、首位明确限流、冷却、权限/认证/半途失败不重放，以及断连清理。合成 CLI 不证明真实订阅或所有前端功能；真实验收还须使用已登录的原生 CLI，通过实际 HTTP/SSE 入口完成工具往返，并分别标注真实模型与受控故障注入证据。

## 参考与选择

复用现有 `NativeMessages` 的工具续接、会话互斥及 HTTP 路由；保留未修改的官方 CLI。采用官方 [程序化 CLI 流](https://code.claude.com/docs/en/headless) 与 [MCP](https://modelcontextprotocol.io/specification/2025-06-18/basic) 的 stdio/Unix socket 中继，不引入另一套 OAuth 或完整 Agent SDK 依赖。

[Claude Code 模型配置](https://code.claude.com/docs/en/model-config) 明确 `fallbackModel` 不处理 billing/rate-limit，所以不能用它替代本池。研究还定位了 [MendCode 的事件适配](https://github.com/MendCode/MendCode/blob/19f33d8c4f7569b423076b2133c10318e9664a60/packages/engine-claude/src/protocol.ts)；仅作为事件形状参考链接，未复制源码。未采用会跳过权限的第三方包装器。
