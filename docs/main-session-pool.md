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
5. 当前 CC 执行自己的权限流程和工具，把 `tool_result` 发回。网关按会话及完整待处理 ID 集合唯一匹配并唤醒原来的 MCP 调用。续接身份优先使用显式会话头或 `metadata.user_id`，缺失时使用首条用户消息。HTTP 后继可以更新工具目录。Claude 的活动 `ToolSearch` 返回 `tool_reference` 时，网关允许添加这些引用的客户端工具，并让同一个 Claude 目标从已完成的调用及结果继续推理。原有工具定义保持一致，无关变更返回 `tool_catalog_changed`。工具执行仍由前端审批。
6. 原生 CLI 的有效成功终态与退出码共同决定完成；HTTP 200、进程启动或文本本身不算成功。取消、断连、超时和服务关闭回收本次自有进程组、待处理调用和临时目录。

只允许中继工具不等于批准业务工具：内部 MCP 回调不执行文件、Shell 或网络业务操作；真正授权仍在当前 CC。原生拒绝不能通过换目标绕过。

## 额度顺流与不重放

**断流后恢复**：已输出的回合不重放。HTTP 后继熔断冷却到期后，新的 `/v1/messages` 请求可以由 Router 选作唯一半开探针；在途探针不重复发，成功后恢复正常准入。`/admin/sub-admission` 仍不允许用完整 CLI 任务探测。若返回 `503 no_target_available`，用 `x-gateway-request-id` 查服务日志 `native_pool_unavailable` 的逐目标拒绝原因；多条流同秒中断时，先检查共用上游的服务日志和 checkpoint。可用 `python -m pytest tests/test_native_stickiness.py -k interrupted` 离线复现。

