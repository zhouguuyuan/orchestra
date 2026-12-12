# SeatMux 进程内插件（可选）

模型会话（`/v1/messages` 完整池中的 SeatMux 目标）可以在 Orchestra 进程内运行，不再为每个会话启动一个 `seatmux model-session` 包装进程。认证、账号、ACP 和原生 AGY 进程仍归 SeatMux SDK 所有。

## 启用

1. 在 Orchestra 所在的同一 Python 环境中安装 `seatmux` 分发。安装后入口点 `orchestra.backends:seatmux` 应指向 `seatmux.orchestra_plugin:plugin`。
2. 在 `external_sub` 中显式设置 `transport: plugin`：

```yaml
external_sub:
  executable: /abs/path/seatmux   # 仍为必填：`orchestra sub` 任务路径照常使用它
  home: /abs/seatmux-home
  model: gemini-4-hydrogen-medium
  timeout: 300
  transport: plugin               # 默认 subprocess；不写就保持原行为
```

3. 运行 `orchestra backends` 检查。它只读取入口点元数据，不导入插件代码：`discovered` 表示找到入口点，`capabilities` 中的 `model_session` 表示已发现插件，`plugin.verified` 只有在首个会话成功加载并通过契约校验后才会变为 `true`。

## 契约与行为

- 只在 `transport: plugin` 时才惰性发现并导入插件。默认 `subprocess` 路径和 `backend_plugins.seatmux.enabled: false` 都不会触碰入口点。
- 加载时会校验 `api_version == 1`、`capabilities` 中包含 `model_session`，并确认 `open_model_session` 可调用。插件未安装时返回 503 `seatmux_plugin_not_installed`，导入失败时返回 503 `seatmux_plugin_load_failed`，不兼容时返回 503 `seatmux_plugin_incompatible`。这三种情况都不会改用 subprocess，也不会顺流到池中其他目标。
- 会话复用 NativeMessages 已有的 prompt 构造、工具声明与校验、客户端工具往返、服务端搜索、超时、取消和清理逻辑。启动命令额外携带 `protocol_version: 1`，`ready.protocol_version` 不为 1 时按不兼容处理。
- 成功验收要求两个条件同时满足：`done` 事件通过 `native_task_completed`（真实 `native_exit_code`、`stop_reason`、`process_cleanup`、`auth_method`），并且在 `wait()` 之后 `completion_success is True`。插件模式下没有包装进程，因此 `seatmux_exit_code` 记为未知（`None`），不会伪造成 0。
- 启动失败时，只有在 `error.native_started is False`（真实布尔值）且满足 `_prestart_unavailable` 条件时，才进入下一个候选。只要已经启动或无法确定是否启动，就原样失败，绝不换目标重放。
- 关闭流、取消或出错时会调用 `Session.close()`（幂等，等待 runner 清理完成），并移除会话映射。

## 回退

删除 `transport: plugin`，或改为 `transport: subprocess`，然后发布配置即可恢复每会话包装进程路径。

## 测试

```bash
/home/andy/.local/share/uv/tools/orchestra-harness/bin/python -m pytest -o addopts= -q \
  tests/test_seatmux_plugin.py tests/test_backend_plugins.py tests/test_native_messages.py
```

测试使用受控的 fake 入口点和内存 Session，不访问真实账号，也不产生任何模型调用。
