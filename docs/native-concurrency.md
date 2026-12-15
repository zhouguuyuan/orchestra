# 原生 Messages 并发与工具续接

完整池 `/v1/messages` 接口允许同一个 `metadata.user_id`、会话头或历史前缀下的独立请求并行。客户端不需要生成新的会话头来绕过互斥，也不需要扩大 409 重试次数。

## 使用

- 独立任务：正常发送完整消息历史，每次新请求创建独立执行会话。
- 工具续接：将该回复的 assistant 内容与原始 `tool_use.id` 对应的 `tool_result` 一起回传。保留原模型别名及会话身份；不要把不同任务的工具结果混到同一次请求。
- 流式调用：收到 `tool_use` 终态后即可立即续接，无须等待旧 HTTP 流清理完成。

网关的路由粘滞身份不再兼任执行互斥键。活动执行由独立键管理，工具结果仅匹配同一身份下唯一的待处理 ID 集合；未知、重复或有歧义的 ID 返回 `400 invalid_tool_result`，不启动新任务或重放旧任务。同一实际执行仍由锁保护，重复的在途工具续接不能并行写入同一 ACP 进程。HTTP 后继也保留各自的工具分支和目标，不因并发重新选回 SeatMux。

这表示**不人为限制独立执行数量**，不是承诺无限物理资源或厂商额度。现有超时、取消、账号策略、真实资源限制及原生工具权限继续有效。

纯 SeatMux 原生池可以没有 HTTP `providers` 和 HTTP alias，不需要填入虚构渠道来通过校验。`external_sub`、执行目标的 `provider: null`、账号引用和模型仍须满足现有 loader 约束；有 HTTP 目标时仍必须提供其实际 provider。CLI 与 API 目标分离的公开参考包括 [OpenClaw CLI backends](https://github.com/openclaw/openclaw/blob/main/docs/gateway/cli-backends.md) 与 [llm-cli-gateway](https://github.com/verivus-oss/llm-cli-gateway/)；本次复用现有目标类型和验证器，不复制其实现或引入依赖。

响应开始前的 HTTP 断线也会取消并等待本次执行回收，不影响其他请求；内部以 `499 client_disconnected` 记录，不自动重派。只有实际收到 `http.disconnect` 才作断线判定；接收包装器自身异常会停用本次监视并记录诊断，不把未知连接状态伪装成已断开，不取消仍正常的执行。闲置会话过期时同步摘除映射，不能在异步清理已排队后再接受续接；正在续接的会话不被旧计时器终止。关闭操作共享同一清理任务，保留取消信号并等待进程及读取任务收尾。

## 离线回归

使用安装开发依赖的解释器，在仓库根运行：

```bash
python -m pytest -o addopts='' -q tests/test_native_concurrency.py tests/test_native_messages.py tests/test_request_disconnect.py
```

回归使用合成 SeatMux 进程，不访问厂商：覆盖三个同身份进程同时存活、乱序工具返回、错误身份拒绝、JSON/SSE、HTTP 后继与流式终态立即续接。流式交接前释放本轮锁；关闭旧流不得释放或删除已经开始的下一轮。

## 发布与回退

源码修复不等于运行中的安装已上线。按[本机统一入口](local-entry.md)构建新版本 wheel，在隔离环境验证安装包，再升级本实例已使用的工具环境并执行 `orchestra deploy --restart`；保留当前原生插件、账号、配置及账本。正常发布遵守活动原生会话检查，明确授权中断会话时也只操作本实例，不自动重放被中断的任务。旧网关和旧 staging 发布入口已经退役，不作为当前 Orchestra 的运行依赖或发布前提。代码回退使用保留的上一版 wheel，并经同一实例发布流程生效，不覆盖后续配置和用量记录。

原生协议兼容变更还可运行 `python scripts/verify_btw.py`：未修改的官方 CLI 经真实 HTTP/SSE 连接本次自有的合成后端。验证侧问先完成、主请求的进程与锁未被破坏、主请求随后完成且会话清空；不调用真实模型或重启已部署服务。只通过手写消息夹具不能证明新 CLI 的兼容性。
