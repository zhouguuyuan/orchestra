# 执行目录与启动入口

Orchestra 0.1.3 新增同源的只读执行目录。控制台、CLI 与可选平台集成从运行配置派生选择项，不维护第二套模型、账号或可用性真源。

## 独立使用

```bash
# 无需网关配置：只发现 PATH 中的原生客户端，不启动它们。
orchestra targets
# 使用明确指定的 canonical 配置，不猜测已有生产实例。
orchestra targets --config /path/to/providers.yaml
```

`orchestra serve --config /path/to/providers.yaml --port 8013` 启动的控制台在 `/channels#launcher` 提供“启动入口”：

1. 选择 Super 原生会话或 Sub 单次任务。
2. 选择原生渠道、已发布目标或完整 Sub 池。Codex Sub 与停用后端不可选，并显示原因。
3. 填写项目目录；选择 canonical 目标时，还须填写**该运行实例实际使用的配置文件路径**。
4. 复制命令到项目终端执行。Sub 从标准输入读取任务，命令不会代填业务任务或授予工具权限。

沿用原生配置时不需要 YAML。网关命令使用当前控制台的实际 origin，而不是静默指向旧生产 `8000`。配置候选保存后不提前成为可执行目标；必须沿用既有发布流程生效。页面不从浏览器启动本机 shell，不自动登录、调用模型或存储命令/路径。

## HTTP 契约

`GET /v1/execution-targets` 返回 `Cache-Control: no-store`，不支持 POST。该接口遵循现有本机服务的部署边界，未新增账号认证体系；不要把本机控制台直接暴露到公网。

```json
{
  "schema": "orchestra.execution-targets.v1",
  "source": "running",
  "executed": false,
  "availability_scope": "local_prerequisites_only",
  "targets": [{
    "id": "claude-personal",
    "agent": "claude_code",
    "model": "claude-opus-5-5",
    "channel": "claude-official",
    "capabilities": ["native_session", "native_task"],
    "task_supported": true,
    "available": true,
    "reason_code": null,
    "reason": null,
    "execution_method": "headless_cli",
    "super_supported": true,
    "pool_memberships": ["agentos-subordinate"],
    "authentication_verified": false,
    "generation_verified": false,
    "served_model": null,
    "selected_account": null
  }],
  "default_pool": {
    "id": "agentos-subordinate",
    "selection": null,
    "targets": ["claude-personal"],
    "available": true
  },
  "channels": []
}
```

示例中的 `channels` 省略了实际内容：0.1.5 运行时列出七种 Super 渠道（含 `gemini-native`），每项有 `id/transport/authentication/description/cli_available/authentication_verified/generation_verified`。0.1.4 追加 `native_task_supported`，0.1.5 扩展为 Claude 原生、Claude 官方和 Gemini 原生支持免配置的 `task`；缺失时按不支持处理，不改变现有 canonical 目标的任务能力。CLI 与 HTTP 使用同一个 producer；HTTP 的 `source=running` 指当前服务持有的不可热加载配置，CLI 显式加载文件时 `source=configuration`，不冒称文件已发布到服务。CLI 未提供配置时 `source=unconfigured`、`targets=[]`、`default_pool=null`，仍返回本机渠道发现。

- `id` 是 canonical 执行目标 ID，**不是**模型名；`model` 只是请求配置。接口不输出账号引用、认证信息、URL、可执行文件/配置路径或供应商私有扩展。
- `task_supported` 表示 Orchestra 已接通该类型的任务执行器。HTTP Claude 目标即使能力为 `messages`，仍可通过原生 Claude CLI 工具循环执行；不能只看 `native_task` 判断。
- `available` 只检查本地可执行文件及 SeatMux 后端配置/启停。它**不检查**账号文件、登录、配额、网络、上游启停、原生权限、执行策略、模型资格或产物，也不启动/初始化 ACP/官方 CLI。不等于健康、准入或任务成功。
- `super_supported` 仅表示支持 Super 会话交接。其本机客户端发现结果在 `channels[].cli_available`，不复用专门针对 Sub 的 `available`。
- Codex 的 `task_supported=false`、`available=false`、`reason_code=executor_unavailable`，仍可 `super_supported=true`；既有 Sub 权限阻塞保持不变。
- SeatMux 缺配置、停用或未发现可执行文件分别为 `backend_unconfigured`、`backend_plugin_disabled`、`cli_unavailable`；缺对应 Claude/Gemini CLI 为 `cli_unavailable`。原因不是额度耗尽。
- `default_pool=null` 表示未配置 canonical Sub 池；有池时保留完整顺序与成员，不因为发现不可用而删改它。其 `available` 表示至少一个成员满足本地前提，`selection=null` 表示调用 CLI 时不传 `--model`，不能传池名冒充目标 ID。
- 所有验证标记均为 false；实际服务模型和账号为 null。未知不能从模型名、配置或客户端安装推断。

## 平台消费与真实执行的连接

平台应读取**该已部署插件自有服务**的 URL；目录服务与 CLI 的 `--config/--gateway-url` 必须绑定同一实例。只投影固定公开字段，限制 HTTP 时间/大小，拒绝重定向；旧服务 404、未知 schema、超时或缺字段应明确报错，不转而读取候选、凭据或生产配置。可以要求用户明确选择 `task_supported && available` 的单个目标；是否在 UI 暴露默认池由平台决定。

```bash
# 显式单目标；不按原始模型名查找，不跨目标重放。
orchestra sub --config /path/to/providers.yaml --model claude-personal \
  --cwd /path/to/project --gateway-url http://127.0.0.1:8013
# 不传 --model：保留完整 canonical 池的既有启动前选择。
orchestra sub --config /path/to/providers.yaml \
  --cwd /path/to/project --gateway-url http://127.0.0.1:8013
```

独立 CLI 策略须显式 `--policy PATH`，服务计划策略不自动成为其他 CLI 的策略。启动表单可填写可选策略文件，生成精确引用的 `--policy=PATH`；本机资源限制仅在 task/sub 实际执行时申请，见 [资源准入](resource-admission.md)。指定目标仍会做输入、策略、后端开关和原生执行器检查。目录不是授权票据，CLI 不能只凭目录中的 `available` 跳过检查。任务已开始、启动状态未知或权限被拒绝时不重放；账号、执行权限和实际终态由原生运行时负责。

## 研究、验收与回退

采用既有 canonical 配置和现有执行器，而不是另造模型注册中心或 ACP 客户端。参考 [ACP 官方能力协商](https://agentclientprotocol.com/protocol/v2/initialization) 中“声明能力不等于已初始化/认证”的区分，以及 [官方 Claude ACP 参考实现](https://github.com/agentclientprotocol/claude-agent-acp/blob/b8df8e0e5460fd782214f4dde488f7476c80c454/src/acp-agent.ts) 的模型选择实现；本目录是 Orchestra 自有 HTTP 投影，不宣称它是 ACP 协议，也不升级现有 SeatMux 协议。未采用第三方客户端的模型切换失败后静默保留默认模型行为。

```bash
python -m pytest tests/test_execution_catalog.py tests/test_official_channels.py tests/test_sub_executor.py -q
node --test tests/test_channel_console.mjs
```

测试使用合成客户端/配置，不调用真实模型。浏览器测试覆盖精确 target ID、原生免配置、Shell 引号/空格/命令替换字符、旧服务失败、候选不提前生效、禁用目标和手机布局。回退到旧发行不改配置/账本；旧服务不具备新接口时显式报错，仍可使用原有 `super/sub` CLI。平台索引升级与用户实例升级仍是不同操作，不自动迁移账号或数据。
