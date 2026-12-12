# 原生连接、执行策略与可选后端

Orchestra 是独立的执行、协作与资源调度层。HTTP Gateway、SeatMux 后端和 PraxisMesh 集成均可选，三者不构成强制依赖链。原生客户端继续持有认证、规则、工具循环和权限。

## 不配置网关也能开始

```bash
orchestra super --channel claude-native --cwd /path/to/project
orchestra super --channel codex-native --cwd /path/to/project
orchestra super --channel gemini-native --cwd /path/to/project
```

这三个入口只交接本机原生客户端，保留其当前连接、认证、权限和项目配置。不指定模型时保留原生默认。原生配置可能连接官方或第三方渠道，`--status` 只报告配置，不假称验证了官方认证或实际模型。

原有默认仍是 `gateway`，CPA/API 与已有路由不变。Codex 原生协议使用 Responses；新增的 `codex-gateway` 用本机 `/v1/responses` 连接已配置的 API 上游，不能将 Codex 官方订阅目标伪装成 HTTP provider。`codex-native` 可以沿用用户自行配置的原生连接，但不证明那个连接由 Orchestra 代理。

控制台 `/channels#launcher` 可选择原生入口或运行中目标，并为指定项目生成终端命令。`orchestra targets` 不需要配置文件；`targets --config PATH` 与只读 `/v1/execution-targets` 使用同一目录 producer。发现客户端不等于认证/额度/工具权限已验证，详见[执行目录与启动入口](execution-catalog.md)。

单次原生任务也不需要网关 YAML：`orchestra task --channel claude-native --cwd /path/to/project` 从 stdin 读取任务，不指定模型时保留原生默认；`--plan` 只检查入口。官方任务显式使用 `claude-official`，Codex Sub 仍未开放。详见[独立原生任务](native-tasks.md)。

Gemini CLI 还支持 `task --channel gemini-native` 和 canonical Sub，控制台可登记纯原生候选。它沿用自身认证与权限，没有新增浏览器认证代理；真实 Gemini 客户端/模型仍未验证。详见 [Gemini CLI 与支持矩阵](gemini-native.md)。

## 官方 Claude Code 与 Codex

```bash
orchestra super --channel claude-official --login --cwd /path/to/project
orchestra super --channel claude-official --status --cwd /path/to/project
orchestra super --channel codex-official --login --cwd /path/to/project
orchestra super --channel codex-official --status --cwd /path/to/project
orchestra super --channel codex-official --cwd /path/to/project
```

- Claude 使用未修改的 `claude auth login --claudeai`；浏览器控制台中转官方回调码到原生 PTY，输入不保存。
- Codex CLI 登录入口使用 `codex login --device-auth`；控制台还支持官方 app-server 浏览器授权和设备码授权。设备码只输入官方页面，Orchestra 不接收密码、API key、外部 access token。
- 认证保存在官方客户端的原生凭据目录，由其自行读取/刷新。不读取或复制认证文件，不实现第二套 OAuth，不把订阅令牌代理为通用 API。
- 官方模式只覆盖当前子进程的提供方、端点和认证类型；保留 HOME、CODEX_HOME、CLAUDECODE、网络代理、原生权限、hooks、规则和 managed policies。没有 `--ignore-rules`、`--ignore-user-config` 或权限绕过参数。组织策略可拒绝连接，不保证穿透。
- Codex app-server 账户读取显式 `refreshToken=false`，只公开是否为 ChatGPT 原生认证，不公开 email、账户 ID、套餐或原始错误。浏览器登录通知成功后还要再读取账户确认，不把通知、退出码或静默当成功。
- 登录是用户主动行为；打开页面不自动登录、刷新账号、提交任务或消耗模型额度。取消/超时/服务关闭回收本次自有进程组，不接管已有客户端。
- app-server 托管认证用于本机开源集成，不应扩展成托管商业认证服务。浏览器 API 限定 loopback、同源 Origin、JSON；不直接暴露公网。

认证成功只证明认证状态，不证明随后请求的网络落点、实际模型、额度或任务完成。

## 同一 CC 主会话的模型池

经显式批准启用 `settings.native_claude_bridge: true` 后，官方 Claude CLI 可以作为当前 Messages 主会话的内部模型后端：SSE 增量显示、MCP 工具交回原前端、明确限流且本模型回合尚未输出时继续池内后继。不是提取订阅 token，也不是另开需要用户操作的终端。默认关闭以保留既有边界；接入、回退与验收范围见[当前主会话模型池](main-session-pool.md)。

## 统一目标与协作派工

