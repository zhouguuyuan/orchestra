# 本机统一入口

标准入口是安装后的 `orchestra`。`gw.sh` 仅作薄转交；旧启动、切换、迁账本和 staging 发布入口已经退役，不默认回到旧目录或固定端口。

## 部署场景与统一入口

常驻部署使用 Linux 用户级 systemd；无 systemd 可用 `orchestra run` 前台持有，不宣称 Windows 或系统级服务已适配。安装包更新和实例发布是两件事：先通过已有安装渠道升级包，再用 `deploy --restart` 重载受影响实例；不要把启动健康检查当作模型验收。

```bash
# 本机首次安装；空配置只启动设置控制台，不改 Claude Code
uv tool install .
orchestra deploy --mode local
orchestra url
# 打开 /channels：登记执行目标 → 创建 Super/Sub 池 → 按需保存原生桥开关
# 官方桥需要先安装独立 CliWeave；登录使用官方客户端原生授权
orchestra deploy --check
orchestra deploy
orchestra doctor

# SSH / 远程主机，只部署服务，不写服务主机的 Claude Code 设置
orchestra deploy --mode service-only

# 旁路或第二实例；独立目录、动态端口和自有 unit，不抢占默认客户端
orchestra deploy --home /absolute/side-instance --mode service-only
orchestra doctor --home /absolute/side-instance

# 已按既有流程升级安装包后，仅重启所选实例以载入新代码
orchestra deploy --restart
```

`deploy` 在已有实例上先校验候选（有则使用）和本机设置，再发布候选差异、确保服务就绪、合并客户端接线；校验失败不先重启。候选发布已经重启时不会重复重启。没有候选差异且服务就绪时只核对接线。首次指定的 `--config` 须先通过 loader；已有实例不接受部署时悄悄更换配置、账本或端口，迁移仍用 `off / configure`。发布失败仍按原有私有备份和错误处理，不自动重放业务任务。

部署模式与客户端路径保存到本实例 `service.json`。首次经 SSH 运行而未显式选模式时默认 `service-only`；后续沿用保存模式，显式 `deploy --mode local` 才改为本机接入。`--no-client-settings` 同样保存仅服务模式，不只是跳过一次；不会悄悄撤销其他实例已经写入的绑定。首次自定义客户端目录通过 `CLAUDE_CONFIG_DIR=/absolute/path` 选择，部署后固定到该实例记录的路径，避免后续环境变化写错用户目录。

远程访问保持现有 loopback 监听，不自动开放公网、绕过认证或修改防火墙。可把 `orchestra url` 中的实际端口通过 SSH 本地转发到访问者电脑，再从本地打开页面；远端的 `127.0.0.1` 不能直接当作访问者的模型端点，服务主机的设置也不等于访问者的设置。网页只读部署诊断额外要求本机来源，因此不支持的远程代理会明确显示无法诊断，并提示在主机运行 `orchestra doctor`。

`doctor`、`deploy --check`、`GET /admin/deployment` 不写文件、不刷新账号、不调用模型。输出分开说明实例状态、运行配置/候选差异、客户端字段是否匹配和未知的生成验收；仅输出漂移的键名，不输出凭据值。运行中服务返回活动原生会话计数；明确有活动会话时，`restart/publish/deploy --restart` 在重启前拒绝。旧版接口缺失时报告未知，升级旧服务前须核对在途进程，不能把未知当作零会话。

前端“部署与接入”支持本机、远程仅服务和多实例场景切换、复制实例命令、失败重试和私有备份位置；刷新只有 GET。原生桥开关、目标和池的按钮只保存受 CAS 保护的候选，不安装插件、自动认证、发布或重启自身。首次配置可通过页面创建缺失 canonical 池；已有 legacy alias 不被隐式迁移。

## 无 systemd、远程常驻与卸载

| 场景 | 命令 | 限制 |
| --- | --- | --- |
| 桌面 | `orchestra deploy --mode local` | 合并自有接入字段，不改变原生权限 |
| SSH 无头 | `orchestra deploy --mode service-only` | loopback + SSH；不改访问者电脑设置 |
| 无 user manager / WSL / CI | `orchestra run --config /absolute/providers.yaml --ledger /absolute/ledger.sqlite3 --port 18990` | 前台持有，配置须先由正常配置入口产生 |
| 多实例 | `--home /absolute/instance` | 各自 unit、配置、账本与端口 |

