# Orchestra

**让主会话、任务委派与资源策略协同有序。**

面向原生 AI 客户端的执行与调度工作台，支持 Super/Sub 目标池及可选的本机 API 网关。

[![CI](https://github.com/zhouguuyuan/orchestra/actions/workflows/ci.yml/badge.svg)](https://github.com/zhouguuyuan/orchestra/actions/workflows/ci.yml)
[![MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

[快速开始](#快速开始) · [委派任务](#委派一个明确的任务) · [使用指南](docs/usage.zh-CN.md) · [参与贡献](CONTRIBUTING.md) · [English](README.md)

Orchestra 将主 Agent 会话、边界明确的任务委派和资源选路组织在一起。原生客户端负责认证与权限，Orchestra 负责实例配置、执行策略与本机账本，让每次派工都有明确的目标与可检查的结果。

## 为什么选择 Orchestra

- **目标与策略集中定义。** 通过 execution targets 和有序 Super/Sub 池管理候选，减少脚本中重复的选路逻辑。
- **按场景选择接入。** 原生 CLI 渠道与 API 目标分别配置，认证方式和能力边界清楚呈现。
- **先检查，再执行。** 状态查询、派工计划与本机控制台帮助区分配置就绪、认证可用和真实任务成功。
- **有准备地发布配置。** 候选修改经过校验与并发检查后发布，同时保留私有回滚备份。
- **连接互补的工具。** 按需接入 CliWeave、SeatMux 或 PraxisMesh，沿用各自的部署与授权边界。

## 快速开始

需要 **Python 3.10+、[uv](https://docs.astral.sh/uv/)**，以及支持 systemd 用户服务的 Linux。原生执行所需的官方 CLI 请单独安装。

```bash
git clone https://github.com/zhouguuyuan/orchestra.git
cd orchestra
uv tool install .
orchestra deploy --mode service-only
orchestra doctor
orchestra url
```

在输出的实际 URL 后加上 **`/channels`** 打开控制台。首次选择 `service-only`，可以保留客户端现有接入，先配置服务：

1. 登记已获准使用的执行目标。
2. 创建 Super/Sub 池，检查候选顺序与资源策略。
3. 按页面提示发布候选配置；需要原生桥时再明确启用。

`doctor` 检查部署状态，不调用模型。空白控制台表示服务已启动，账号与模型仍需配置和验证；实际地址由实例登记提供。

需要为桌面客户端接线时，可选择 `orchestra deploy --mode local`。该模式会合并所选客户端的连接字段并保存私有备份，操作前请阅读[部署指南](docs/local-entry.md)。

## 委派一个明确的任务

配置好已授权的 Sub 池后，先查看派工计划：

```bash
orchestra sub --cwd /path/to/project --dispatch-plan
```

再给出目标、文件边界与验收方式：

```bash
orchestra sub --cwd /path/to/project <<'TASK'
改进 docs/getting-started.md 的安装示例，只修改这个文件。
对照当前 CLI help 核对参数，返回实际修改与检查结果。
TASK
```

请替换为真实存在的项目和文档路径。执行可能消耗原生额度或产生 API 费用；计划与进程退出不能替代产物验收。

主会话可通过 `orchestra super --cwd /path/to/project` 启动；`--status` 仅检查状态。完整池的消费方式取决于已启用的桥与目标类型，详见[主会话模型池](docs/main-session-pool.md)。

## 各部分如何协作

```text
主会话 Super ── 明确任务 ── Sub 池
      └──── 执行策略与资源选路 ────┘
                    ↓
             原生 CLI / API 目标
                    ↓
           结果、用量与错误证据
```

| 你想了解什么 | 文档 |
| --- | --- |
| 安装、更新、恢复与回滚 | [本机部署](docs/local-entry.md) |
| 渠道与执行目标 | [执行目录](docs/execution-catalog.md) · [原生渠道](docs/native-channels.md) |
| 资源与并发限制 | [资源准入](docs/resource-admission.md) · [原生并发](docs/native-concurrency.md) |
| 派工权限 | [Sub 权限](docs/sub-permissions.md) |
| 配置发布、额度语义与历史迁移 | [使用指南](docs/usage.zh-CN.md) |

## 信任与执行边界

官方客户端继续管理登录、hooks、沙箱与审批。原生订阅凭据保留在原生链路中，服务商条款与费用授权始终适用。

额度视图分别标识官方读数、本地估算、过期与未知值。模型 ID 表示请求目标；实际服务模型以返回的证据为准。外部 CPA、SeatMux 与官方客户端由各自实例管理。

## 一起完善派工体验

欢迎分享一个可复现的执行场景、一份更清楚的配置示例，或一个合成事件夹具。[贡献指南](CONTRIBUTING.md)说明本地开发与针对性检查，[共建建议](docs/community.md)提供小范围起点。

[报告问题或提出建议](https://github.com/zhouguuyuan/orchestra/issues/new/choose)时，请附版本、操作步骤和脱敏错误，保留 provider 密钥、私人任务与账本的隐私。

## 许可证

源码采用 [MIT](LICENSE)，第三方组件遵循各自的[许可声明](THIRD_PARTY_NOTICES.md)。
