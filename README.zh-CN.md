# Orchestra

**让主会话、任务委派与资源策略协同有序。**

Orchestra 为原生 AI 客户端提供统一的执行与协作调度入口：在明确配置的 Super/Sub 池中选择目标，通过本机控制台管理连接、候选与运行记录，按需启用 HTTP/API 网关。

[快速开始](#安装与启动) · [任务委派](#原生-super-与-sub) · [部署指南](docs/local-entry.md) · [参与贡献](CONTRIBUTING.md) · [共建方向](docs/community.md) · [English](README.md)

原生客户端负责官方认证与权限，Orchestra 负责实例配置、选路和账本；两者各有清晰的职责与边界。

## 安装与启动

需要 Python 3.10+、[uv](https://docs.astral.sh/uv/)，以及支持 systemd 用户服务的 Linux。原生执行所需的官方 CLI 请独立安装。

```bash
git clone https://github.com/zhouguuyuan/orchestra.git
cd orchestra
uv tool install .
orchestra deploy --mode service-only
orchestra doctor
orchestra url
```

在 `orchestra url` 输出地址打开 `/channels`，管理连接、运行中目标、候选池和只读额度；`/dashboard` 提供 HTTP 上游运行管理。首次使用选择 `service-only`，先体验控制台，保留客户端现有接入；需要本机客户端接线时，再阅读下述说明并选择 `orchestra deploy --mode local`。空配置表示控制台已启动；账号、额度和实际推理需分别验证。

标准实例位于 `${ORCHESTRA_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/orchestra}`，端口、配置、账本与自有 systemd unit 都从 `service.json` 派生。没有登记就明确失败，不猜测固定端口，不回退到旧网关。

`deploy` 统一完成候选校验、发布（有差异时）、服务启动与客户端接线。首次空白控制台不会接管客户端；在 `/channels` 登记目标、创建 Super/Sub 候选池，按需显式启用原生桥后，再执行页面提供的部署命令。`doctor` 与 `deploy --check` 只读，不创建文件、不登录、不调用模型。

本机模式自动合并 `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/settings.json` 的接入字段，保留 hooks、权限、插件与其他偏好；修改前保存私有备份，无变化不重复写入。远程或旁路实例使用 `deploy --mode service-only`，SSH 首次部署默认仅服务。模式及首次选择的客户端路径随实例保存，后续部署沿用。已有 `on`、`restart`、运行中的 `publish` 也消费同一接线逻辑；`--no-client-settings` 保存仅服务模式。

代码升级后使用 `deploy --restart`；纯接线修复或无变更部署不重启。发现活动原生会话时拒绝重启，避免中断工具续接。返回的 `client_settings` 明确报告绑定、跳过和备份位置；同步失败报错，不冒称整体部署成功。当前常驻服务依赖 Linux 用户级 systemd；远程、多实例、故障恢复与完整步骤见[本机统一入口](docs/local-entry.md)。

## 原生 Super 与 Sub

```bash
# 未启用原生桥时选择池首位；启用后连接完整主会话池。--status 不调用模型
orchestra super --cwd /path/to/project --status
orchestra super --cwd /path/to/project

# 显式官方直连：无需 HTTP 网关登记，由 Claude Code 自己认证与请求
orchestra super --channel claude-official --model claude-opus-5-5 \
  --cwd /path/to/project --login

# 免配置单次原生任务，先检查入口与策略
orchestra task --channel claude-official --cwd /path/to/project --plan

# 按运行配置的完整 Sub 池选择；任务从 stdin 输入
orchestra sub --cwd /path/to/project <<'TASK'
完成指定任务；只修改授权文件，返回实际验证结果。
TASK
```

- `execution_targets` 定义 agent、gateway、model、account 与 provider；`model_pools.agentos-superior` / `agentos-subordinate` 定义有序成员。
- 默认 Super 未启用原生桥时选择池首位。显式启用 `settings.native_claude_bridge: true` 后，交互主会话连接完整池，官方 CLI 的流式回复与工具往返通过同一前端呈现；明确限流且尚未交出内容/工具时才顺流到后继。详见[当前主会话模型池](docs/main-session-pool.md)。显式 `--target` 与 `--channel` 仍可确定选择；独立原生渠道不需要 HTTP 服务。
- Claude 官方入口默认请求 `claude-opus-5-5`；模型 ID 是请求，不等于服务器已返回的模型证明。
- CLI-only 官方目标不投影成 HTTP alias。HTTP 请求只能使用原有 API/CPA 目标；不能通过重排 HTTP alias 冒称消费了 Pro。
- 原生权限、hooks、沙箱与嵌套保护保留。登录成功、计划成功和状态 HTTP 200 均不等于真实任务成功。
- SeatMux 为可选外部后端；Orchestra 不复制其认证、不替它安装账号状态或启动外部服务。

## 配置候选与发布

实例自有数据布局：

```text
orchestra/
  service.json
  providers.yaml
  providers.candidate.yaml
  ledger.sqlite3
  .cpa-affinity.sqlite3
  backups/
```

前端只保存运行配置旁的 `providers.candidate.yaml`，使用 revision/CAS 防止覆盖并发修改。确认候选差异后，在终端发布：

```bash
orchestra publish
```

发布复用配置 loader 校验、保存私有回滚配置、原子替换运行配置，并仅重启所选自有实例。失败保留证据；不会自动重放模型任务、刷新账号或启动 CPA。它拒绝向实例根以外的旧配置发布。配置变更应先运行相关测试；发布命令不是代码测试的替代品。

账本迁移必须先停止写入并使用 SQLite backup，包含 WAL 中已提交的数据，同时保留 provider controls、reservation 和 CPA 亲和性。随后可显式重绑已停止的实例，保持原 unit 和端口：

```bash
orchestra off
# 使用 SQLite backup 将原账本迁入实例目录；备份并校验有效配置
orchestra configure --config /absolute/orchestra/providers.yaml \
  --ledger /absolute/orchestra/ledger.sqlite3
orchestra on
```

`configure` 不复制凭据、不隐式创建新账本；运行中实例或 unit 漂移会被拒绝。配置与代码回退、消费者接线和本机迁移详见 [本机统一入口](docs/local-entry.md)。

## 额度的含义

- `official_api`：上游已提供的官方读数。
- `local_ledger`：本地估算，明确标注，不冒充官方数据。
- `official_unavailable`：未知，即使内部默认值为 100 也不展示为满额。
- 过期读数保留“已过期”和年龄；未知重置时间不生成假时间。
- Claude Pro 等原生目标暂无受支持的余额数据源时显示“剩余额度暂不可读”，不用其他 HTTP provider 的额度替代。

刷新额度视图只 GET 本机已知状态，不触发上游刷新、登录或推理。

## 验证

一次只运行一批重作业，每批 Python 测试不超过三个文件：

```bash
python -m pytest -o addopts= -q tests/test_service_commands.py tests/test_super_session.py tests/test_model_management.py
npm ci --ignore-scripts --no-audit --no-fund
node --test tests/test_channel_console.mjs
```

浏览器回归使用合成 API，不访问真实账号或模型，覆盖未知额度、过期、本地估算、失败重试、深色手机界面和既有登录/候选操作。

## 已退役的旧网关

旧目录运行、固定端口猜测、新旧切换、旧账本覆盖式迁移与旧 `staging/stage.sh` 发布入口均不再使用。`gw.sh` 只转交已安装的 Orchestra；退役命令明确失败，不恢复旧服务。

[历史网关说明](docs/archive/legacy-gateway.md)、[历史发布协议](docs/archive/legacy-staging.md) 和归档脚本只用于离线证据与历史回归，**不是当前架构、操作入口或发布门禁**。账号所属的 CPA、SeatMux 和原生 CLI 是独立上游，不因旧网关退役被删除。

界面研究参考了 [CC Switch](https://github.com/farion1231/cc-switch) 与 [CLI Proxy API Management Center](https://github.com/josephcy95/Cli-Proxy-API-Management-Center) 的额度来源、重置和管理信息组织方式；不复制其品牌或认证处理方式。
