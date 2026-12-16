"""FastAPI facade.

Clients connect to the Messages and Responses endpoints reported by orchestra url.
Routing stays in the gateway; old ports and client settings do not identify the deployment.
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
    """Watch disconnects before response start; cancel and await only this execution’s cleanup."""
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
            raise GatewayError(499, "client_disconnected", "Caller disconnected; this execution was cancelled and will not be replayed")
        result = await execution
        returned = True
        return result
    finally:
        for task in (execution, observer):
            if not task.done():
                task.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(execution, observer, return_exceptions=True)
            # Disconnect may race native-stream creation; this request owns streams not yet passed to a response.
            if not returned and not execution.cancelled() and execution.exception() is None:
                result = execution.result()
                if result.stream is not None:
                    await result.stream.aclose()


def ascii_header(value: str | None) -> str:
    """HTTP headers support latin-1 only.

    Non-ASCII diagnostic text in a header makes Starlette encoding raise
    UnicodeEncodeError, turning optional diagnostics into a failed response.
    Keep ASCII machine codes in headers and human-readable details in JSON bodies and logs.
    """
    return (value or "").encode("ascii", "replace").decode("ascii")


def error_body(protocol: str, status: int, code: str, message: str) -> dict:
    """Return each provider’s error shape so client libraries can parse it."""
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

# Optional AgentOS attribution headers map to ledger fields; tracking only, never authorization or routing.
# Match the entire safe character set; do not strip invalid values into a different accepted identity.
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
    """Correlate errors by request ID without logging request or error bodies."""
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
    """Refresh official quota periodically. Failures degrade quota readings rather than stop the service.

    `OfficialUsageError` Within `gw.refresh_official_quota()` results are already normalized per account;
    unexpected failures such as event-loop errors are logged here without propagation.
    """
    interval = max(30.0, gw.cfg.control.official_refresh_s)
    while True:
        try:
            res = await gw.refresh_official_quota()
            if res:
                log.info("Official quota refresh: %s", "; ".join(f"{k}={v}" for k, v in res.items()))
        except asyncio.CancelledError:
            raise
        except Exception:      # noqa: BLE001 — see docstring
            log.exception("Official quota refresh failed; continuing without a reading")
        await asyncio.sleep(interval)


def create_app(
    cfg: GatewayConfig,
    ledger_path: str | Path,
    model_candidate_path: str | Path | None = None,
    execution_policy_path: str | Path | None = None,
) -> FastAPI:
    gw = Gateway(cfg, ledger_path)
    # Manual candidate edits default to staging/providers.candidate.yaml in the gateway repository.
    # Tests may inject a temporary path; existing two-argument calls stay compatible.
    model_store = ModelCandidateStore(model_candidate_path, cfg.source_path)
    # Runtime configuration is immutable for the process lifetime; compute its snapshot once.
    model_running = running_snapshot(cfg)
    from .codex_auth import CodexAuth
    from .execution_policy import load_policy
    from .official_auth import OfficialAuth

    official_auth = OfficialAuth()
    codex_auth = CodexAuth()
    execution_policy = load_policy(execution_policy_path)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # The control loop runs in an ordinary thread, not an asyncio task: synchronous SQLite reads
        # and potentially blocking notify-send/HTTP notifications must not block request handling.
        # Log loop failures without taking the service down.
        stop = threading.Event()
        worker = threading.Thread(
            target=run_loop, args=(gw.control, stop), name="orchestra-control", daemon=True
        )
        worker.start()
        # Official quota refresh uses async HTTP GET on the event loop and shares per-channel
        # clients with requests. Refresh immediately after restart because `_official` is empty
        # and in-memory; otherwise the service initially runs without official readings.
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
    from .deployment import install_source
    deployment_runtime_version = install_source()["build"]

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

    # ------------------------------------------------------------ Channel controls
    # Public contract consumed independently by the frontend:
    #   GET  /admin/providers                 -> {providers:[{id,disabled,enabled,adapter,models}]}
    #   PUT  /admin/providers/{provider_id}   <- {"disabled": <strict bool>}
    # Persist disabled state in the existing SQLite ledger; missing row means enabled. Never rewrite YAML.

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
        """Channel list and manual enabled state, with non-secret metadata only.

        `id` Always use `ProviderSpec.id`(the actual provider ID), never the ledger key/quota_key:
        protocol legs for one account share a ledger key; using it as channel ID merges distinct legs.
        """
        return {"providers": [_provider_payload(spec) for spec in cfg.providers.values()]}

    @app.put("/admin/providers/{provider_id:path}")
    async def admin_provider_update(provider_id: str, request: Request):
        """Manually enable/disable a channel; checked (disabled=true) means disabled.

        Safety constraints:
          - Reject cross-origin browser writes with 403 when Origin differs from this request origin;
          - Require application/json, rejecting form-like JSON disguised as text/plain;
          - The body must be {"disabled": <bool>}; invalid types/fields return 422 without a database write;
          - Unknown IDs return 404; validate before writing.
        """
        rejection = _write_rejection(request)
        if rejection is not None:
            return rejection
        try:
            body: Any = await request.json()
        except Exception:
            return JSONResponse({"detail": "Request body is not valid JSON"}, status_code=422)
        if (
            not isinstance(body, dict)
            or set(body.keys()) != {"disabled"}
            or not isinstance(body.get("disabled"), bool)
        ):
            return JSONResponse(
                {"detail": "Request body must be {\"disabled\": <bool>}"}, status_code=422
            )
        spec = cfg.providers.get(provider_id)
        if spec is None:
            return JSONResponse(
                {"detail": f"Unknown provider: {provider_id}"}, status_code=404
            )
        gw.ledger.set_provider_disabled(provider_id, body["disabled"])
        return _provider_payload(spec)

    # ------------------------------------------------------------ Candidate model edits
    # Public contract consumed independently by the frontend:
    #   GET    /admin/model-config        -> {revision, running, candidate, diff, ...}
    #   POST   /admin/model-config        <- {"provider","model","alias","revision"}
    #   DELETE /admin/model-config        <- {"provider","model","revision"}
    #   PUT    /admin/model-config/pools  <- {"pool","targets","revision"}
    # Write only staging candidates; runtime cfg and production YAML are unchanged. Saving is not hot reload.
    # Responses expose provider IDs, model names and alias targets, never raw config, base_url,
    # environment contents or accounts. Requests cannot choose file paths.

    def _write_rejection(request: Request):
        """Same-origin and strict-JSON protection shared with /admin/providers."""
        origin = request.headers.get("origin")
        if origin is not None:
            expected = str(request.base_url).rstrip("/")
            if origin.rstrip("/") != expected:
                return JSONResponse({"detail": "Cross-origin write rejected"}, status_code=403)
        content_type = request.headers.get("content-type", "")
        if content_type.split(";", 1)[0].strip().lower() != "application/json":
            return JSONResponse(
                {"detail": "Content-Type: application/json required"}, status_code=415
            )
        return None

    @app.get("/admin/deployment")
    async def admin_deployment(request: Request):
        # Setup diagnostics contain host paths; local reads only, without configuration bodies or keys in the browser.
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
                                       runtime_version=deployment_runtime_version, runtime_url=str(request.base_url).rstrip('/'))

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
            return JSONResponse({"detail": "Request body is not valid JSON"}, status_code=422)
        if not isinstance(body, dict) or set(body.keys()) != keys:
            return JSONResponse(
                {"detail": f"Request body must contain exactly {sorted(keys)}"}, status_code=422
            )
        try:
            payload = await asyncio.get_running_loop().run_in_executor(
                None, action, body
            )
        except ModelConfigError as exc:
            return JSONResponse({"detail": exc.detail}, status_code=exc.status)
        # Successful responses describe candidates only; published=false makes the frontend report
        # a saved candidate with unchanged runtime, never an applied runtime change.
        payload.update(
            {
                "saved": True,
                "published": False,
                "notice": "Candidate saved; runtime unchanged",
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
        """Replace the ordered members of one role pool in the candidate only.

        The body must be exactly `{pool, targets, revision}`:
          · `pool` must be agentos-superior / agentos-subordinate;
          · `targets` is a nonempty ordered `[{provider, model}]`whose members must already exist in the candidate;
          · `revision` is the candidate sha256 returned by GET for CAS.
        Success means only that the candidate was saved,`published=false`; runtime configuration is unchanged.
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
        # Login may write native credentials; require local same-origin access against DNS rebinding and remote starts.
        if (request.url.hostname not in {"127.0.0.1", "localhost", "::1"}
                or request.client is None or request.client.host not in {"127.0.0.1", "::1"}):
            return JSONResponse({"detail": "Native authentication requires local access; open the channel page from localhost"}, status_code=403)
        if write:
            rejection = _write_rejection(request)
            if rejection is not None:
                return rejection
            if request.headers.get("origin", "").rstrip("/") != str(request.base_url).rstrip("/"):
                return JSONResponse({"detail": "Authentication actions require an explicit same-origin Origin"}, status_code=403)
        return None

    async def _auth_action(request: Request, keys, action):
        rejection = _auth_guard(request, write=True)
        if rejection is not None:
            return rejection
        from .official_auth import AuthFlowError
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) != keys:
                return JSONResponse({"detail": "Invalid authentication request fields"}, status_code=422)
            return await action(body)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"detail": str(exc) if isinstance(exc, AuthFlowError) else "Invalid authentication request format"},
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

                raise AuthFlowError(422, "Codex login mode must be browser or device")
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
        # Trust only generated IDs; ignore HTTP client x-gateway-request-id values.
        request_id = uuid.uuid4().hex
        try:
            body: Any = await _inference_json(request)
        except Exception:
            return _request_error(
                protocol, 400, "invalid_request", "Request body is not valid JSON", request_id
            )
        if not isinstance(body, dict):
            return _request_error(
                protocol, 400, "invalid_request", "Request body must be a JSON object", request_id
            )

        headers = {k.lower(): v for k, v in request.headers.items()}
        context: dict[str, str] = {}
        for header, field_name in _AGENTOS_HEADERS.items():
            raw = headers.get(header)
            if raw is None:
                # A missing header means an ordinary request with unchanged behavior.
                continue
            if _AGENTOS_ID_RE.fullmatch(raw) is None:
                return _request_error(
                    protocol, 400, "invalid_request",
                    f"{header} Only [A-Za-z0-9_.:-] with length 1..128 is allowed",
                    request_id,
                )
            context[field_name] = raw

        try:
            # Preserve query parameters in outbound URLs; Claude Code sends
            # `POST /v1/messages?beta=true` and dropping it silently disables upstream beta features
            # rather than producing an explicit error.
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
            # Separate public errors from internal control classification; accept only engine-proven local wait timeouts.
            local_cooldown = (
                exc.status == 429 and exc.code == "quota_exhausted"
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
        # Echo legacy x-run-id for compatibility; attribution uses only x-agentos-run-id.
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
        """Provide a local input-token estimate for SDK capability discovery instead of 404."""
        try:
            body: Any = await request.json()
        except Exception:
            return JSONResponse(
                error_body(PROTOCOL_ANTHROPIC, 400, "invalid_request", "Request body is not valid JSON"),
                status_code=400,
            )
        if not isinstance(body, dict):
            return JSONResponse(
                error_body(PROTOCOL_ANTHROPIC, 400, "invalid_request", "Request body must be a JSON object"),
                status_code=400,
            )
        # Gateway.inspect() uses the same conservative chars/4 admission estimate and includes
        # max_tokens output budget; subtract that budget to return input tokens only.
        try:
            _caps, estimated_total = gw.inspect(body, PROTOCOL_ANTHROPIC)
            estimated_output = float(body.get("max_tokens") or 1024)
            input_tokens = max(1, int(round(estimated_total - estimated_output)))
        except (AttributeError, TypeError, ValueError, OverflowError):
            # Match generation behavior: invalid inputs are not gateway faults, and raw values are not echoed.
            return JSONResponse(
                error_body(PROTOCOL_ANTHROPIC, 400, "invalid_request", "Invalid request field type"),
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
        """OpenAI-shaped model catalog exposing aliases only, never upstream names.

        Clients commonly use `/v1/models` for endpoint capability discovery;
        the local configuration manager’s` scheme` model-discovery button also uses it, otherwise requiring manual mappings.
        Expose aliases only: they are the sole model-resolution entry point (`cfg.candidates`).
        Exposing upstream names such as` gpt-5.6-luna` makes clients send them and receive
        `400 unknown model alias`; an apparently complete but unusable catalog is worse than none.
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
        """Quota dashboard: each provider/window reading and its source.

        On this dashboard, `source` is a critical field:
          · `official_api`          — declared official usage or CPA Management API percentage (authoritative)
          · `official_unavailable`  — an official endpoint is declared but currently has no reading;
                                      used=0/headroom=1.0 means unconstrained, not a full remaining quota
          · `local_ledger`          — channels without official endpoints retain local ledger estimates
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
        """Refresh official quota once without spending quota or writing the ledger; return per-account results.

        Also run one CPA account-mirroring pass through the scheduled path.
        """
        return {"refresh": await gw.refresh_official_quota()}

    @app.get("/admin/cpa-accounts")
    async def admin_cpa_accounts():
        """CPA mirror status: each group’s status, manual/discovered prefixes and effective selection.

        Return prefixes only, never authentication filenames that may contain email addresses.
        `effective` is the actual eligible set for this request; `dropped` contains manual entries removed because CPA deleted or
        disabled them.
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
                "applies_to": "Policy explicitly loaded by the Orchestra CLI and planned here; HTTP model proxying does not own full-task timeouts"}

    @app.get("/admin/sub-dispatch")
    async def admin_sub_dispatch(harness: str | None = None, host_channel: str | None = None):
        from .dispatch import dispatch_plan, ordered_targets

        order = ordered_targets(cfg, harness=harness, host_channel=host_channel, policy=execution_policy)
        return {"order": order, "executed": False,
                "targets": [dispatch_plan(cfg.execution_targets[target_id], harness=harness,
                                          host_channel=host_channel, policy=execution_policy) for target_id in order]}

    @app.get("/admin/sub-admission")
    def admin_sub_admission():
        """Read-only preflight: no CLI execution, quota refresh, quota reservation or half-open probe."""
        pool = cfg.model_pools.get("agentos-subordinate", ())
        targets = {}
        now = time.time()
        for target_id in pool:
            target = cfg.execution_targets[target_id]
            if target.native_session_only:
                eligible, reason = None, "The official CLI checks native authentication before actual dispatch; no execution or reservation here"
            elif target.provider is None:
                eligible, reason = None, "SeatMux run auto refreshes official snapshots and selects atomically"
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
        """Read-only request-attempt ledger through the existing admin surface, without a second authentication system.

        Filters match `Ledger.request_records` : project_id / run_id / task_id,
        with optional limit (default 100, range 1..1000). Unsafe values or invalid limits return 400.
        """
        raw_limit = request.query_params.get("limit")
        if raw_limit is None:
            limit = 100
        else:
            # Bound length before int(): oversized digit strings can also raise ValueError;
            # malicious limits must not become unhandled 500 responses.
            if not re.fullmatch(r"[0-9]{1,4}", raw_limit):
                return JSONResponse(
                    {"error": "invalid_request",
                     "message": "limit must be an integer in 1..1000"},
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
        """Lifecycle dashboard: channel states, two predicates, pool capacity, forecasts and recent events.

        `snapshot()` This is a read path; never call breaker.allow(), which consumes a half-open probe
        (see lifecycle._breaker_open). Refreshing this endpoint must not affect routing.
        """
        # snapshot() reads SQLite synchronously; use the default thread pool instead of blocking the event loop.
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
        """Serve the Antigravity / Proxy / Claude-style frontend dashboard."""
        return HTMLResponse(content=get_dashboard_html(), status_code=200)

    return app
