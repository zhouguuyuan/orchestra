# 原生 Web Search：能力检查与故障处理

## 保护什么

Claude Code 的 `WebSearch` 不是普通名为 `web_search` 的本地函数。2026-11-10 检查已安装的 2.1.322 客户端，发现它向推理 API 声明 `web_search_20250305` 服务端工具，并要求服务端执行搜索；新版 Anthropic API 还有 `web_search_20260209`。

普通 `tool_calling` 不等于服务端原生搜索。把这类请求发送给不提供该能力的兼容上游，不能靠改模型别名使搜索成立。官方页面本轮还列出 `web_search_20260318`（为 agentic 工作流增加响应包含控制）；检查按 typed `web_search_*` 类型处理，不把支持范围写死在两个日期版本。

## 已接通的客户端搜索（2026-11-10）

用户级 `web-search` MCP 已通过官方 CLI 注册，使用官方 Exa 匿名接口，只暴露 `web_search_exa`，无需 API key、不改模型池或生产服务。主会话从真实用户配置消费接口，用用户原始 Qlib 查询实际得到 HTTP200、isError=false 和3条来源链接；证据：`staging/results/web-search-client-z4ki8m98/summary.json`。

这补齐的是**客户端真实搜索能力**，不是把下面的400诊断伪装成搜索成功，也不是修补闭源原生 WebSearch。通用规则要求兼容模型入口优先直接使用已配置的搜索 MCP，而非在真实拒绝后切换工具重试。旧会话需要通过 `/mcp` 连接新服务器或使用 fresh 会话；当前会话工具注册表尚未加载该工具，不能声称已热切换。

搜索 MCP 的安装与回退由用户实际配置负责，不随本源码仓接管。下文“缺少搜索服务凭据”的外部边界仅适用于需要 key 的服务，不表示所有网页搜索都需要 key。历史客户端测试结果不等于新安装已接通；推理超时、权限拒绝或未取得模型终态时应保留未知/失败状态。

## 原生完整池搜索桥接（2026-12-04）

截图中的 `400 工具目录须包含唯一名称与input_schema` 来自 `native_messages.py`：它把不带 schema 的服务端工具当成普通函数校验。本轮修复区分两类工具，并在网关内部使用已注册的 Exa MCP 执行 basic 搜索；不修改 Claude Code 二进制，不声称 Hydrogen 自身提供 Anthropic 原生搜索。

调用入口仍是 Claude Code 的 **WebSearch**。合法链路为：typed 声明 → SeatMux 内部搜索调用 → 网关 Exa MCP → 同一模型完成回答 → CLI 消费 `server_tool_use` / `web_search_tool_result` 和真实来源 URL。直接调用 Exa 成功不能替代此闭环验收。

支持边界：
- 当前完整池的 SeatMux 路径支持 `web_search_20250305`、`max_uses`（1–100，未提供时 5）、`allowed_domains` 或 `blocked_domains`（不可同时设置；匹配子域及可选路径）、`allowed_callers: ["direct"]` 和传输 `cache_control`。
- 域名约束先写入检索目标，再对真实来源执行确定性结果过滤；不能保证所有允许域名都有搜索命中，过滤后可以为空。
- `user_location`、动态过滤版本、code execution 和未知参数明确返回 `unsupported_server_tool`，不静默忽略。
- HTTP 后继同样支持 basic 搜索桥接：网关把 typed 声明适配为普通函数，执行已有 Exa MCP，再返回 `server_tool_use` / `web_search_tool_result`。搜索结果交给实际选中的 HTTP 模型完成回答，不跳回原生首选，也不重放已完成的工具。JSON 和 SSE 都保留真实来源；普通客户端工具仍交由原客户端执行。
- 2026-12-14 修复：此前 HTTP 后继分支直接拒绝所有 basic 搜索，导致会话顺流后 WebSearch 返回“当前 HTTP 后继未提供服务端搜索桥接”。现在 HTTP 路径复用既有搜索执行器；历史搜索块转为上下文，不重复执行搜索。此处描述实现契约，不代替生产客户端验收。
- 无需新增搜索 key；端点从 `~/.claude.json` 中已有 `web-search` HTTP MCP 读取，只发送 query/检索目标，不发送模型认证头或会话历史。本机通过既有代理出网。
- MCP 契约、网络、限流、响应格式错误记录为搜索失败，结果块标为 `unavailable`；超出次数为 `max_uses_exceeded`。不会编造加密内容或加密 citation；真实来源以标题、URL 和文本回答返回。

本轮实测：已安装 CLI 2.1.336 经隔离实例调用原生 WebSearch，命中 `canonical-native:hydrogen4`，收到五条公开来源；`exit_code=0`、`subtype=success`、无权限拒绝且实际客户端收到来源。证据：`tmp/websearch-fix-20261204-2216/native-search-real-2.json`。首次验收器遗漏 SSE 的失败证据保留在同目录 `native-search-real.json` / `.log`，没有改写成通过。该隔离证据本身不是可用于晋升的配置/代码绑定证据。

