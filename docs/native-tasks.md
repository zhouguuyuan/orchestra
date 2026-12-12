# 独立原生任务

`task` 入口不需要 Gateway YAML、HTTP 服务、模型池、SeatMux 或 PraxisMesh。它把一次任务交给已有 Claude Code 或 Gemini CLI，复用现有超时和自有进程组清理，不实现新的工具循环。0.1.5 新增 `--channel gemini-native`，其原生认证、JSON 终态、用量和历史边界见 [Gemini CLI](gemini-native.md)。

## 从项目终端开始

```bash
# 只检查本地入口、项目路径与执行限制：不读取任务，不查询认证，不启动客户端。
orchestra task --channel claude-native --cwd /path/to/project --plan

# 沿用原生配置。未传 --model 时不加模型参数，不改已有连接或默认模型。
orchestra task --channel claude-native --cwd /path/to/project <<'TASK'
解释这个项目的测试入口，不修改文件。
TASK

# 用户显式选择已知可用模型；这不是 canonical target ID。
orchestra task --channel claude-native --model your-native-model \
  --cwd /path/to/project --timeout 300 --policy /path/to/policy.yaml <<'TASK'
在既有权限范围内完成本次任务；遇到权限拒绝就停止，不换工具绕过。
TASK
```

`--channel` 和 `--cwd` 必填，不猜测当前宿主或自动选择池。CLI 从标准输入读取非空、最多 2MiB 的 UTF-8 任务；超时为 1–3600 秒，显式策略可以进一步收窄。根目录、HOME 和不存在的项目目录均拒绝。非法请求、策略拒绝和 `--plan` 都不会启动认证或模型任务。

`claude-native` 保留客户端环境、端点、认证、模型默认、权限、hooks、managed policies、嵌套保护和客户端自己的行为。原生配置可能是官方、CPA、API 或其他连接；Orchestra 不把它猜成官方，也不保证客户端内部的提供方路由。未安装原生客户端会明确失败；`--plan` 发现安装只说明可执行文件存在，不证明它是可信官方安装或任务健康。

## 官方连接是显式选项

```bash
# 登录与任务是两步；只在需要登录时由用户主动执行。
orchestra super --channel claude-official --login --cwd /path/to/project
orchestra task --channel claude-official --cwd /path/to/project <<'TASK'
解释项目中一个明确的问题，不修改文件。
TASK
```

官方模式沿用既有 `super` 官方连接准备器：仅覆盖本次进程的官方连接，任务前检查原生订阅认证，不复制认证文件。省略模型时采用既有官方入口默认 `claude-opus-5-5`，收据标记 `model_selection=channel_default`；要保留现有客户端默认模型应使用 `claude-native`。显式模型标记 `explicit`；原生模式未指定模型标记 `native_default`，请求模型为 null。

不添加 `--allowedTools`、`--permission-mode`、跳过权限或忽略配置参数，不移除 `CLAUDECODE`。原生嵌套运行、组织规则或工具权限可以拒绝任务；保留原错误，不自动扩大权限、换模型、换账号、改用其他通道或重放。Orchestra 的执行策略不是 OS 沙箱，也不覆盖用户绕过 CLI 直接启动客户端的路径。

Codex Sub 结果适配仍按用户决定保留权限阻塞，`task` 不接受 Codex 渠道，也不会偷偷用 Claude 代替 Codex。Codex Super 仍使用 `super --channel codex-native/codex-official/codex-gateway`。统一目录与 SeatMux 任务仍使用既有 `sub --config PATH`，不把它们复制到新目录。

## 控制台与结果

在 `/channels#launcher` 选择“Sub 单次任务”，再选择“免网关配置”下的 Claude Code 或 Gemini CLI，可填写本次模型、生成 `orchestra task` 命令，无需配置路径。控制台仍不执行 shell、认证或任务。目录 `channels[].native_task_supported` 为布尔能力声明：Claude 原生、Claude 官方和 Gemini 原生三项为 true；旧服务缺失该字段时不宣传此入口。现有目标字段和 `orchestra.execution-targets.v1` 契约保持兼容，但平台仍须明确适配新增渠道，不能只凭 schema 版本推断兼容。

CLI 的 stdout 是 JSON 收据，原生诊断输出保留在 stderr；可由调用者自行重定向保存。结果包含 `source=explicit_native_request`、`target_id=null`、`pool=null`，明确这不是新建或发布的 canonical 目标。

- 进程必须退出 0，JSON 必须是成功终态、非错误、有非空结果且未返回权限拒绝，才报告 `status=success`。记录原生退出码、响应、用量和原生会话 ID。
- 官方 CLI 的成功终态只代表模型回合执行结束，不等于业务目标达成。`task_completion_verified=false` 保持明确；调用者仍须检查真实产物或验收任务。空的 `permission_denials` 也不能证明所有客户端版本的权限路径都完整上报。
- 实际模型与账号未返回时保持 null，不从配置、环境、模型名或别名推断。原生模式未指定请求模型时 `requested_model=null`。
- 超时/中断复用既有进程组清理，只回收本次自有进程。错误保留，Orchestra 不重放任务。原生客户端自己的内置策略仍由其配置与权限控制。
- 准备阶段错误返回 2，原生任务失败通常返回 1，超时返回 124，中断返回 130。参数解析错误仍遵循 CLI 的标准 stderr/退出 2 行为。

## 验证与研究依据

```bash
python -m pytest tests/test_native_task.py tests/test_sub_executor.py tests/test_official_channels.py -q
node --test tests/test_channel_console.mjs
```

测试使用真实的本机合成子进程，验证默认模型/环境保留、官方端点绑定、策略在启动前拒绝、权限拒绝只调用一次、UTF-8 大小限制、超时清理和控制台无配置命令；不调用真实模型或账号。回退到旧包不更改配置/账本；旧 CLI 不支持 `task` 时使用原有 `super --print` 或已配置目标的 `sub`，不要通过放宽权限让新命令通过。

采用 [官方 CLI 参数](https://code.claude.com/docs/en/cli-reference) 与 [官方非交互模式](https://code.claude.com/docs/en/headless) 的 `--print --output-format json --no-session-persistence`。参考 [官方仓库关于权限拒绝与成功终态的讨论](https://github.com/anthropics/claude-code/issues/76867) 及 [权限报告范围问题](https://github.com/anthropics/claude-code/issues/90578)，保留现有拒绝检查并明确产物未验证，而不是用退出 0 或文本猜测代替用户验收。未采用文档中的自动批准工具示例。