`orchestra health --port 18990` 提供真实 HTTP 检查与 0/1 退出码；已登记实例可省略端口并指定 `--home`。前台 run 不创建常驻 unit、不修改客户端设置，也不启动模型。不要让 systemd 和前台同时写同一账本。停止前台用 SIGTERM，当前业务结果仍以原生任务记录为准。

doctor 和 `/channels` 输出来自实例登记的 SSH 转发命令、自启、active、linger、安装来源和回滚提示。SSH 隧道在本地电脑运行；本地端口冲突可调整 `-L` 左端端口，并同步调整客户端地址。**不要公开反代此管理面。** 需要未登录也常驻时明确 `orchestra deploy --enable-linger`，不自动 sudo。CPA 等上游 env 文件未生成时先恢复其合法 producer，不伪造 env；doctor 仅报告文件路径，不读取内容。

升级前结束原生会话，停止实例、备份配置，并用 SQLite backup 保留 WAL、控制状态与亲和性。沿用原安装来源升级，再 `deploy --restart`。同版本本地重装仍需显式重启，版本号不是代码已更新的证明。记录的上一安装来源只提供可复现来源的回滚命令；本地目录内容会变化，不能把同一路径冒充旧版本，请保留旧 wheel/commit。代码回退不回滚额度账本或生产路由。

`orchestra uninstall --home /absolute/instance` 只停用并删除确属本实例的 unit 和服务登记，保留配置、账本、候选及备份。客户端仍指向该端口时拒绝：先对照 doctor 返回的私有设置备份，仅撤销自有路由字段，保留部署后新增的 hooks/权限。为避免覆盖用户后续编辑，不做整文件自动恢复。活动原生会话也会阻止卸载。程序包之后按原渠道卸载，不恢复旧网关。

