# 本机统一入口

日常入口是安装后的 `orchestra`，不是旧网关目录里的启动器。源码 `gw.sh` 的 `on/off/status/url/restart/sub/super` 也转交 Orchestra；`switch old/new` 已退役。历史生产维护命令与历史文档中的固定端口，不是默认服务发现机制。

## 启动与使用

```bash
orchestra on
orchestra status
orchestra url
# 在浏览器打开 orchestra url 输出地址的 /channels
orchestra super --channel gateway --status
orchestra sub --status
```

首次空配置只提供控制台，不代表 Provider、认证或模型已经可用。`super/sub` 不指定 `--gateway-url` 时从自有 `service.json` 读取端口；需要配置的命令不指定 `--config/--ledger` 时读取同一登记。登记缺失或 unit 漂移就明确失败，不读取客户端的旧 `ANTHROPIC_BASE_URL`，也不回退到 `8000`。

默认实例根为 `$ORCHESTRA_HOME`，未设置时使用 `${XDG_DATA_HOME:-$HOME/.local/share}/orchestra`。`on/off/status/url/restart --home PATH` 显式管理另一个实例；后续 Super/Sub 使用该实例须设置 `ORCHESTRA_HOME=PATH`，不能只在一次 `on` 中指定 `--home` 就假设所有命令已切换。隔离测试仍可显式传入本机 `--gateway-url`。

官方订阅 `claude-official`、`codex-official` 和沿用原生配置的渠道不解析此 HTTP 网关登记；认证与原生权限继续归对应 CLI。`claude-native` 仍继承原生配置，不是官方直连保证。

## 显式迁移已有本机入口

用户明确选择复用既有配置与账本时：

```bash
orchestra on --config /absolute/path/providers.live.yaml \
  --ledger /absolute/path/ledger.db
orchestra status
orchestra url
```

复用原文件，不改 live YAML、不导入或复制原生认证，不重置额度账本；账号与计费策略不因此改变。服务登记保存配置和账本路径，后续默认命令消费同一来源。该操作不能替代生产配置本身的既有 staging 发布规则。默认数据根已经有登记时，拒绝隐式更换其配置或账本。

迁移顺序：启动并验证新服务的前端、运行中目录和账本接线 → 备份并修改本机客户端/工作台的端点 → 验证消费者。客户端静态地址来自 `orchestra url`，实例重建改变端口后需显式重新绑定；不声称已实现动态更新所有外部客户端。保留既有代理 bypass、权限、hooks、模型池与凭据。

旧服务可能仍承载已启动会话。没有确认消费者迁走前，不立即停止它；若需停用，同时检查服务及 socket 激活，避免只停进程却由 socket 自动拉起。其他外部上游服务不随本次迁移重启。

## 验证与回退

```bash
python -m pytest -o addopts= -q tests/test_service_commands.py tests/test_super_session.py tests/test_codex_native.py
python -m pytest -o addopts= -q tests/test_sub_executor.py tests/test_native_task.py tests/test_sub_pool.py
```

这些测试使用自有临时登记、合成 CLI 和 mock，不证明真实 Provider 推理健康。运行时检查 `/healthz`、`/channels` 和目录响应也不等于真实推理验收。

回退只恢复本次备份中实际修改的客户端地址与工作台启动参数，并重新验证旧入口；保留原配置、账本和凭据。`orchestra off` 仅停止自有实例，既不恢复客户端地址，也不停止旧网关。不要用删除实例目录或覆盖 live 配置来回退。

实现复用现有服务登记和配置 producer，没有第二份端口真源。XDG 路径依据：[XDG Base Directory Specification](https://specifications.freedesktop.org/basedir/latest/)。
