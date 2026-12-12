# 可选本机资源准入

Orchestra 0.1.6 为 CLI `task`、统一池/指定目标 `sub` 及旧 SeatMux `sub` 增加本机启动前资源准入。它解决多个终端同时启动托管任务时只各自看超时、没有共享并发计数的问题；不引入队列、不重放任务、不覆盖原生权限。默认全部关闭，既有任务不读写资源登记。

## 从一份显式策略开始

在自己选择的路径保存 YAML，例如 `/path/to/resource-policy.yaml`：

```yaml
max_concurrent_tasks: 2
min_available_memory_mb: 2048
max_load_per_cpu: 1.5
max_task_seconds: 600
```

这些值是示例，不是宿主推荐容量；应根据现场 CPU、可用内存、swap、负载与其他进程选择。可与既有 `allowed_channels/allowed_methods/prefer_same_harness` 合用。并发为 1–64 整数，内存为 1–1048576 MiB 整数，每 CPU 负载上限须大于 0 且不超过 100。布尔、null、非法类型和非有限数值拒绝；不需要的字段直接省略。

```bash
orchestra policy --file /path/to/resource-policy.yaml
# 只验证入口/策略；不会测资源、占槽、读任务或启动认证。
orchestra task --channel claude-native --cwd /path/to/project \
  --policy /path/to/resource-policy.yaml --plan

orchestra task --channel claude-native --cwd /path/to/project \
  --policy /path/to/resource-policy.yaml <<'TASK'
解释当前项目的测试入口，不修改文件。
TASK

orchestra sub --config /path/to/providers.yaml --cwd /path/to/project \
  --policy /path/to/resource-policy.yaml <<'TASK'
在已授权原生权限内处理本次任务；拒绝时停止，不换通道重放。
TASK
```

准备策略、目标、路径等已有预检仍先执行；读取完整 stdin 后才申请执行槽，避免等待用户输入占用并发。准入通过后，槽覆盖认证检查、池启动前选择、原生任务、超时/中断和自有进程清理。空任务或其他执行器预检失败可能短暂获得槽，但不启动任务。

控制台启动入口支持“执行策略文件（可选）”，对带空格/引号的路径进行 Shell 参数引用。浏览器只生成 `--policy=PATH`，不读取/保存本机文件、不自动将服务策略应用给另一个 CLI。策略面板从同一 `/admin/execution-policy` producer 展示资源字段；旧服务缺字段时明确显示未知，不假装已限制资源。

## 共享计数与边界

- 当前启用实现仅支持 **Linux**。内存读取 `/proc/meminfo` 的 `MemAvailable`（kB / 1024 转 MiB）；负载使用一分钟 `os.getloadavg()[0] / os.cpu_count()`。是宿主快照，不识别容器 cgroup 限额、不预留 RAM/CPU，也不监测在途资源增长。要求的指标缺失就拒绝，不用零或旧数据冒充。
- 参与准入的任务在同一 `ORCHESTRA_HOME/admission` 共享登记；默认根沿用 Orchestra 的 XDG 数据根。相同用户、相同根的不同终端/安装共享计数，故意改根会成为独立域。资源判断不读取凭据、模型池或业务任务内容。
- 启用任一资源字段即参与计数。采用当前任务及所有活动登记中**最严格的非空并发上限**；不能通过另一份更宽松策略超过已经活动的上限。完全未启用资源策略的任务不计数、不受该上限约束。
- 文件锁是协调机制而非 OS 沙箱。`gate.lock` 仅串行化很短的检查，竞争时立即返回 `resource_busy`；不存在等待任务队列。每次执行持有唯一 `.lease` 文件锁，目录不可被其他用户写入，登记不保存 prompt、账号或模型。未知登记、损坏活动数据或不可写目录保留错误，不接管用户文件。
- 正常结束、超时、中断或执行异常均释放本次登记；所有者进程退出后内核释放锁，下次检查回收失锁登记，无需 PID 猜测或心跳。**这只证明所有者锁释放，不证明 SIGKILL 后原生后代已退出。** 硬杀所有者、脱离托管生命周期的子进程、宿主 Agent/teammate、手工直接启动 CLI 和 HTTP 模型请求均不受完整生命周期计数保证；需要硬资源隔离时使用宿主容器/cgroup 等原生机制。
- `super` 直接 exec 原生客户端，资源字段不约束它；仅已有渠道/方式限制继续生效。`--plan`、`--status`、派工声明与查看策略不申请槽，也不能作为未来资源可用证明。

这是托管入口的可选前置判断，不改变原生认证、权限、工具循环、账号准入或费用政策。不得因拒绝而自动改策略、换根、账号、模型或渠道。所有者是 CLI 调用者；不再需要时省略资源字段即可停止参与，不修改原生配置，也不取消在途任务。不要手工删除活动锁文件。

## 真实结果与拒绝

拒绝返回 CLI exit 2、`status=error`、`executed=false` 和 `resource_admission.status=denied`，错误码为：

- `memory_pressure`：可用内存小于要求。
- `load_pressure`：每 CPU 一分钟负载高于上限。
- `concurrency_limit`：参与任务已达到本次有效上限。
- `resource_busy`：另一个启动前检查持有 gate。
- `resource_unavailable`：平台/指标/文件状态不可用，不能确认满足要求。

收据包含请求限制、测量时间、已有快照及必要计数；未测量字段不伪造。通过时附加 `resource_admission.status=admitted`；后续原生成功、失败、用量和诊断保持原样。`admitted` 不是任务成功或产物验收。回调开始后的异常不归类成“准入前未执行”，也不触发重放。默认未启用时执行结果格式不新增此字段。

## 复现与回退

```bash
python -m pytest tests/test_resource_admission.py tests/test_execution_policy.py tests/test_native_task.py -q
node --test tests/test_channel_console.mjs
```

测试使用真实本机子进程及合成 Gemini CLI，验证任务持槽期间第二次 CLI 请求拒绝、完成后释放、所有者退出后失锁回收、默认零状态写入、三条 Sub 执行路径、策略数值、内存/负载未知与错误不重放。没有真实模型/登录调用，合成响应不当业务成果证明。

设计复用标准库 [fcntl.flock](https://docs.python.org/3/library/fcntl.html) 与既有服务数据根，不引入第三方锁依赖或第二套调度服务。直接读取 GitHub filelock 候选源码路径返回 404，未据此复制实现；外部搜索额度限制仍未绕过。回退包前先结束自己管理的活动任务；旧版不认识新增策略字段会拒绝，请显式选择与其兼容的策略，而不是宣称旧版执行了资源限制。平台市场与已部署实例仍固定自己的版本，本轮不自动升级平台或旧网关。