上线结果：用户批准后，`accept-20261204-223247.txt` 与 `verify-20261204-223624.txt` 均为 PASS，已通过 `promote --native-messages` 同配置晋升，仅重启网关。生产网关 `http://127.0.0.1:8000` 的真实 CLI WebSearch 也已通过，返回五条来源，`client_received_sources=true`、无流内错误、无权限拒绝；证据为 `tmp/websearch-fix-20261204-2216/native-search-production.json`。CPA 两个进程 PID 与发布前相同，生产配置与候选保持逐字一致。

复现与使用（测试环境需安装现有 native 插件）：
```bash
python -m pytest tests/test_http_server_search.py tests/test_server_search_bridge.py tests/test_server_search_capability.py
python -m pytest tests/test_native_messages.py tests/test_native_stickiness.py
# 按既有安装渠道升级包后，仅重启所选实例；活动会话存在时必须保留保护：
orchestra doctor
orchestra deploy --restart
```

当前部署及回退使用[本机统一入口](local-entry.md)，上文 staging 证据只表示历史验收，不是当前发布入口。针对性测试不等于生产真实搜索验收；需确认原生 CLI WebSearch 实际消费来源，且没有流内错误或权限拒绝。回退仅恢复本任务代码的旧安装包，不回退其他会话修改、不删除失败证据；只回退配置不能回退搜索实现。

## HTTP 网关契约（不使用上述原生桥接的路径）

- typed `web_search_*` 请求需要目标模型显式声明 `web_search` capability，继续受原有协议和其他能力约束。
- 当前请求别名没有任何声明该能力的候选时，发送上游前返回 HTTP 400、`unsupported_server_tool`，错误消息给出下一步。
- 普通自定义函数只叫 `web_search`、但没有原生 typed tool 类型时，不受此检查影响。
- 不更换模型池，不自动启用付费渠道，不为了兼容而删除安全策略，不把真实 `refusal` 改成成功或自动重试。
- **不能只补一个 capability 标签来消除报错。** 声明必须来自真实上游支持和实际返回搜索结果的证据；标签自身不能生产结果。

## 一步复现（不耗模型额度）

```bash
.venv/bin/python -m pytest tests/test_server_search_capability.py
```

测试使用临时配置和假上游，分别检查拒绝时上游调用为零、普通同名函数不误判，以及候选选择不能落到缺能力的模型。它验证路由契约，不宣称真实互联网搜索已可用。

## 出错后 AI 做什么

| 读数 | 下一步 |
|---|---|
| HTTP 400 `unsupported_server_tool` | 查该别名真实上游是否提供原生搜索；有支持证据才通过既有配置/验收路径声明能力。没有则接入客户端受支持的搜索服务，先确认已有凭据与用户费用边界。不要擅自升级角色或模型。 |
| CLI 显示 `can't help with this ... legal/aup` | 保留 message ID 和上游 `stop_reason` / `stop_details`。已安装 CLI 对 `refusal` 使用此文案；单靠文案不能判断用户请求违规，也不能证明只是兼容问题。不要绕过真实拒绝。 |
| 缺少搜索服务凭据 | 这是外部输入边界。由 AI 准备接线与验证，凭据授权留给用户，不要求用户填写任务表、签名或搬运哈希。不要把未恢复搜索结果报告为已恢复。 |

2026-11-10 本轮观察：当前生产配置没有任何声明 `web_search` 的模型，当前会话环境也没有 `BRAVE_API_KEY`、`EXA_API_KEY`、`TAVILY_API_KEY`；这个环境读数不表示用户在其他位置一定没有凭据。未修改生产配置或全局 settings。

## 来源与回退

- Anthropic 官方服务端搜索文档：<https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool>
- 2026-12-14 有界复用调研：参考 [官方 Python SDK 的服务端工具协议](https://github.com/anthropics/anthropic-sdk-python)（当前 Apache-2.0，早期贡献保留 MIT），仅核对 `server_tool_use` / `web_search_tool_result` 的语义，没有复制源码或新增 SDK 依赖。选择复用本仓 `search_web`、codec 和网关路由；不引入整套代理框架，因为不能替代现有会话、费用与原生权限边界。
- 本机已安装 CLI 2.1.322 的只读代码证据：实际搜索声明 `web_search_20250305`，调用源为 `web_search_tool`；拒绝文案生成函数只在 `stop_reason == refusal` 时进入。未修改 CLI 二进制。

回退仅撤销本次网关 capability 检查及对应测试；不得伪造搜索结果、改写真实拒绝、删除原始错误证据或悄悄改变费用/角色边界。