参考 [LiteLLM 的流内失败处理](https://github.com/BerriAI/litellm/pull/38606)和[冷却策略](https://docs.litellm.ai/docs/router/learn/reliability)。仅对照失败边界，不移植其重试逻辑或引入混合许可依赖；复用本仓 MIT Router 的只读准入与单探针机制。

官方 CLI 明确返回限流或额度拒绝，且当前模型回合尚未交出文字或工具时，网关冷却该目标并继续 canonical 池。调用方已执行的工具及结果作为历史交给后继。已有 CC 从 HTTP 后端接入时，也可导入完整配对的外部工具历史。缺少重置时间时冷却 60 秒。连续 HTTP 后继沿用有序路由、用量和付费门禁。

**后继按会话粘滞，不自动回切首位。** 一档明确限流后，同一入口 alias × 会话落到健康二档，后续用户回合、工具轮结束、首位冷却到期或额度恢复都不触发回切。新会话仍按 canonical 顺序选路；当前绑定失效、目标被移除或被额度/停用等准入拒绝时才重新选择。原生执行进程的回收不清空路由绑定；绑定沿用网关既有内存存储与 6 小时 TTL，不承诺跨服务重启保留。HTTP-only 池的旧恢复调度和 PAYG 回 Plan 的费用保护不变。

原生入口和 HTTP 后继复用同一个会话身份及 affinity store；缺少显式会话身份时，以首条用户消息派生，不把可变 system/tools 纳入该入口的身份。工具续接仍须唯一匹配活动执行的完整待处理 ID 集合，不能用路由粘滞替代执行互斥或工具归属。

普通工具结果按会话及完整 ID 集合交回唯一的活动进程。若之前的执行已退出，客户端可在原会话发送「继续」，无需清空历史。最后一批 Claude 调用与结果完整配对，且没有任何执行正在等待或处理这些 ID 时，网关可以从结果恢复一轮纯文本回复。同一客户端其他任务不阻塞恢复。连续 assistant 片段按同一轮核对；并行结果可以乱序、分条，也可以附带新问题和 hook 消息。仅校验时拼接，不重排原始历史。

同一会话另有任务时，完整的外部 HTTP 工具历史也只能只读恢复；没有并发任务的正常外部导入仍沿用原契约。重复或缺失 ID、混用无效的桥 ID、部分占用、并发重复提交均拒绝。恢复回合关闭工具，不接受强制调用；Claude 明确限流时，仅允许已配置、通过准入的 Plan HTTP 目标完成文本回复。下一条正常用户消息恢复工具选择。旧工具结果里的图片以文字占位，原图留在前端。

在途占用覆盖请求开始到返回或流关闭，包括没有原生进程的 Plan 恢复。它不是跨重启的永久去重记录。`native_tool_result_rejected` 日志按请求 ID 区分 `pending_conflict`、`inflight_result`、`incomplete_history` 等原因，不记录工具 ID 和正文。若仍有冲突，先让持有调用的原任务结束，不要重新执行已有副作用的工具。

认证失败、权限拒绝、超时、协议损坏、未知启动状态，以及已交出文字或工具后的错误，不跨目标重放。错误保留为 HTTP 错误或 SSE error，不补成功终态。

## 当前边界

- 首次导入的是调用方完整有序历史的 JSON 表示，并把文本 system 作为 CLI 系统指令；不是原生 Messages 字节直通，不迁移模型隐藏状态或内部缓存。
- 原生工具按 MCP 名称映射，工具调用及结果回到原前端。调用方扩展结果块（如 `tool_reference`）以 JSON 文本完整交给内部 CLI，不伪称其为 CLI 原生扩展协议。
- 首版对直接图片、文档、音视频历史显式报 `unsupported_native_content`，不会把 base64 当文本后声称视觉成功。系统指令须为文本。
- 原生工具轮被暂停时，不能重启网关来保住那个子进程；升级应在当前请求结束后进行。未经服务端终态证明的切换保持未验证。
- 客户端按原池别名显示模型，不能把别名当 served-model 证明。响应 `x-gateway-provider`、`x-gateway-model` 与服务日志的 `native_bridge_selected` 用于核对实际路径；实际模型只取原生事件，未返回则未知。

## `/btw` 与只读侧问

侧问可以复制主会话的历史，但不能消费主会话的待处理调用。客户端没有工具访问（工具目录为空或 `tool_choice: none`），历史中的最后一组工具调用和结果完整配对，且最后新增了一条独立用户问题时，网关将其作为新的只读推理执行，而不是主任务的工具续接。问题既可单独成条，也可与历史 `tool_result` 合并在同一条用户消息的顶层文本块中。

官方 CLI 2.1.346 的 `/btw` 会保留工具目录、省略 `tool_choice`，并在最后用户消息中插入以 `This is a side question from the user.` 开头、声明 `You have NO tools available` 的原生 `system-reminder`。网关识别此顶层侧问格式后，向独立后端传入空工具目录和 `tool_choice: none`，不原地修改调用方消息与目录；即使历史中尚无工具结果，也保持只读。识别时跳过 hooks 尾随的 `system` 消息，但传给后端的完整消息顺序不变。工具输出内部或旧消息中的同名文本不作侧问信号，普通工具续接中的追加文本仍交回主会话。

主会话正在推理或等待工具，都不影响这个隔离；侧问成功、取消或失败也不能清空主会话的 pending、唤醒原 MCP 调用或释放主会话锁。

仅有 `tool_result`、没有新问题的请求仍必须匹配原活动会话；丢失的原生调用不能借只读模式重启。侧问历史和主任务均保留原始顺序，不删除已执行工具，不重放业务工具。

主会话交回工具结果后，若原生通道明确限流，HTTP 后继接管已匹配的调用。若路由返回 `503 no_provider_available` 且确认未向任何 HTTP 上游发出请求，网关在原有空闲超时内保留续接 ID。客户端可用同一会话和完整结果集合重试；即使 `/btw` 仍在运行，也不会把临时无渠道误报为 `400 invalid_tool_result`。网关不主动重试。已发送、发送状态不明、权限拒绝或搜索完成后下一段失败，都不保留这次重试资格。用 `python -m pytest tests/test_btw_isolation.py -k main_retry` 复现。

配对依据是 [Anthropic 并行工具协议](https://platform.claude.com/docs/en/agents-and-tools/tool-use/parallel-tool-use) 的调用 ID；[并行结果顺序问题](https://github.com/anthropics/claude-code/issues/21906) 不能解释同一请求在 503 后变为 400。这里复用现有会话锁和超时，不引入第三方代码或重排历史。

## 自动压缩

官方 CLI 2.1.346 的自动压缩也会保留工具目录与 `auto`，并将以 `Your task is to create a detailed summary` 开头的摘要指令追加到最后用户消息，可能与已执行的 `tool_result` 合并；本机 PreCompact hook 还会追加固定的纯文本提醒。网关将当前顶层摘要请求作为独立只读历史快照，禁用业务工具，不消费、清空或移除主会话。工具 ID 仍须与最近 assistant 的调用完整配对；旧历史或工具输出内部出现摘要文字不能放宽续接校验。没有工具结果的摘要同样禁用工具。

可运行 `python scripts/verify_compaction.py` 复现：脚本启动独立 loopback 实例，官方前端读取生成的 fixture 后，用合成用量触发真实自动压缩，验证摘要完成、继续回答及主进程/pending 保持不变。所有模型回复与用量均为合成，不证明真实模型用量或额度；不修改持久设置，不连接真实模型。失败日志保留在打印的私有目录，不能把摘要请求返回 HTTP 200 当作压缩验收。

## 故障定位与升级

- ToolSearch 引用的目录新增会在同一目标上从已完成结果继续；重建 CLI 的 I/O、内容格式或超时异常返回 `502 native_continuation_failed`，清理新旧会话，不重放工具、不换目标。取消仍保持取消语义。
- 代码发布使用新的包版本，不覆盖同版本 wheel 后只凭安装器的“已安装”判定更新成功。先在隔离环境验证发布 wheel，再升级已有工具环境；`orchestra deploy --restart` 仍须通过活动会话检查。失败时保留原包用于代码回退，不覆盖账号、配置或账本。
- 官方 CLI 的结构化错误保留类别：额度/限速为 `429 rate_limit`，认证为 `401 authentication_failed`，权限为 `403 permission_denied`，账单为 `402 billing_error`，过载为 `529 overloaded`；未知协议或内部错误才按 `502` 处理。日志 `native_bridge_failed` 带 request ID、target 和 code，不记录账号正文或凭据。分类不扩大顺流条件，已输出内容或工具后仍不自动重放。
- HTTP 后继已开始流式输出后失败，保留上游的 SSE `error`；上游没有错误帧时补一个明确失败帧。不抛成无说明的 ASGI 断流，不添加成功终态，不再次提交请求。同协议直通和跨协议翻译共用真实协议终态检查：Anthropic 的 `message_stop` 或 OpenAI 的 `[DONE]`。内容层的 `stop_reason` / `finish_reason` 不替代传输终态，其他协议的终帧也不能证明本协议完成。缺失终态的干净 EOF 仍按失败记录；保留已转发字节、结算已观测用量，但不记成功、不跨目标重放。
- 请求级错误以 `gateway_request_failed` 记录网关生成的 request ID、协议、状态码和机器错误码，可与响应 `x-gateway-request-id` 对账。日志不记录提示词、工具结果、凭据或错误正文；不合法的错误码只记 `unclassified_error`，不能注入日志行。
- 直通和跨协议用量只接受非负整数（含合法整数字符串）；负数、布尔值、小数、非有限数及缓存量大于输入总量均按未知处理，不钳制成实测零，也不让计数转换异常打断有效回复。账本保留原有未知用量的估算结算，不因解析失败重放生成。
- HTTP 后继只有收到 `message_stop` 才登记可续接的工具轮。工具 ID 缺失、重复、工具轮为空或后继越权使用工具时，非流式返回 `502 invalid_http_tool_turn`，流式返回错误帧，不保留伪会话。半开探针请求取消时仅释放自己的名额，不把取消当成成功，不影响新探针。
- `invalid_tool_result` 仍可能代表结果集合不完整、外来 ID、会话已过期或原生进程因升级丢失。这些情况不以重启原任务来“恢复”。升级前须确认没有正在等待前端结果的原生子进程；代码回退使用保留的上一版安装包，仅重启本实例，不改账号、权限或模型池。

参考 [Anthropic SDK 的工具归属](https://github.com/anthropics/anthropic-sdk-python/blob/d2f6543e/src/anthropic/lib/tools/_beta_session_runner.py)与 [LiteLLM 的断连清理](https://github.com/BerriAI/litellm/pull/58570)。前者的部分提交契约不适用于本入口，后者的代理层不是本项目的运行依赖；仅对照行为，复用本仓 MIT 会话匹配、流关闭回调和熔断器，不移植第三方代码。

## 针对性验证

```bash
python -m pytest -o addopts= -q tests/test_claude_bridge.py tests/test_claude_tool_relay.py tests/test_native_messages.py
python -m pytest -o addopts= -q tests/test_claude_tool_search_continuation.py tests/test_claude_tool_recovery.py tests/test_native_stickiness.py
python -m pytest -o addopts= -q tests/test_native_continuation_recovery.py tests/test_native_concurrency.py tests/test_request_disconnect.py
python -m pytest -o addopts= -q tests/test_btw_isolation.py tests/test_compaction_isolation.py tests/test_native_only_config.py
python -m pytest -o addopts= -q tests/test_concurrent_history.py tests/test_native_stream_ownership.py tests/test_router.py
python -m pytest -o addopts= -q tests/test_stream_terminal.py tests/test_gateway_translation.py tests/test_request_error_diagnostics.py
python -m pytest -o addopts= -q tests/test_stream_integrity.py tests/test_request_disconnect.py tests/test_stream_response_close.py
python -m pytest -o addopts= -q tests/test_invalid_ir_usage.py tests/test_invalid_native_usage.py tests/test_token_count_validation.py
python scripts/verify_btw.py
python -m pytest -o addopts= -q tests/test_native_usage_validation.py tests/test_stream_response_close.py tests/test_invalid_native_usage.py
python -m pytest -o addopts= -q tests/test_config_safety_boundaries.py tests/test_transient_payg_safety.py tests/test_payg_limits.py
```

合成测试覆盖流式文字、同一前端工具往返、完整历史传给 HTTP 后继、首位明确限流、冷却、权限/认证/半途失败不重放，以及断连清理。合成 CLI 不证明真实订阅或所有前端功能；真实验收还须使用已登录的原生 CLI，通过实际 HTTP/SSE 入口完成工具往返，并分别标注真实模型与受控故障注入证据。

## 参考与选择

压缩场景参考 [Claude Code 的工具配对问题 #14416](https://github.com/anthropics/claude-code/issues/14416) 与 [官方自动压缩 cookbook](https://github.com/anthropics/claude-cookbooks/blob/main/tool_use/automatic-context-compaction.ipynb)。前者是上游配对缺陷记录，后者是 SDK 的压缩流程示例，都不能替代本入口区分历史快照和执行续接；直接复用本仓 MIT 的只读快照隔离，不复制外部源码或增加 SDK/压缩框架依赖。实际请求形状由未修改的官方 CLI 对本机合成后端验证，不通过删除工具结果或重放任务修复。

2026-12-14 生命周期检修参考 [LiteLLM 首包断线监听](https://github.com/BerriAI/litellm/blob/main/litellm/proxy/common_request_processing.py) 与[断线释放上游的修复](https://github.com/BerriAI/litellm/pull/30245)：采用“实际断线与监视器失败分开”的行为原则，直接修复本仓既有 helper，不复制外部源码或引入代理依赖。协议终态复用本仓直通路径已验证的判定，消除翻译路径的另一个完成口径。用量校验优先复用本仓原生计数校验原则并统一整数解析；补充公开代码检索时 Exa 免费接口返回限流，未绕过限制、购买额度或将检索失败描述为无可用组件。

跨回合后继粘滞调研了 [LiteLLM 的 session repinning](https://github.com/BerriAI/litellm/blob/main/litellm/router.py) 与[失败 pin 重试修复](https://github.com/BerriAI/litellm/pull/48134)。其 deployment pin 与冷却分离的思路匹配本问题，但引入另一套路由器不能解决现有原生入口跳过 affinity 的缺陷，且该项目含不同许可范围，不能把全仓当作统一 MIT 源码复制。本修复不引入其依赖或源码，直接复用本仓 MIT 的 `AffinityStore`、稳定会话身份和 HTTP 准入；不增加第二套会话 pin。回退使用上一版本代码，费用/权限门禁不变。

侧问格式参考公开的 [Claude Code 侧问说明](https://github.com/anthropics/claude-code/issues/114856) 与 [Agents-Anywhere 的 side_question 接入](https://github.com/anywhere-labs/Agents-Anywhere/pull/916)，并通过未修改的官方 CLI 2.1.346 连接本机合成上游实测确认。复用现有会话隔离，不引入另一套并发框架或复制第三方实现；后者的新进程适配面向其连接器，不能代替本入口对 Messages 请求的分类。

复用现有 `NativeMessages` 的工具续接、会话互斥及 HTTP 路由；保留未修改的官方 CLI。采用官方 [程序化 CLI 流](https://code.claude.com/docs/en/headless) 与 [MCP](https://modelcontextprotocol.io/specification/2025-06-18/basic) 的 stdio/Unix socket 中继，不引入另一套 OAuth 或完整 Agent SDK 依赖。

[Claude Code 模型配置](https://code.claude.com/docs/en/model-config) 明确 `fallbackModel` 不处理 billing/rate-limit，所以不能用它替代本池。研究还定位了 [MendCode 的事件适配](https://github.com/MendCode/MendCode/blob/19f33d8c4f7569b423076b2133c10318e9664a60/packages/engine-claude/src/protocol.ts)；仅作为事件形状参考链接，未复制源码。未采用会跳过权限的第三方包装器。