`execution_targets` 保持五字段契约：`agent/gateway/model/account/provider`。新增 Codex 目标见 `config/providers.codex.example.yaml`。CLI 类型名是 `codex`，原生账号引用 `configured/codex`，`provider: null`。

```bash
orchestra super --config config/providers.codex.example.yaml --list-targets
orchestra super --config config/providers.codex.example.yaml --target codex-personal --cwd /path/to/project
orchestra sub --config /path/to/providers.yaml --harness claude-code \
  --host-channel claude-official --dispatch-plan
```

原生 Claude 目标具有 `native_session/native_task`。同 harness 且明确声明同连接时优先建议宿主 Agent/teammate，宿主必须实际提供并调用这些工具；计划返回 `executed=false`、`host_capability_verified=false`。独立 CLI 任务实际标记 `execution_method=headless_cli`，SeatMux 仍按其 ACP 契约执行。

本轮 Codex Sub 的结果解析子任务被原生 `write_file` 权限拒绝，用户明确选择保留阻塞、不扩大权限、不重放。因此 Codex 目标目前只有 `native_session`，不允许加入 Sub 池；直接调用任务执行也明确返回 `executor_unavailable`，不启动或换模型重试。原生 Super 的 `--print` 可原样交接 Codex JSONL，但不把它宣传成已验收的 Orchestra Sub 收据。

派工偏好只调整本次选择顺序，不重写 canonical 配置；HTTP 后继准入继续对照运行网关的真实池身份。权限拒绝、任务已开始或启动状态未知时不跨渠道/账号/模型重放。缺失实际模型和账号保持 unknown/null。

## Codex 经 API 网关：Responses 原生直通

```bash
orchestra serve --config config/providers.responses.example.yaml
# 另一个项目终端；先按实际账号配置上游 API 环境变量、模型和费用策略。
orchestra super --channel codex-gateway --cwd /path/to/project
orchestra super --config config/providers.responses.example.yaml --target codex-api --cwd /path/to/project
```

- `adapter: responses` 声明原生 Responses 上游；已有多协议 provider 可追加 `protocols.responses: https://YOUR_HOST`，共用原有账号、额度和路由。base URL 与现有适配器一样不带 `/v1`，由适配器追加 `/v1/responses`。
- `codex-gateway` 只绑定本机无内嵌凭据的 HTTP(S) 地址。它为当前 Codex 进程选择独立的 Responses provider，不改全局配置、原生规则或权限。上游 API key 由网关持有；该 provider 不要求 OpenAI 原生登录，不消费 ChatGPT 订阅认证。
- 请求必须显式 `store:false` 并包含完整 `input` 历史。不支持 `previous_response_id`、`conversation`、后台任务、响应检索、WebSocket 或 compact 端点；不会偷偷将持久化请求改写成无状态请求。需要这些原生能力时使用 `codex-native` 直接连接支持的服务。
- 请求中的函数调用、函数结果、加密推理、图像和供应商扩展保持原形；响应 SSE 字节原样转发，不把 Responses 隐式降级为 Chat Completions/Messages，即使配置了 `translate:true`。只有显式声明原生 Responses 入口的上游可以接收。
- SSE 必须出现形状匹配的 `response.completed` 或 `response.incomplete` 终态；`incomplete` 原样交给客户端，不冒充任务完成。失败事件、损坏 JSON、缺失终态或终态后内容都保留失败。HTTP 200 内的失败响应不记作成功，不自动重放到其他目标。流已发送后不切换 provider。
- 用量沿用既有账本；缓存输入从总输入扣除后单独计数。缺失/非法用量保持 unknown，不补零。请求开始后的错误也结算已经观察到的用量。API 配置的付费门禁仍然有效，不因为选择了 Codex 而开启付费 fallback。
- 控制台“现有网关”可从已有 API 模型登记 Codex Super 候选。运行端与候选端都输出 `responses/native_session` 能力，仍不开放 Codex Sub；保存不等于发布或认证。

Codex 0.162.1 已在临时 HOME/CODEX_HOME、不可用网络代理、无 API key 下接受该 provider 覆盖；`account/read` 返回 account=null、requiresOpenaiAuth=false。没有发送模型请求，不代表真实上游资格、全部 Codex 功能或真实任务已验收。

## 执行限制：先验证，再派工

```bash
orchestra policy --file config/execution-policy.example.yaml
orchestra super --channel claude-official --policy config/execution-policy.example.yaml --cwd /path/to/project
orchestra sub --config /path/to/providers.yaml --policy config/execution-policy.example.yaml --cwd /path/to/project
```

