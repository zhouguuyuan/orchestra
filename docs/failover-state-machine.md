# 故障顺延与粘滞恢复

## 使用与观察

客户端仍使用原有端点、模型别名和 session，不需要人工把池顺序改回去。
优先级、有序池配置、额度与付费准入规则不变。

`/admin/health` 的 `sessions` 条目新增 `routing_state`：

| 状态 | 含义 | 下一步 |
| --- | --- | --- |
| `preferred` | 首选绑定，未被调用失败失效 | 健康则保持粘滞；失败转 `reselect` |
| `degraded` | 降级绑定，未被调用失败失效 | 健康则保持最小驻留；到期按检查间隔考察所有更前级 |
| `reselect` | 绑定对应的 provider 已发生调用失败 | 不再执行驻留保护，从候选起点重新择路；原绑定只保留审计信息 |

`preferred` 对普通非有序池表示未标记有序降级，不承诺它是该池最优评分候选。
`degraded` 是静态顺序标记，不能单独作为“健康”的判断；失败后仍保留该标记，
应结合 `routing_state` 查看。`age_s` / `dwell_age_s` 仍表示绑定年龄，不表示故障腿仍有驻留权。

新会话或重新择路都运行既有准入：能力、协议、人工停用、生命周期、额度、钱闸和熔断探针。
没有可准入腿时返回可解释的错误，而不是强行解除这些限制。

## 状态转换规则

1. **健康粘滞**：不进行 request-level 负载轮询，继续复用当前 cache domain。
2. **健康降级回切**：满 `recovery_min_dwell_s` 后，每隔
   `recovery_check_interval_s` 检查更靠前的可准入成员；失败检查不重置绑定驻留起点。
3. **当前腿调用发生渠道级失败**：在 `Router.on_error` 对 `RETRYABLE` 类别失效该 provider 的所有相关绑定。
   故障作用域与 provider 级熔断一致，其它 provider 的绑定不变。
   `invalid_request` / `empty_text` 是请求局部问题，不连坐其它会话。
   失效本身不等于耗尽或禁用；这些决定继续由错误分类、额度与熔断逻辑作出。
4. **故障顺延**：本圈排除已失败 provider，先尝试其它可准入腿。
   不因尚未达到熔断阈值就重新粘住失败腿。正常 Plan 全部落选后，原会话仍可按继续准入
   重选自己的 Plan（例如只余 5%、不接新会话的 DRAINING 腿）；这不恢复粘滞优先权，
   不解除本圈排除、真实额度耗尽、人工停用或熔断，新会话也不能借此进入。
5. **本圈耗尽**：对安全可重试的瞬时错误，按有界救援轮次退避后再检查准入，
   清除可重试腿的本圈排除；新圈从路由候选起点重新选择。
   鉴权失败、真实额度耗尽、本请求已确认的容量削峰不因此被重复撞击。
6. **仍然全灭**：达到本请求重试上限后诚实返回错误。最后失败绑定维持 `reselect`，
   后续请求继续重新检查候选；前级恢复后无需手动改池、清 affinity 或重启。
7. **重新选中恢复腿**：建立新绑定，重新计算本级驻留；正常健康请求再次享有缓存粘滞。
   其它会话的一次成功不会复活旧会话的失效绑定。

重试只发生在引擎仍能安全换腿的调用阶段；已向客户端发送的流不能在后台切腿重放。
这不是无限等待承诺：短暂抖动在本请求内有界重试，长时间额度耗尽等待真实 reset 或后续请求。
默认最多初始一圈加 `RESCUE_RETRIES=2` 圈救援；每圈每个 provider 至多调用一次。
`max_attempts <= 1` 保留单圈模式，仍能顺延其它候选，但不新增救援圈。
不再按 8 条腿截断一圈，避免长链反复重撞前缀而永远到不了健康末端。
腿间退避封顶为 `retry_backoff_s * 8`（默认 1.6 秒），救援圈之间按 0.5、1 秒退避。
真实熔断仍可能使后续圈没有可调用腿；此时不会强行撞冷却中的上游。

## 验证入口

在仓库根目录运行，每批不超过三个测试文件：

```bash
.venv/bin/python -m pytest -q tests/test_failover_binding.py tests/test_recovery_schedule.py tests/test_affinity_scope.py
.venv/bin/python -m pytest -q tests/test_failover_rounds.py tests/test_router.py tests/test_model_pools.py
.venv/bin/python -m pytest -q tests/test_gateway_e2e.py tests/test_failover_outage_e2e.py
.venv/bin/python -m pytest -q tests/test_empty_native_stream.py tests/test_cliproxy_gateway.py
```

新增回归覆盖逐腿全灭后前后级同时恢复、失败导致多会话绑定失效、其他会话成功不复活旧绑定、
末腿单独恢复后重新获得驻留、普通 tier 池从头恢复，以及请求多圈重试的顺序和边界。
原有驻留/恢复间隔、额度/熔断/人工停用和付费保护测试必须继续通过。

本轮运行日志和精确内容绑定保存在 `tmp/failover-state-20261119/`。
有限模型源码与检查结果在其 `model/` 下，模型使用两条腿、最多三圈，检查健康粘滞、
同圈不重复、调用准入、有界轮次、全灭后失效保留和无死锁。
模型抽象了真实等待时间、额度读数、并发和 SSE 传输；模型通过不能代替上述 Python 回归。
复现检查时使用独立 scratch 输出目录（需要官方 `tla2tools.jar` 与 Java）：

```bash
TLA2TOOLS=/path/to/tla2tools.jar JAVA=/usr/bin/java JAVA_TOOL_OPTIONS=-Xmx512m \
  /path/to/statechart/scripts/statechart \
  "$PWD/tmp/failover-state-20261119/model/Failover.tla" \
  --config "$PWD/tmp/failover-state-20261119/model/Failover.cfg" \
  --view "$PWD/tmp/failover-state-20261119/model/view.mjs" \
  --out /tmp/gateway-failover-recheck
```

## 设计取舍与回退

本轮先检索 LiteLLM 的 fallback / cooldown 设计作为复用候选：
<https://github.com/BerriAI/litellm>、<https://docs.litellm.ai/docs/routing>。
Exa 检索被服务额度限制，原生搜索因当前模型没有搜索能力失败；未据此声称已验证外部实现。
最终选择直接扩展现有 affinity、Router.on_error 与有界 rescue 机制，不引入新的状态机依赖，
也不建立第二份持久任务状态。

未修改生产配置，未部署或重启服务。回退应只撤销本轮的 failed/routing_state、错误失效接线和
引擎重试轮次改动，保留此前尚未提交的其它更改；不得整文件 reset 回 HEAD。
