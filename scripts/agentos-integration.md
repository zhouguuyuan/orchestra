# GET /admin/requests

只读查看网关的请求尝试流水（`request_attempts`）。**每条上游尝试一行**：
一次客户端请求因 failover 打了多个 provider 时会有多行，它们共享同一个
`request_id`；不同 provider / model / status 如实记录。

该接口沿用既有 admin 面，不新增认证体系，也不改变额度结算与路由。

## 可选关联协议

客户端可携带以下头；完全缺失时仍是独立的普通网关请求，不需要安装 AgentOS：

| HTTP 头 | 含义 |
| --- | --- |
| `x-agentos-project-id` | 已登记项目身份 |
| `x-agentos-mission-id` | Mission 身份 |
| `x-agentos-task-id` | Task 身份 |
| `x-agentos-run-id` | 本次 fresh 执行身份 |
| `x-agentos-role` | 调用方声明的执行角色 |

这些值只用于关联，**不授予权限、不证明真实模型、不改变选路**，也不转发给上游。实际 provider/model 来自网关选中的渠道和模型。`x-gateway-request-id` 由网关自产，不接受客户端覆盖；`x-session-id` 继续服务于会话粘滞，不等同于 run 身份。

## 查询参数

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `project_id` | 否 | 精确过滤 AgentOS project id |
| `run_id` | 否 | 精确过滤 AgentOS run id |
| `task_id` | 否 | 精确过滤 AgentOS task id |
| `limit` | 否 | 返回条数，默认 `100`，范围 `1..1000` |

过滤值只接受安全标识字符 `[A-Za-z0-9_.:-]`、长度 `1..128`；参数化查询，
不拼 SQL。`limit` 必须是十进制整数。任何非法值返回 `400`。

结果按 `ts` 倒序（同一时刻按流水 `id` 倒序）。

## 响应

```json
{
  "requests": [
    {
      "id": "本次尝试的流水 id",
      "request_id": "网关为一次客户端请求生成的 uuid4 hex",
      "project_id": "proj-a",
      "mission_id": null,
      "task_id": null,
      "run_id": "run-1",
      "role": "worker",
      "ts": 1793625239.067765,
      "payload": {
        "request_id": "…",
        "provider": "plan_a",
        "model": "claude-opus-4-6",
        "status": 200,
        "error_class": "ok",
        "usage": {"input_tokens": 3, "output_tokens": 2, "cache_read_tokens": 0, "cache_write_tokens": 0},
        "usage_known": true,
        "amount": 5.0,
        "session_id": "sess-…",
        "alias": "smart",
        "reason": "plan",
        "project_id": "proj-a",
        "run_id": "run-1",
        "role": "worker",
        "ts": 1793625239.067765
      }
    }
  ]
}
```

`payload.usage` 为 `null` 且 `payload.usage_known` 为 `false` 表示该次尝试
**没有拿到上游 usage**（例如传输失败或流里没有终态 usage）；这不是零消耗，
额度结算仍按既有算法执行，本接口不改写任何零值或 quota 结果。

## 错误

```json
{"error": "invalid_request", "message": "limit 必须在 1..1000"}
```

状态码 `400`。不存在的过滤条件返回空数组，不是错误。

## 说明

- `request_id` 由网关生成，HTTP 客户端自报的 `x-gateway-request-id` 被忽略。
- 同一次客户端请求的所有重试共享该 `request_id`。
- AgentOS 归因头缺失时字段为 `null`，普通请求行为不变。
- `payload.amount` 是现有网关配额算法的计量值，不是货币账单，也不证明真实费用。未知 usage 不补成已测得的零。
- 持久写入失败会记录带 request ID 的警告，不把缺失流水冒称已有证据，也不因此中断正常模型响应。

## 使用与加载边界

```bash
curl --noproxy '*' -sS --get http://127.0.0.1:8000/admin/requests \
  --data-urlencode project_id=orchestra \
  --data-urlencode run_id=实际执行的run-id \
  --data-urlencode limit=100
```

该功能必须由运行进程加载新代码后才能使用；源码更新、隔离测试通过与生产服务生效是不同状态。本次用户级 AgentOS 安装**不重启现有网关服务**，也不覆盖用户级的独立脏网关副本。若当前进程仍运行旧版本，应将加载新网关版本作为单独的服务操作，不用返回空值或旧 `/admin/health` 记录冒充新流水。

运行聚焦离线验证：

```bash
# 在源仓根执行；明确两条包路径，避免误加载另一份已安装网关。
PYTHONPATH="$PWD:$PWD/AgentOS/orchestra" \
  AgentOS/orchestra/.venv/bin/python -m pytest -q \
  AgentOS/orchestra/tests/test_agentos_correlation.py \
  AgentOS/orchestra/tests/test_request_records.py \
  AgentOS/tests/test_user_host_gateway_integration.py
```

项目批量运行仍通过 `scripts/batch_runner.py`，一次不超过三个测试文件并使用资源熔断。