基础策略限定 `allowed_channels`、`allowed_methods`、`max_task_seconds`、`prefer_same_harness`；0.1.6 另提供可选本机并发/可用内存/负载准入，默认不启用，字段与范围见 [本机资源准入](resource-admission.md)。不接收工具授权、通配符、动态代码或 provider 凭据。CLI 在认证/准入/任务启动前执行限制。池中被策略排除的目标有明确 `policy_denied` 选择记录，不把排除说成额度耗尽。

默认不改变既有渠道，Sub 最大时限沿用 3600 秒边界。显式策略文件可进一步收窄；它不会更改用户全局设置。时限只适用于 Orchestra 管理的 Sub 进程；交互 Super 直接 exec 原生客户端，不承诺强制关闭其会话。宿主旁路不受本策略全路径约束。

服务可用 `serve --policy PATH` 为控制台计划加载策略；独立 CLI 仍须显式选择自己的 `--policy PATH`。控制台清楚显示范围，不冒称这个文件约束 HTTP 模型代理中的整项业务任务。

## SeatMux 是可选后端插件

```bash
orchestra backends
orchestra backends --config /path/to/providers.yaml
orchestra backends --config /path/to/providers.yaml --candidate /path/to/candidate.yaml --set-seatmux disabled
```

发现不启动外部服务、不查询真实账号；无 SeatMux 时官方直连及 HTTP Gateway 仍可运行。登记使用已有 `external_sub`，用户显式提供独立 SeatMux 可执行文件、状态目录、模型和时限，复用既有 ACP 执行器，不 vendoring 外部源码、不重新造账号池或权限系统。当前适配的是既有 agy 目标；不声称支持所有任意 ACP 客户端。

候选启停结构：

```yaml
backend_plugins:
  seatmux:
    enabled: false
```

控制台与 CLI 共用 `ModelCandidateStore` 的锁、revision 和隔离校验，只保存候选，不自动发布、不重启、不改变运行配置。启用前必须已有 `external_sub`；不会猜测凭据目录或安装 SeatMux。旧配置默认继续原有接线。运行时停用阻止新 SeatMux 派工，池可选择合法后继；不取消在途任务或停止独立 SeatMux 服务。

认证、账号选择、额度快照、原生事件和终态仍消费 SeatMux 现有契约；不把安装发现当健康，不把进程结束当任务成功。`run_target` 是内部底层执行器，配置启停和策略由托管入口负责，不能把直接内部函数调用说成不可旁路的 OS 沙箱。

## PraxisMesh 可选适配

平台适配由 `orchestra.praxismesh_plugin` 和独立 manifest/部署描述持有，见 `docs/praxismesh.md`。安装平台不是原生认证/直连/派工的前提；插件安装、启用、运行时权限、任务执行是不同动作。任务需消费真实终态与产物，不把启动 Gateway 或模型回合结束当完成。此次新增目标/能力仍从同一 canonical producer 输出，平台不维护第二份认证或模型目录。

## 研究与验证边界

复用优先而非复刻：

- [Codex 官方 app-server](https://learn.chatgpt.com/docs/app-server)：采用 stdio `initialize`、`account/read`、`account/login/start` 与 `account/login/cancel`，只用托管 ChatGPT 模式，不消费外部 token API。
- [Codex 官方认证](https://learn.chatgpt.com/docs/auth)：浏览器/设备码与 API key 的权限和计费归属不同。
- [Codex 非交互事件](https://learn.chatgpt.com/docs/non-interactive-mode) 与 [官方事件源码](https://github.com/openai/codex/blob/main/codex-rs/exec/src/exec_events.rs)：事件不含实际 model/account，因此不能推断。
- [Codex provider 源码](https://github.com/openai/codex/blob/main/codex-rs/model-provider-info/src/lib.rs)：原生 OpenAI/ChatGPT 认证路由与自定义 provider 的区别。
- [Claude Code 原生子 agent](https://code.claude.com/docs/en/sub-agents) 与 [认证边界](https://code.claude.com/docs/en/legal-and-compliance)：沿用原生认证与权限，不强行将官方订阅塞入通用网关。

本机 Codex 0.162.1 已在隔离 HOME/CODEX_HOME、不可用网络代理、无真实凭据条件下验证官方连接覆盖被接受，`account/read` 返回未登录且 requiresOpenaiAuth=true。合成客户端、PTY、app-server、候选 API 和浏览器测试不代表真实订阅登录、模型推理、生产发布或所有客户端版本均已验收。
