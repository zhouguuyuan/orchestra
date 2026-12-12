# Gemini CLI 与原生接线矩阵

Orchestra 0.1.5 增加独立 Gemini CLI Harness：原生 Super、免配置单次任务、canonical 目标/Sub 池、候选目录和控制台。它不是 SeatMux/agy 的别名，不使用后者的账号，也不借此重放此前被拒绝的 Codex Sub 开发任务。

## 直接使用

先独立安装可信的官方 Gemini CLI，确保 `gemini` 在启动 Orchestra 的进程 PATH 中；按客户端自己的流程选择认证和可用模型。Orchestra 不自动安装客户端或登录，不读取/复制其认证文件，也不重建 OAuth。

```bash
orchestra targets
orchestra super --channel gemini-native --cwd /path/to/project
orchestra super --channel gemini-native --cwd /path/to/project --print --prompt '解释测试入口，不修改文件'
orchestra task --channel gemini-native --cwd /path/to/project --plan
orchestra task --channel gemini-native --cwd /path/to/project <<'TASK'
在当前原生权限范围内解释项目；遇到拒绝时停止，不换工具绕过。
TASK
```

未指定模型时保留原生默认；指定时 `--model` 是模型标识，而非目标 ID。Super 使用 `--prompt-interactive` 交接交互初始消息，使用 `--output-format json` 交接无头输出；显式 `--resume SESSION_ID` 或 `latest` 交给原生客户端，不自动迁移会话。任务正文通过 stdin，不进入无头任务的 argv。

原生连接可能是 OAuth、API 或组织配置；Orchestra 不从安装/配置推断认证类型、实际模型或账号。没有新增 Gemini 的 `--login`/浏览器 OAuth API，尝试该参数会明确拒绝，用户应在原生 CLI 登录界面完成认证。环境、权限、hooks、managed policies 和嵌套保护原样保留，不追加 `--yolo`、`--approval-mode`、忽略配置或权限绕过参数。Gemini 的会话历史沿用客户端行为，本适配不冒称已关闭其持久化。

## canonical 目标与候选

`config/providers.gemini.example.yaml` 展示纯原生配置，无 HTTP provider；先替换占位模型，再运行：

```bash
orchestra targets --config config/providers.gemini.example.yaml
orchestra super --config config/providers.gemini.example.yaml --target gemini-local --cwd /path/to/project
orchestra sub --config config/providers.gemini.example.yaml --model gemini-local --cwd /path/to/project
```

目标仍是五字段：`agent=gemini_cli`、`gateway=gemini-native`、`model=用户明确选择的模型`、`account={mode: configured, ref: gemini-cli}`、`provider=null`。不接受用 Gemini CLI 绑定 HTTP provider，也不将它伪装成 Messages/Responses 代理。纯原生配置不需要启动 Gateway。

Gemini 目标具有 `native_session/native_task`，可进入 Super 和 Sub 池。无头进程沿用现有执行生命周期，超时/中断只回收本次自有进程组。同一宿主的 Gemini 连接目前只声明 `headless_cli`，不虚构宿主 Agent/teammate 能力。未发现 `gemini` 时，在任务启动前记录 `cli_unavailable`，完整池可考虑合法后继；开始后的错误、未知状态、权限拒绝和警告不重放。

控制台“沿用原生配置”可登记 Claude Code、Codex 或 Gemini CLI 的候选，统一使用 CAS revision 和既有 producer。Gemini 可选入 Sub，Codex 仍仅可选入 Super。运行中目录与候选分开，保存不发布；发现客户端不代表认证、配额或模型已验证。启动入口从 `/v1/execution-targets` 发现 Gemini，未安装时禁用对应入口并说明原因。

## JSON 终态与用量

非 TTY stdin 触发 Gemini 原生无头模式，最终 stdout 必须是单个 JSON 对象。成功要求：原生退出 0、非空字符串 `response`、没有 `error`、没有原生警告、没有报告工具拒绝或失败、且不存在遗留自有进程。

