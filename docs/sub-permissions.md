# Sub 原生工具权限

默认派工仍用 `gw.sh sub --cwd /explicit/project`，不需要为每次任务附加工具授权参数。用户已授权 agy 完成完整任务时，在现有 `external_sub` 配置中使用：

```yaml
external_sub:
  executable: /absolute/path/to/seatmux
  home: /absolute/path/to/seatmux-state
  model: gemini-4-hydrogen-medium
  timeout: 300
  allowed_tools: ['*']
```

其余字段保留真实值。`'*'` 表示本任务的全部 agy 原生工具，不是新增工具注册表；无需随 `read_file`、`edit_file`、`write_file`、`run_command` 等名称变化反复申请。保留精确名称列表供主动收窄任务使用，空列表或省略仍不授予权限。只支持字面 `'*'`，不支持 `read_*` 等模糊模式。

配置经 `GatewayConfig → ExternalSub → run_external_sub → seatmux run --allow-tool '*' → ACP allow_once` 消费。默认完整池、固定 SeatMux 目标和兼容旧入口使用同一策略；不改池顺序或其他后端权限。每次请求只选择 agy 实际提供的 `allow_once`，绝不把 `reject_once/allow_always` 当允许，不写厂商永久许可、不修改 Claude 全局设置、不使用危险跳过权限开关。原生显式拒绝、OAuth/账号隔离、系统权限和用户任务范围仍有效。模型 API 的 MCP 中继不消费这份完整任务授权。

`--allow-tool NAME` 兼容显式单次替换配置列表（不是累加），只有需要收窄时才传；例如只传 `run_command` 会主动丢掉默认整任务授权，正常派工不要如此做。`run_command` 本身就是通用命令执行权限，不是只读沙箱。

旧任务发生的权限拒绝保留原始证据；策略修复不会自动重放已开始或失败的任务，也不允许换账号、模型、通道绕过原生拒绝。只有用户明确要求继续原任务时才按已发生副作用接续，不盲目从头重跑。

## 发布与回退

配置仍经既有 staging `verify --external-sub` / `promote --external-sub` 发布，HTTP provider、模型池、账号与费用策略不能附带改变。发布前完整 accept 及真实默认入口文件闭环必须通过；不能只运行带额外手工授权的探针就声称默认派工已修复。

回退时通过同一流程将 `allowed_tools` 恢复原列表或 `[]`；只影响新任务，不承诺撤回已经执行的操作。保留代码与配置备份。

## 验证

```bash
python -m pytest -o addopts= -q tests/test_external_sub.py tests/test_sub_permissions.py tests/test_sub_pool.py
```

覆盖配置到 argv、默认/固定/兼容入口、显式收窄不污染配置、非法模式启动前失败与拒绝不重放。SeatMux 的 `tests/test_native_tool_policy.py` 验证任意原生名称的一次性授权、拒绝/永久选项不被放行，以及不扩散到模型中继和未授权任务。真实验收在独立合成工作目录中，用默认入口读取未在提示词给出的内容、写入和编辑文件、执行断言，核对真实终态及产物。

参考：[Antigravity 官方 ACP 文档](https://antigravity.google/docs/ide/extensions/acp/)、[原生权限优先级](https://antigravity.google/docs/permissions.md)。采用官方 ACP 已有的一次性许可选项，不维护另一套工具名审批表。
