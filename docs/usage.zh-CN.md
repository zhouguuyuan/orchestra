# Orchestra 使用指南

[项目首页](../README.zh-CN.md) · [English](../README.md) · [参与贡献](../CONTRIBUTING.md)

本页保留详细操作、兼容范围和验证说明。首次使用请从项目首页开始；以下命令在源码根目录或已安装的 CLI 环境中执行。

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

`configure` 不复制凭据、不隐式创建新账本；运行中实例或 unit 漂移会被拒绝。配置与代码回退、消费者接线和本机迁移详见 [本机统一入口](local-entry.md)。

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

[历史网关说明](archive/legacy-gateway.md)、[历史发布协议](archive/legacy-staging.md) 和归档脚本只用于离线证据与历史回归，**不是当前架构、操作入口或发布门禁**。账号所属的 CPA、SeatMux 和原生 CLI 是独立上游，不因旧网关退役被删除。

界面研究参考了 [CC Switch](https://github.com/farion1231/cc-switch) 与 [CLI Proxy API Management Center](https://github.com/josephcy95/Cli-Proxy-API-Management-Center) 的额度来源、重置和管理信息组织方式；不复制其品牌或认证处理方式。