- `stats.tools.totalDecisions.reject > 0` 是实际原生拒绝记录，返回 `permission_denied`；`totalFail > 0`、`warnings` 非空均保守视为未确认成功。即使客户端响应写“成功”，也不覆盖这些事实。
- 无效 JSON、非法计数类型/负值、错误终态、非零退出和遗留进程都保留失败，不跨模型或渠道重放。
- 原生 `stats`、`warnings`、`error` 保留为 `native_stats/native_warnings/native_error`。`stats.models` 存在时按原形返回 `usage={models: ...}`，格式标记 `usage_format=gemini_session_metrics`；缺失保持 null，不合成零或账单，不从模型统计键推断实际服务模型。
- 缺失拒绝统计时 `permission_denials=null`，不是“已证明没有拒绝”。`served_model/selected_account` 保持未知。`task_completion_verified=false`，业务产物仍由调用者验收。

## 支持范围，不等同于全部实现

| 接线 | Super | 独立任务 / canonical Sub | 认证与实际验证边界 |
| --- | --- | --- | --- |
| Claude 原生 / 官方 | 已接通 | 已接通 | 原生权限；官方认证由客户端确认 |
| Claude 经现有 API/CPA | 已接通 | canonical Sub 已接通 | 不改变生产路由或费用政策 |
| Codex 原生 / 官方 / Responses 网关 | 已接通 | 仍阻塞 | 用户明确保留 Codex Sub 权限拒绝，不补写解析器 |
| Gemini CLI 原生 | 本轮接通 | 本轮接通 | 不伪造独立浏览器认证；真实 CLI/模型尚未实测 |
| SeatMux / agy | 外部客户端所有 | 既有 ACP 入口 | 只声明已接通 agy 后端，不宣传任意 ACP 执行器 |
| 宿主 Agent / teammate | 宿主提供 | 仅派工声明 | `executed=false`，没有宿主调用证据就不称已执行 |

任意 Harness/任意 ACP、Gemini 浏览器认证、Responses 持久化或 WebSocket 不在本适配中实现。新增 Harness 不代表这些能力已完成，也不代表真实账号资格、生产切换或上游推理已验收。

## 可选平台原生模式

发行部署描述新增可选 `[runtime.native]`，声明 `orchestra.cli task --channel {channel} --cwd {cwd} --timeout {timeout}` 与无配置 `targets` 发现；原 `[runtime]` 的 managed Sub 接线不变。平台可选择只安装执行器而不启动服务，独立原生任务不读取 Gateway config/url。

**平台声明暂时只开放 `claude-native/claude-official`。** Gemini 不在其白名单中；不能仅因 `execution-targets.v1` 未变，就声称旧平台端到端支持 Gemini。managed 模式的 `--model` 是 target ID，native 模式的 `--model` 是可选原生模型；消费者必须明确区分，并验证本次参数及默认值。平台升级、索引选择和用户实例升级继续由平台既有流程负责，不自动部署或改已有实例。

## 研究与验证

2026-12-12 外部搜索服务触发额度上限后未换账号/服务重试；直接查阅了已知官方地址：

- [官方无头模式](https://geminicli.com/docs/cli/headless/)
- [CLI 参数定义](https://github.com/google-gemini/gemini-cli/blob/main/packages/cli/src/config/config.ts)
- [stdin 读取](https://github.com/google-gemini/gemini-cli/blob/main/packages/cli/src/gemini.tsx) 与 [non-TTY 判定](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/utils/headless.ts)
- [JSON formatter](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/output/json-formatter.ts)、[输出类型](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/output/types.ts)、[工具统计](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/telemetry/uiTelemetry.ts) 与 [拒绝枚举](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/telemetry/tool-call-decision.ts)

复用原生 CLI 而不是引入新的供应商 SDK 或工具循环。测试使用本机合成子进程、候选 API 与浏览器，覆盖原生模型/环境保留、失败不重放、启动前缺客户端跳过、进程清理、能力投影及平台 native argv 消费。本机没有安装 `gemini`，真实官方客户端兼容性、账号登录、模型推理保持未验证。回退发行不改认证/配置/账本，不以扩大权限换取验收通过。