参考 [systemd.service](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html) 的参数转义和 [systemd/User](https://wiki.archlinux.org/title/Systemd/User) 的显式 lingering；不引入新的生命周期框架。

## 日常使用

```bash
orchestra on
orchestra url
orchestra super --cwd /path/to/project --status
orchestra super --cwd /path/to/project
orchestra sub --status
```

浏览器地址为 `orchestra url` 的输出加 `/channels`。默认 Super 使用 `model_pools.agentos-superior` 的首位；Sub 使用同一运行配置的完整 Sub 池。官方 Claude 目标指定 `claude-opus-5-5`，通过未修改的本机 Claude Code 执行，认证与请求归官方 CLI。

默认的 Claude Pro CLI-only 目标不会成为持有订阅凭据的 HTTP provider。显式启用 `settings.native_claude_bridge: true` 后，已连接该实例 Super 池的 CC 主会话可通过未修改的原生 CLI 模型后端接收增量回复、续接工具并在明确限流且尚未输出时顺流到后继；详见[主会话模型池](main-session-pool.md)。未启用时仍保持原生/API 分离。`orchestra super` 与转交它的 `claudex` 消费这项设置；显式网关入口是 `orchestra super --channel gateway`。

部署入口 `orchestra on`、`restart` 和运行中实例的 `publish` 在健康检查通过后，自动合并 `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/settings.json`：地址从本实例登记派生，主模型及 Sonnet/Opus/Fable 指向 `agentos-superior`，Haiku 与 Sub 指向 `agentos-subordinate`，使用与 `orchestra super --channel gateway` 相同的本地认证绑定并关闭旧的认证/自定义请求头 helper。原生登录文件、hooks、权限、沙箱、插件、上下文与 effort 偏好保持不变。重复部署也会修复漂移的接入字段，无变化不重复备份或写入；空白配置或缺少可用 canonical 池时返回 `skipped`，不会接管客户端。CLI-only 池只有显式启用原生桥后才能绑定为 Messages 入口。

只部署服务、不接管本机客户端时加 `--no-client-settings`，适用于旁路实例。`status`、`url`、`off`、`configure` 和停止状态的 `publish` 不写客户端设置。新设置文件权限为 `0600`；已有文件修改前逐字备份至实例 `backups/claude-settings-*.json`，返回值提供路径。JSON 损坏、路径链接或检测到并发修改时拒绝覆盖；服务可能已就绪，但命令明确以设置同步失败退出。回退时先核对当前设置与备份的差异，仅恢复需要回退的接入字段，避免覆盖部署后新增的用户修改。

直接运行未包装的 `claude` 会读取上述持久绑定；项目/local/托管设置及显式 CLI 参数仍可能覆盖它，应在实际会话中用 `/status` 核对。已有同端点会话无需靠重启服务来应用模型池；不能承诺启动时读取一次的客户端字段会热更新。不能把一个 HTTP alias 当成 Pro，也不会为认证或任务验证清除嵌套保护。

## 独立的数据与服务

默认根为 `$ORCHESTRA_HOME`，未设置时为 `${XDG_DATA_HOME:-$HOME/.local/share}/orchestra`。`service.json` 保存自有 unit、端口、配置和账本路径；消费者从它派生默认值。登记缺失或 unit 漂移会失败，不读取客户端旧地址来猜服务。

本机运行配置、候选、额度账本和 CPA 账号亲和性都迁入该根，不再引用旧网关目录。外部 API secret、CPA 与 SeatMux 的绝对路径仍由所属上游持有；不复制原生订阅凭据。原旧目录只保留私有离线备份，旧服务及其 socket 停用，不能自动拉起。

其他实例使用 `ORCHESTRA_HOME=PATH`；单次 `on --home PATH` 不会修改后续命令的默认实例。HTTP 地址可显式覆盖为本机端点。官方/原生渠道不要求 HTTP 服务。

## 候选发布与回退

前端保存仅写运行配置旁的 `providers.candidate.yaml`。测试相关变更并核对候选差异后执行：

```bash
orchestra publish
```

该命令复用 loader 校验、持有候选锁、备份运行 YAML，原子替换并仅重启所选实例。不会调用模型、刷新账号或重启上游。校验失败不改运行配置；重启失败恢复原 YAML、明确报错且不自动反复重启。根据错误和日志处理后再显式 `orchestra restart`。

若需要更换登记路径，先 `orchestra off`，使用 SQLite backup 迁移完整账本与 WAL，保留控制状态及 CPA 亲和性，再运行：

```bash
orchestra configure --config /absolute/orchestra/providers.yaml \
  --ledger /absolute/orchestra/ledger.sqlite3
orchestra on
```

`configure` 验证自有登记和新配置，要求已存在账本，不静默创建空账本，也不改变实例端口或 unit 标识。失败保留原登记。

配置回退使用发布返回的私有 backup：确认当前内容后，将需恢复的 YAML 作为候选，再 `orchestra publish`。代码回退使用保留的旧 wheel 安装至同一工具环境并重启同一实例。**不恢复旧网关运行、不删除新账本、不覆盖后续新增用量。**

## 验收边界

相关 Python 测试每批至多三个文件，浏览器测试使用合成 API。真实运行验收核对实例自有路径、运行中池顺序、控制状态保留、消费者端点、旧端口不监听及新页面实际渲染。健康状态、认证成功、计划成功和未返回 served model 都不能冒称真实生成已验证。

额度界面区分官方读数、本地估算、过期和未知；原生 Pro 无受支持的余额接口时显示暂不可读，不读取订阅 token 或伪造满额。

路径设计依据：[XDG Base Directory Specification](https://specifications.freedesktop.org/basedir/latest/)。客户端接线依据：[Claude Code 网关配置](https://code.claude.com/docs/en/llm-gateway-connect) 与[环境变量优先级](https://code.claude.com/docs/en/env-vars)；保留现有 Orchestra 的路由重置键和本地认证契约。参考 [claude-code-config-switcher](https://github.com/guyskk/claude-code-config-switcher) 的保留用户设置原则，但其只传 CLI 参数、不持久写入的方案不能满足部署后直接启动 Claude Code 的需求，未引入该依赖。旧协议仅保留为 `docs/archive/` 下的离线历史材料，不约束当前独立发布。
