"""FastAPI 门面。

客户端连接本实例登记的 Messages/Responses 入口；实际地址由 orchestra url 提供。
渠道和会话路由留在网关，不能从旧端口或客户端设置反推部署目标。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from .config import GatewayConfig
from .control import order_states, run_loop
from .dashboard import get_dashboard_html
from .engine import Gateway, GatewayError
from .events import notifier_report
from .model_management import (
    ModelCandidateStore,
    ModelConfigError,
    running_snapshot,
)
from .providers import PROTOCOL_ANTHROPIC, PROTOCOL_OPENAI, PROTOCOL_RESPONSES


class _ClosingStreamingResponse(StreamingResponse):
    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                close = getattr(self.body_iterator, "aclose", None)
                if close is not None:
                    await close()


async def _inference_json(request: Request):
    # 与 Request.json() 相同的解码器，但不让请求对象在上游等待期间同时挂住原始字节和对象树。
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
    return json.loads(raw)


async def _handle_until_disconnect(request: Request, operation):
    """响应开始前也监听断线，只取消并等待本次执行的异步收尾。"""
    execution = asyncio.create_task(operation)

    async def disconnected():
        try:
            while (await request.receive())["type"] != "http.disconnect":
                pass
        except Exception:  # noqa: BLE001 — 监视器故障不能取消健康请求，诊断不包含接收正文
            # 接收包装器失败不等于调用方已断开；停用本次监视，不取消仍健康的执行。
            logging.getLogger(__name__).warning("request disconnect observer unavailable")
            await asyncio.Event().wait()

    observer = asyncio.create_task(disconnected())
    returned = False
    try:
        done, _ = await asyncio.wait((execution, observer), return_when=asyncio.FIRST_COMPLETED)
        if observer in done:
            raise GatewayError(499, "client_disconnected", "调用方已断开；本次执行已取消，不会重放")
        result = await execution
        returned = True
        return result
    finally:
        for task in (execution, observer):
            if not task.done():
                task.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(execution, observer, return_exceptions=True)
            # 断线可能与原生流创建同时发生，未交给响应对象的流仍由本次请求回收。
            if not returned and not execution.cancelled() and execution.exception() is None:
                result = execution.result()
                if result.stream is not None:
                    await result.stream.aclose()


def ascii_header(value: str | None) -> str:
    """HTTP 头只能是 latin-1。

    诊断信息里有中文，直接塞进头会让 starlette 在 encode 时抛
    UnicodeEncodeError —— 一个「调试用」的字段反过来把正常响应打挂。
    所以头里只放 ASCII 机器码，人话走 JSON body 和日志。
    """
    return (value or "").encode("ascii", "replace").decode("ascii")


def error_body(protocol: str, status: int, code: str, message: str) -> dict:
    """按各家的错误形状返回 —— 客户端库要能正常解析。"""
    if protocol in {PROTOCOL_OPENAI, PROTOCOL_RESPONSES}:
        return {
            "error": {
                "message": message,
                "type": code,
                "code": code,
                "param": None,
            }
        }
    return {
        "type": "error",
        "error": {"type": code, "message": message},
    }


log = logging.getLogger("orchestra.official")

# AgentOS 可选归因头 → ledger 字段名。只追踪，不授权、不改路由。
# 值必须**整串**匹配安全字符集；⛔ 不 strip 后接受 —— 那等于把坏值改写成另一个值。
_AGENTOS_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_AGENTOS_HEADERS: dict[str, str] = {
    "x-agentos-project-id": "project_id",
    "x-agentos-mission-id": "mission_id",
    "x-agentos-task-id": "task_id",
    "x-agentos-run-id": "run_id",
    "x-agentos-role": "role",
}


def _request_error(
    protocol: str, status: int, code: str, message: str, request_id: str,
    headers: dict[str, str] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> JSONResponse:
    """错误响应和服务日志共用网关 request id；日志不收集请求/错误正文。"""
    diagnostic_code = (code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", code)
                       else "unclassified_error")
    logging.getLogger(__name__).warning(
        "gateway_request_failed request_id=%s protocol=%s status=%s code=%s",
        request_id, protocol, status, diagnostic_code,
    )
    out = {"x-gateway-request-id": request_id}
    if headers:
        out.update(headers)
    body = error_body(protocol, status, code, message)
    if diagnostics is not None:
        body["error"].update(diagnostics)
    return JSONResponse(
        body,
        status_code=status,
        headers=out,
    )


async def _official_refresh_loop(gw: Gateway) -> None:
    """周期性拉官方额度。⛔ 循环体自己吞异常：额度端点挂了是**降级**，不是停机。

    `OfficialUsageError` 在 `gw.refresh_official_quota()` 内部已经逐账号转成结果词，
    这里兜的是它自己没预料到的（比如 event loop 层面的错误），只留痕不抛。
    """
    interval = max(30.0, gw.cfg.control.official_refresh_s)
    while True:
        try:
            res = await gw.refresh_official_quota()
            if res:
                log.info("官方额度刷新：%s", "; ".join(f"{k}={v}" for k, v in res.items()))
        except asyncio.CancelledError:
            raise
        except Exception:      # noqa: BLE001 —— 见 docstring
            log.exception("官方额度刷新失败（按无读数继续）")
        await asyncio.sleep(interval)


def create_app(
    cfg: GatewayConfig,
    ledger_path: str | Path,
    model_candidate_path: str | Path | None = None,
    execution_policy_path: str | Path | None = None,
) -> FastAPI:
    gw = Gateway(cfg, ledger_path)
    # 候选模型手动增删：默认对应 GW 仓库的 staging/providers.candidate.yaml；
    # 测试可注入临时路径，旧调用（两个参数）保持逐位兼容。
    model_store = ModelCandidateStore(model_candidate_path, cfg.source_path)
    # 运行配置在进程生命周期内不变（网关不热加载 YAML）⇒ 只算一次快照。
    model_running = running_snapshot(cfg)
    from .codex_auth import CodexAuth
    from .execution_policy import load_policy
    from .official_auth import OfficialAuth

    official_auth = OfficialAuth()
    codex_auth = CodexAuth()
    execution_policy = load_policy(execution_policy_path)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # 控制循环跑在**普通线程**里（不是 asyncio 任务）：它是同步的 SQLite 读 +
        # 可能阻塞的 notify-send/HTTP 推送，放进事件循环会直接卡住请求。
        # 循环体自己吞异常并留痕，⛔ 巡检失败不许把服务带下去。
        stop = threading.Event()
        worker = threading.Thread(
            target=run_loop, args=(gw.control, stop), name="orchestra-control", daemon=True
        )
        worker.start()
        # 官方额度刷新跑在**事件循环里**（它是 async 的 HTTP GET，与请求路径共用
        # 按渠道复用的 client）。首轮立刻跑一次：进程重启后 `_official` 是空的，
        # 而它是内存态 —— 不立刻拉一次，重启后会有一段时间按「无读数」跑。
        official_task = asyncio.create_task(_official_refresh_loop(gw))
        try:
            yield
        finally:
            official_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await official_task
            stop.set()
            worker.join(timeout=2.0)
            await official_auth.close()
            await codex_auth.close()
            gw.events.close()
            await gw.aclose()

    app = FastAPI(title="orchestra", version="0.1.0", lifespan=lifespan)
    app.state.gateway = gw
    app.state.official_auth = official_auth
    app.state.codex_auth = codex_auth
    app.state.execution_policy = execution_policy
    from importlib.metadata import version as distribution_version
    deployment_runtime_version = distribution_version("orchestra-harness")

    @app.middleware("http")
    async def dashboard_no_cache(request, call_next):
        response = await call_next(request)
        if request.method in ("GET", "HEAD") and (request.url.path in ("/", "/dashboard") or request.url.path.startswith("/admin/")):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/admin/external-sub")
    async def admin_external_sub():
        from .external_sub import external_status

        return await asyncio.to_thread(external_status, cfg.external_sub)

    # ------------------------------------------------------------ 渠道启停
    # 对外契约（前端独立接线）：
    #   GET  /admin/providers                 -> {providers:[{id,disabled,enabled,adapter,models}]}
    #   PUT  /admin/providers/{provider_id}   <- {"disabled": <严格 bool>}
    # 停用状态持久化在现有 SQLite 账本里（默认无行 = 启用），不重写任何 YAML。

    def _provider_payload(spec) -> dict:
        disabled = gw.ledger.is_provider_disabled(spec.id)
        return {
            "id": spec.id,
            "disabled": disabled,
            "enabled": not disabled,
            "adapter": spec.adapter,
            "models": sorted(spec.models),
        }

    @app.get("/admin/providers")
    async def admin_providers():
        """渠道列表 + 人工启停状态（只含非机密元数据）。

        `id` 一律取 `ProviderSpec.id`（真实 provider id），⛔ 不是账本键/quota_key：
        同一账号的多条协议腿共用账本键，用它当渠道 id 会把两条腿合成一条。
        """
        return {"providers": [_provider_payload(spec) for spec in cfg.providers.values()]}

    @app.put("/admin/providers/{provider_id:path}")
    async def admin_provider_update(provider_id: str, request: Request):
        """人工启用/停用单个渠道；勾选（disabled=true）= 停用。

        安全约束：
          · 浏览器跨源写入一律 403（Origin 存在且 ≠ 本请求 origin）；
          · 必须 application/json（拒绝 text/plain 伪装的表单 JSON）；
          · body 只能是 {"disabled": <bool>}，坏类型/坏字段 422 且不落库；
          · 未知 id 404；先校验后写入。
        """
        rejection = _write_rejection(request)
        if rejection is not None:
            return rejection
        try:
            body: Any = await request.json()
        except Exception:
            return JSONResponse({"detail": "请求体不是合法 JSON"}, status_code=422)
        if (
            not isinstance(body, dict)
            or set(body.keys()) != {"disabled"}
            or not isinstance(body.get("disabled"), bool)
        ):
            return JSONResponse(
                {"detail": "请求体必须是 {\"disabled\": <bool>}"}, status_code=422
            )
        spec = cfg.providers.get(provider_id)
        if spec is None:
            return JSONResponse(
                {"detail": f"未知 provider: {provider_id}"}, status_code=404
            )
        gw.ledger.set_provider_disabled(provider_id, body["disabled"])
        return _provider_payload(spec)

    # ------------------------------------------------------------ 候选模型增删
    # 对外契约（前端独立接线）：
    #   GET    /admin/model-config        -> {revision, running, candidate, diff, ...}
    #   POST   /admin/model-config        <- {"provider","model","alias","revision"}
    #   DELETE /admin/model-config        <- {"provider","model","revision"}
    #   PUT    /admin/model-config/pools  <- {"pool","targets","revision"}
    # 写只落到 staging 候选；运行中的 cfg 与生产 YAML 都不动 ⇒ 保存 ≠ 热生效。
    # 响应只含 provider id / 模型名 / alias 目标，⛔ 不返回 raw config、base_url、
    # 环境变量内容或账号。文件路径不能由请求指定。

    def _write_rejection(request: Request):
        """与 /admin/providers 相同的同源 + 严格 JSON 保护。"""
        origin = request.headers.get("origin")
        if origin is not None:
            expected = str(request.base_url).rstrip("/")
            if origin.rstrip("/") != expected:
                return JSONResponse({"detail": "跨源写入被拒绝"}, status_code=403)
        content_type = request.headers.get("content-type", "")
        if content_type.split(";", 1)[0].strip().lower() != "application/json":
            return JSONResponse(
                {"detail": "要求 Content-Type: application/json"}, status_code=415
            )
        return None

    @app.get("/admin/deployment")
    async def admin_deployment(request: Request):
        # 设置诊断包含宿主路径；只允许本机读取，浏览器不会获得配置正文或密钥。
        rejection = _auth_guard(request)
        if rejection is not None:
            return rejection
        from .deployment import describe
        from .service import default_home

        home = Path(cfg.source_path).parent if cfg.source_path else default_home()
        sessions = gw.native_messages.sessions
        count = sum(bool(getattr(session, "pending", None))
                    or getattr(session, "lock", asyncio.Lock()).locked()
                    or (getattr(session, "process", None) is not None
                        and session.process.returncode is None)
                    for session in sessions.values())
        return await asyncio.to_thread(describe, home, cfg=cfg, active_native_sessions=count,
                                       runtime_version=deployment_runtime_version)

    @app.get("/admin/model-config")
    async def admin_model_config():
        try:
            return await asyncio.get_running_loop().run_in_executor(
                None, model_store.describe, model_running
            )
        except ModelConfigError as exc:
            return JSONResponse({"detail": exc.detail}, status_code=exc.status)

    async def _model_write(request: Request, keys: set[str], action):
        rejection = _write_rejection(request)
        if rejection is not None:
            return rejection
        try:
            body: Any = await request.json()
        except Exception:
            return JSONResponse({"detail": "请求体不是合法 JSON"}, status_code=422)
        if not isinstance(body, dict) or set(body.keys()) != keys:
            return JSONResponse(
                {"detail": f"请求体必须恰好包含 {sorted(keys)}"}, status_code=422
            )
        try:
            payload = await asyncio.get_running_loop().run_in_executor(
                None, action, body
            )
        except ModelConfigError as exc:
            return JSONResponse({"detail": exc.detail}, status_code=exc.status)
        # 成功响应只描述候选：published=false 是承重字段，前端据此显示
        # 「候选已保存，运行中未变」，⛔ 不能宣称热生效。
        payload.update(
            {
                "saved": True,
                "published": False,
                "notice": "候选已保存，运行中未变",
            }
        )
        return payload

    @app.put("/admin/model-config/native-bridge")
    async def admin_native_bridge(request: Request):
        return await _model_write(request, {"enabled", "revision"},
                                  lambda body: model_store.set_native_bridge(model_running, body["enabled"], body["revision"]))

    @app.post("/admin/model-config")
    async def admin_model_config_add(request: Request):
        return await _model_write(
            request,
            {"provider", "model", "alias", "revision"},
            lambda body: model_store.add(
                model_running,
                body["provider"],
                body["model"],
                body["alias"],
                body["revision"],
            ),
        )

    @app.delete("/admin/model-config")
    async def admin_model_config_delete(request: Request):
        return await _model_write(
            request,
            {"provider", "model", "revision"},
            lambda body: model_store.delete(
                model_running,
                body["provider"],
                body["model"],
                body["revision"],
            ),
        )

    @app.post("/admin/model-config/execution-targets")
    async def admin_execution_target_add(request: Request):
        return await _model_write(
            request, {"id", "target", "revision"},
            lambda body: model_store.add_execution_target(
                model_running, body["id"], body["target"], body["revision"],
            ),
        )

    @app.put("/admin/model-config/backend-plugins")
    async def admin_backend_plugin_candidate(request: Request):
        return await _model_write(request, {"plugin", "enabled", "revision"},
            lambda body: model_store.set_backend_plugin(model_running, body['plugin'], body['enabled'], body['revision']))

    @app.put("/admin/model-config/pools")
    async def admin_model_config_pools(request: Request):
        """整体替换一个角色池的有序成员序列（只写候选）。

        body 严格为 `{pool, targets, revision}`：
          · `pool` 只能是 agentos-superior / agentos-subordinate；
          · `targets` 是非空有序 `[{provider, model}]`，成员必须已在候选里登记；
          · `revision` 是 GET 得到的候选 sha256（CAS）。
        成功只代表候选保存，`published=false`；运行中配置不变。
        """
        return await _model_write(
            request,
            {"pool", "targets", "revision"},
            lambda body: model_store.replace_pool(
                model_running,
                body["pool"],
                body["targets"],
                body["revision"],
            ),
        )

    def _auth_guard(request: Request, *, write=False):
        # 登录可写入原生凭据，额外限制为本机同源；防止 DNS rebinding 和远端匿名启动。
        if (request.url.hostname not in {"127.0.0.1", "localhost", "::1"}
                or request.client is None or request.client.host not in {"127.0.0.1", "::1"}):
            return JSONResponse({"detail": "原生认证只允许本机访问；请从 localhost 打开渠道页面"}, status_code=403)
        if write:
            rejection = _write_rejection(request)
            if rejection is not None:
                return rejection
            if request.headers.get("origin", "").rstrip("/") != str(request.base_url).rstrip("/"):
                return JSONResponse({"detail": "认证操作要求明确的同源 Origin"}, status_code=403)
        return None

    async def _auth_action(request: Request, keys, action):
        rejection = _auth_guard(request, write=True)
        if rejection is not None:
            return rejection
        from .official_auth import AuthFlowError
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) != keys:
                return JSONResponse({"detail": "认证请求字段无效"}, status_code=422)
            return await action(body)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"detail": str(exc) if isinstance(exc, AuthFlowError) else "认证请求格式无效"},
                                status_code=exc.status if isinstance(exc, AuthFlowError) else 422)

    @app.post("/admin/official-auth/status")
    async def official_auth_status(request: Request):
        return await _auth_action(request, set(), lambda _: official_auth.status())

    @app.post("/admin/official-auth/login")
    async def official_auth_login(request: Request):
        return await _auth_action(request, set(), lambda _: official_auth.start())

    @app.get("/admin/official-auth/sessions/{session_id}")
    async def official_auth_session(session_id: str, request: Request):
        rejection = _auth_guard(request)
        if rejection is not None:
            return rejection
        from .official_auth import AuthFlowError
        try:
            return official_auth.get(session_id)
        except AuthFlowError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.post("/admin/official-auth/sessions/{session_id}/reply")
    async def official_auth_reply(session_id: str, request: Request):
        async def reply(body):
            return official_auth.reply(session_id, body["reply"])
        return await _auth_action(request, {"reply"}, reply)

    @app.delete("/admin/official-auth/sessions/{session_id}")
    async def official_auth_cancel(session_id: str, request: Request):
        return await _auth_action(request, set(), lambda _: official_auth.cancel(session_id))

    @app.post("/admin/codex-auth/status")
    async def codex_auth_status(request: Request):
        return await _auth_action(request, set(), lambda _: codex_auth.status())

    @app.post("/admin/codex-auth/login")
    async def codex_auth_login(request: Request):
        async def start(body):
            if body['mode'] not in ('browser', 'device'):
                from .official_auth import AuthFlowError

                raise AuthFlowError(422, "Codex 登录 mode 必须是 browser 或 device")
            return await codex_auth.start(device=body['mode'] == 'device')
        return await _auth_action(request, {'mode'}, start)

    @app.get("/admin/codex-auth/sessions/{session_id}")
    async def codex_auth_session(session_id: str, request: Request):
        rejection = _auth_guard(request)
        if rejection is not None:
            return rejection
        from .official_auth import AuthFlowError

        try:
            return codex_auth.get(session_id)
        except AuthFlowError as exc:
            return JSONResponse({'detail': str(exc)}, status_code=exc.status)

    @app.delete("/admin/codex-auth/sessions/{session_id}")
    async def codex_auth_cancel(session_id: str, request: Request):
        return await _auth_action(request, set(), lambda _: codex_auth.cancel(session_id))

    async def _dispatch(request: Request, protocol: str):
        # ⛔ 只信自己生成的 ID：HTTP 客户端给的 x-gateway-request-id 一律忽略。
        request_id = uuid.uuid4().hex
        try:
            body: Any = await _inference_json(request)
        except Exception:
            return _request_error(
                protocol, 400, "invalid_request", "请求体不是合法 JSON", request_id
            )
        if not isinstance(body, dict):
            return _request_error(
                protocol, 400, "invalid_request", "请求体必须是 JSON object", request_id
            )

        headers = {k.lower(): v for k, v in request.headers.items()}
        context: dict[str, str] = {}
        for header, field_name in _AGENTOS_HEADERS.items():
            raw = headers.get(header)
            if raw is None:
                # 完全缺失 = 普通请求，保持既有行为成功。
                continue
            if _AGENTOS_ID_RE.fullmatch(raw) is None:
                return _request_error(
                    protocol, 400, "invalid_request",
                    f"{header} 只允许 [A-Za-z0-9_.:-] 且长度 1..128",
                    request_id,
                )
            context[field_name] = raw

        try:
            # query 必须一路带到出站 URL：Claude Code 发的是
            # `POST /v1/messages?beta=true`，丢掉它不报错，只是上游的 beta 能力
            # 悄悄不生效（形如「某个功能没了」而不是「出错」）。
            result = await _handle_until_disconnect(request, gw.handle(
                protocol, body, headers, request.url.query,
                request_id=request_id,
                request_context=context,
            ))
        except GatewayError as exc:
            err_headers = (
                {"retry-after": str(int(exc.retry_after_s))}
                if exc.retry_after_s else None
            )
            # 对外呈现与内部控制分类分离；仅接受引擎证明的纯本地等待超时。
            local_cooldown = (
                exc.status == 429 and exc.code == "account_unavailable"
                and exc.diagnostic_code == "local_account_cooldown"
                and exc.source == "gateway" and exc.upstream_attempted is False
            )
            diagnostics = (
                {"diagnostic_code": exc.diagnostic_code, "source": exc.source,
                 "upstream_attempted": False}
                if local_cooldown else None
            )
            return _request_error(
                protocol, exc.status,
                exc.diagnostic_code if local_cooldown else exc.code,
                exc.message, request_id,
                headers=err_headers, diagnostics=diagnostics,
            )

        out_headers = {
            "x-gateway-request-id": request_id,
            "x-gateway-provider": ascii_header(result.provider_id),
            "x-gateway-model": ascii_header(result.model),
            "x-gateway-reason": ascii_header(result.decision_reason),
        }
        if result.account is not None:
            out_headers["x-gateway-account"] = ascii_header(result.account)
        # 旧 x-run-id 继续回显兼容；身份归因本身只认 x-agentos-run-id。
        run_id = headers.get("x-agentos-run-id") or headers.get("x-run-id")
        if run_id:
            out_headers["x-agentos-run-id"] = ascii_header(run_id)
        if result.stream is not None:
            return _ClosingStreamingResponse(
                result.stream, media_type="text/event-stream", headers=out_headers
            )
        return JSONResponse(result.body, status_code=result.status, headers=out_headers)

    @app.post("/v1/messages")
    async def messages(request: Request):
        return await _dispatch(request, PROTOCOL_ANTHROPIC)

    @app.post("/v1/messages/count_tokens")
    async def count_tokens(request: Request):
        """提供 Anthropic SDK 的本地 token 预估，避免能力探测落到 404。"""
        try:
            body: Any = await request.json()
        except Exception:
            return JSONResponse(
                error_body(PROTOCOL_ANTHROPIC, 400, "invalid_request", "请求体不是合法 JSON"),
                status_code=400,
            )
        if not isinstance(body, dict):
            return JSONResponse(
                error_body(PROTOCOL_ANTHROPIC, 400, "invalid_request", "请求体必须是 JSON object"),
                status_code=400,
            )
        # Gateway.inspect() 使用与准入一致的 chars/4 保守估计；它同时加了
        # max_tokens 的输出预算，这里减掉该预算，只返回输入 token 数。
        try:
            _caps, estimated_total = gw.inspect(body, PROTOCOL_ANTHROPIC)
            estimated_output = float(body.get("max_tokens") or 1024)
            input_tokens = max(1, int(round(estimated_total - estimated_output)))
        except (AttributeError, TypeError, ValueError, OverflowError):
            # 与生成入口保持一致：输入错误不是网关故障，也不回显原始字段值。
            return JSONResponse(
                error_body(PROTOCOL_ANTHROPIC, 400, "invalid_request", "请求字段类型非法"),
                status_code=400,
            )
        return {"input_tokens": input_tokens}

    @app.post("/v1/responses")
    async def responses(request: Request):
        return await _dispatch(request, PROTOCOL_RESPONSES)

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        return await _dispatch(request, PROTOCOL_OPENAI)

    @app.get("/v1/models")
    async def models():
        """OpenAI 形状的模型清单 —— **列别名**，⛔ 不列上游真名。

        为什么要它：客户端普遍拿 `/v1/models` 判「这个端点有什么可用」，
        本机方案管理器（`scheme`）的「检测模型」按钮也走它；缺了它就只能手填映射。
        ⛔ **只列别名** —— 别名是模型解析的**唯一**入口（`cfg.candidates`）。
        把上游真名（`gpt-5.6-luna` 之类）一起列出去，客户端照着发会得到
        `400 未知 model alias`：一个「看起来更全、实际不能用」的清单比没有更坏。
        """
        return {
            "object": "list",
            "data": [
                {
                    "id": name,
                    "object": "model",
                    "created": 0,
                    "owned_by": "orchestra",
                }
                for name in sorted(set(cfg.aliases) | set(cfg.groups) | set(cfg.model_pools))
            ],
        }

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "providers": sorted(cfg.providers)}

    @app.get("/admin/quota")
    async def admin_quota():
        """额度看板：每个 provider 每个窗口的读数**与它的来源**。

        ⚠️ 看板里 `source` 是承重字段：
          · `official_api`          —— 渠道声明的官方 usage / CPA Management API 百分比（权威）
          · `official_unavailable`  —— 该渠道声明了官方端点但此刻**没有读数**，
                                      此时 used=0/headroom=1.0 是「不约束」的意思，⛔ 不是「满额度」
          · `local_ledger`          —— 没有官方端点的渠道，仍是本地账本估计
        """
        return {
            "providers": gw.quota.dashboard(),
            "account_pools": gw.account_pools(),
            "missing_keys": cfg.missing_keys(),
            "official": {
                "last_refresh_at": gw.official_last_refresh,
                "last_refresh_age_s": (
                    None if gw.official_last_refresh is None
                    else round(time.time() - gw.official_last_refresh, 1)
                ),
                "refresh_s": cfg.control.official_refresh_s,
                "stale_after_s": cfg.control.official_stale_s,
                "admit_max_percent": cfg.control.admit_max_percent,
                "per_account": gw.official_status,
            },
        }

    @app.post("/admin/quota/refresh")
    async def admin_quota_refresh():
        """手动拉一轮官方额度（不耗额度、不写账本）。返回本轮逐账号结果词。

        顺带执行一轮 CPA 账号镜像（和定时循环同一路径）。
        """
        return {"refresh": await gw.refresh_official_quota()}

    @app.get("/admin/cpa-accounts")
    async def admin_cpa_accounts():
        """CPA 账号镜像状态：每组的 status / 手工 / 发现 / 实际生效 prefix。

        ⛔ 只返回 prefix，不返回认证文件名（Codex 文件名里有邮箱）。
        `effective` 才是本轮请求真正可选的集合；`dropped` 是已被 CPA 删除/
        禁用而剔除的手工项。
        """
        return {"groups": gw.cpa_accounts_snapshot()}

    @app.get("/v1/execution-targets")
    async def execution_targets():
        from .execution_catalog import execution_catalog

        return JSONResponse(execution_catalog(cfg, source="running"), headers={"Cache-Control": "no-store"})

    @app.get("/admin/backends")
    async def admin_backend_catalog():
        from .backend_plugins import backend_catalog

        return {"backends": backend_catalog(cfg), "manages_external_services": False}

    @app.get("/admin/execution-policy")
    async def admin_execution_policy():
        return {"policy": execution_policy.public(), "source": "explicit_file" if execution_policy_path else "builtin",
                "applies_to": "Orchestra CLI 显式加载的策略与本页计划；HTTP 模型代理不承接完整任务超时"}

    @app.get("/admin/sub-dispatch")
    async def admin_sub_dispatch(harness: str | None = None, host_channel: str | None = None):
        from .dispatch import dispatch_plan, ordered_targets

        order = ordered_targets(cfg, harness=harness, host_channel=host_channel, policy=execution_policy)
        return {"order": order, "executed": False,
                "targets": [dispatch_plan(cfg.execution_targets[target_id], harness=harness,
                                          host_channel=host_channel, policy=execution_policy) for target_id in order]}

    @app.get("/admin/sub-admission")
    def admin_sub_admission():
        """只读启动前准入，不执行 CLI、不刷额度、不预留额度或半开探针。"""
        pool = cfg.model_pools.get("agentos-subordinate", ())
        targets = {}
        now = time.time()
        for target_id in pool:
            target = cfg.execution_targets[target_id]
            if target.native_session_only:
                eligible, reason = None, "由官方 CLI 在实际派工前检查原生认证；此处不执行或预留"
            elif target.provider is None:
                eligible, reason = None, "由 SeatMux run auto 刷新官方快照并原子选择"
            else:
                spec = cfg.providers[target.provider]
                eligible, reason = gw.router.task_admission(spec, spec.models[target.model], now)
            targets[target_id] = {"target": target.to_dict(), "eligible": eligible, "reason": reason}
        return {"pool": list(pool), "targets": targets, "generation_verified": False}

    @app.get("/admin/health")
    async def admin_health():
        return {
            "breakers": gw.breaker.health(),
            "sessions": gw.affinity.snapshot(),
            "active_cache_domains": gw.affinity.active_domains(),
            "stats": gw.stats(),
        }

    @app.get("/admin/requests")
    async def admin_requests(request: Request):
        """请求尝试流水（只读，沿用既有 admin 面，不新增认证体系）。

        过滤参数与 `Ledger.request_records` 一致：project_id / run_id / task_id，
        可选 limit（默认 100，范围 1..1000）。值不安全或 limit 非法一律 400。
        """
        raw_limit = request.query_params.get("limit")
        if raw_limit is None:
            limit = 100
        else:
            # 先卡长度再 int()：超长数字串也会让 int() 抛 ValueError，
            # 不能让这类恶意 limit 变成未捕获的 500。
            if not re.fullmatch(r"[0-9]{1,4}", raw_limit):
                return JSONResponse(
                    {"error": "invalid_request",
                     "message": "limit 必须是 1..1000 的整数"},
                    status_code=400,
                )
            limit = int(raw_limit)
        try:
            rows = gw.ledger.request_records(
                project_id=request.query_params.get("project_id"),
                run_id=request.query_params.get("run_id"),
                task_id=request.query_params.get("task_id"),
                limit=limit,
            )
        except (TypeError, ValueError) as exc:
            return JSONResponse(
                {"error": "invalid_request", "message": str(exc)},
                status_code=400,
            )
        return {"requests": rows}

    @app.get("/admin/lifecycle")
    async def admin_lifecycle():
        """生命周期看板：每个渠道的状态词 + 两个谓词 + 池容量 + 预测 + 最近事件。

        `snapshot()` 走的是**读**路径，⛔ 不调 breaker.allow()（那会吃掉半开探针，
        见 lifecycle._breaker_open）。所以这个接口随便刷都不会影响路由。
        """
        # snapshot() 里有同步 SQLite 读；放进默认线程池，别占着事件循环
        snap = await asyncio.get_running_loop().run_in_executor(None, gw.control.snapshot)
        snap["providers"] = order_states(snap["providers"])
        snap["notifiers"] = notifier_report(gw.notifiers, gw.notifier_skipped)
        snap["control"] = {
            "drain_headroom": gw.control.control.drain_headroom,
            "recover_headroom": gw.control.control.recover_headroom,
            "tick_s": gw.control.control.tick_s,
            "pool_capacity_low": gw.control.control.pool_capacity_low,
            "recovery_min_dwell_s": gw.control.control.recovery_min_dwell_s,
            "recovery_check_interval_s": gw.control.control.recovery_check_interval_s,
        }
        return snap

    @app.get("/admin/models")
    async def admin_models():
        return {
            "aliases": {
                name: [
                    {"provider": p.id, "model": m.name, "capabilities": sorted(m.capabilities)}
                    for p, m in cfg.candidates(name)
                ]
                for name in cfg.aliases
            }
        }

    @app.get("/", response_class=HTMLResponse)
    @app.get("/channels", response_class=HTMLResponse)
    async def channels():
        from importlib.resources import files

        return HTMLResponse(
            files("orchestra").joinpath("web/channels.html").read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                     "X-Frame-Options": "DENY",
                     "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                                "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
                                                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"},
        )

    @app.get("/dashboard", response_class=HTMLResponse)
    async def dashboard():
        """提供 Antigravity / Proxy / Claude 风格的前端仪表盘。"""
        return HTMLResponse(content=get_dashboard_html(), status_code=200)

    return app
