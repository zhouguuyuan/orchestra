# CliWeave 多后端模型桥

此适配保持 Orchestra 的目标、账号、费用、工具和进程所有权，不将原生订阅令牌转成 HTTP provider。安装插件本身不启用模型桥，也不代表任何生产实例已升级。

## 接线

在独立环境安装 CliWeave 0.3+ 与包含此适配的 Orchestra。原有 `native_claude_bridge` 仍只启用 Claude；新的开关默认关闭：

```yaml
settings:
  native_cliweave_bridge: true
```

显式启用后，`GatewayConfig.uses_native_backend` 允许配置池内的 `claude-official` / `codex-official` 进入原生 HTTP 模型桥。Claude 沿用兼容的旧构造；Codex 调用 `cliweave.orchestra.session_for`，注入 Orchestra 的 `prepare_codex_session` 与服务端工具适配器。宿主响应和账本使用实际渠道 ID，不把 Codex 记录成 SeatMux。

账号引用须继续遵循 `configured/claude-code` 或 `configured/codex`。agy 的 `auto/antigravity` 仍由 SeatMux 管理，不通过此开关借用本机默认 agy。不改变候选顺序、费用准入、付费后继或原生权限；已经开始的请求不能因失败自动跨目标重放。

缺少新版插件时，Codex 在启动前返回明确的插件版本错误；旧 Claude 入口继续兼容。原生拒绝、流中错误及未知终态不得伪装成成功。活动工具结果必须回到唯一匹配会话；只读侧问使用独立生命周期。过期但完整配对的已完成工具结果可作严格纯文本恢复，不重新执行工具、不冒充原进程存活；同 owner 下无关的活任务不阻塞这种只读恢复。任何活工具 ID 碰撞仍拒绝，普通历史导入保留原 scope 约束。拒绝日志只记录请求编号、固定原因和冲突计数，不记录提示词、原始 owner 或工具 ID。

## 验证与发布

```bash
python -m pytest -o addopts= -q tests/test_cliweave_bridge.py tests/test_claude_bridge.py tests/test_config.py
```

新增测试使用真实 stdio 子进程的合成 Codex app-server：检查工具白名单、只读沙箱、同进程工具往返、最终成功与正确 provider 标记，不消耗供应商额度。它不证明真实账号当前可用。

先保留原配置与依赖版本，在独立实例完成验证。正式发布沿用实例既有代码安装和 `orchestra publish` 流程；不要在活动原生工具轮中升级依赖或重启，不要从干净工作树覆盖生产保留的用户修改。回退时恢复先前 wheel/依赖及配置，旧开关仍可保留；升级成功前不能宣称多后端已上线。
