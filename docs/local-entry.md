# 本机统一入口

标准入口是安装后的 `orchestra`。`gw.sh` 仅作薄转交；旧启动、切换、迁账本和 staging 发布入口已经退役，不默认回到旧目录或固定端口。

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

直接运行未包装的 `claude` 仍遵循其自身设置，不能把一个 HTTP alias 当成 Pro。Orchestra 不修改正在运行会话的账号，不为认证或任务验证清除嵌套保护。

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

路径设计依据：[XDG Base Directory Specification](https://specifications.freedesktop.org/basedir/latest/)。旧协议仅保留为 `docs/archive/` 下的离线历史材料，不约束当前独立发布。
