"""FastAPI 应用：OpenAI 兼容端点。"""

from __future__ import annotations

import asyncio
import json
import logging
import platform
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .accounts import STRATEGIES, AccountStore
from .config import Settings, get_settings
from .credentials import (
    CredentialStore,
    build_cookie_header,
    load_or_create_api_key,
    load_or_create_device_identity,
    parse_cookie_string,
)
from .models import (
    ModelSpec,
    list_models,
    resolve_model,
    resolve_reasoning_effort,
)
from .openai_api import (
    build_chunk,
    build_completion,
    error_body,
    messages_to_prompt,
    model_object,
    new_completion_id,
)
from .upstream import (
    RequestOptions,
    StreamEvent,
    UpstreamClient,
    UpstreamError,
    UpstreamSession,
)

log = logging.getLogger("doubao2api.server")

STATIC_DIR = Path(__file__).resolve().parent / "static"

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


class AppState:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # 鉴权是强制的：没配就生成一把并持久化
        self.api_key = load_or_create_api_key(settings.state_file, settings.api_key)
        settings.api_key = self.api_key
        self.credentials = CredentialStore(
            static_cookie=settings.cookie,
            user_data_dir=settings.user_data_dir or None,
            refresh_seconds=settings.cookie_refresh_seconds,
            cache_file=str(settings.state_file.parent / ".doubao2api-cookie-cache.json"),
        )
        self.device_id, self.web_id = load_or_create_device_identity(
            settings.state_file, settings.device_id, settings.web_id
        )
        # 多账号池；为空时自动退回本机客户端登录态
        self.accounts = AccountStore(settings.accounts_file, settings.account_strategy)
        self.upstream = UpstreamClient(
            settings, self.credentials, self.device_id, self.web_id
        )


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    # httpx 默认把整条 URL（含设备参数）打到 INFO，太吵
    logging.getLogger("httpx").setLevel(logging.WARNING)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        state = AppState(settings)
        app.state.ctx = state
        log.info("doubao2api %s 已启动", __version__)
        log.info("设备标识 device_id=%s web_id=%s", state.device_id, state.web_id)
        log.info(
            "鉴权已启用（Bearer %s…%s），面板在回环地址会自动取用；完整密钥：python run.py key",
            state.api_key[:11],
            state.api_key[-4:],
        )
        try:
            creds = state.credentials.get()
            if creds.ok:
                log.info("登录态就绪（%s）", creds.source)
            else:
                log.warning("登录态不完整，缺少: %s", ", ".join(creds.missing))
        except Exception as exc:  # noqa: BLE001
            log.warning("初始化登录态失败: %s", exc)
        pool = state.accounts.snapshot()
        if pool["total"]:
            log.info(
                "账号池：%d 个账号，%d 个可用，路由策略 %s",
                pool["total"],
                pool["usable"],
                pool["strategy"],
            )
        else:
            log.info("账号池为空，使用本机客户端登录态")
        try:
            yield
        finally:
            await state.upstream.aclose()

    app = FastAPI(
        title="doubao2api",
        version=__version__,
        description="把本机豆包客户端登录态封装成 OpenAI 兼容接口",
        lifespan=lifespan,
    )
    started_at = time.time()

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # ── 鉴权 ────────────────────────────────────────────────────────────
    async def require_auth(authorization: Optional[str] = Header(default=None)) -> None:
        # 鉴权强制开启：密钥在启动时解析（环境变量 → 状态文件，缺失则生成）
        expected = f"Bearer {settings.api_key}"
        if authorization != expected:
            raise HTTPException(status_code=401, detail="Invalid API key")

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        """把 HTTPException 转成 OpenAI 风格的错误体。"""
        if request.url.path.startswith("/v1"):
            kind = "auth" if exc.status_code == 401 else "bad_request"
            return JSONResponse(
                error_body(str(exc.detail), kind), status_code=exc.status_code
            )
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    def ctx(request: Request) -> AppState:
        return request.app.state.ctx

    # ── 面板与基础信息 ──────────────────────────────────────────────────
    @app.get("/", include_in_schema=False)
    async def index_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/info")
    async def info(request: Request) -> Dict[str, Any]:
        return {
            "service": "doubao2api",
            "version": __version__,
            "endpoints": [
                "GET /",
                "GET /v1/models",
                "POST /v1/chat/completions",
                "GET /healthz",
                "GET /api/overview",
                "GET /api/accounts",
            ],
            "models": len(list_models()),
            "auth_required": bool(settings.api_key),
        }

    @app.get("/api/panel-key", include_in_schema=False)
    async def api_panel_key(request: Request) -> JSONResponse:
        """面板自举：仅当服务监听回环且请求来自回环时返回密钥。"""
        loopback = ("127.0.0.1", "::1", "localhost")
        client_host = request.client.host if request.client else ""
        if settings.host not in loopback or client_host not in loopback:
            return JSONResponse(
                error_body("panel key is only served on loopback", "auth"), status_code=403
            )
        return JSONResponse({"api_key": settings.api_key})

    @app.get("/api/overview", dependencies=[Depends(require_auth)])
    async def api_overview(request: Request) -> JSONResponse:
        """面板用的只读快照：登录态 + 服务配置 + 模型目录（不含明文 Cookie）。"""
        state: AppState = ctx(request)
        pool = state.accounts.snapshot()
        try:
            creds = state.credentials.get()
            health: Dict[str, Any] = {
                "status": "ok" if creds.ok else "degraded",
                "credentials": creds.summary(),
            }
        except Exception as exc:  # noqa: BLE001
            health = {"status": "error", "credentials": {}, "error": str(exc)}

        # 客户端登录态读不到但账号池还能用：网关实际是可用的，别显示成故障
        if health["status"] != "ok" and pool["usable"]:
            health["status"] = "ok"
            health["credentials"] = {
                **health.get("credentials", {}),
                "ok": True,
                "source": "account-pool",
                "note": "本机客户端登录态读取失败（可能是豆包客户端正在写 Cookies），"
                f"当前走账号池的 {pool['usable']} 个可用账号",
            }

        uptime = int(time.time() - started_at)
        device_id = state.device_id or ""
        masked_device = (
            f"{device_id[:4]}…{device_id[-4:]}" if len(device_id) > 12 else "***"
        )
        payload = {
            "service": {
                "name": "doubao2api",
                "version": __version__,
                "python": platform.python_version(),
                "uptime_seconds": uptime,
                "uptime_human": _human_duration(uptime),
            },
            "health": health,
            "accounts": {
                "total": pool["total"],
                "usable": pool["usable"],
                "strategy": pool["strategy"],
                "known_credits": pool["known_credits"],
                "unfilled": pool["unfilled"],
            },
            "server": {
                "host": settings.host,
                "port": settings.port,
                "auth_required": bool(settings.api_key),
                "default_model": settings.default_model,
                "max_concurrency": settings.max_concurrency,
                "max_retries": settings.max_retries,
                "timeout": settings.timeout,
                "cookie_refresh_seconds": settings.cookie_refresh_seconds,
                "device_id_masked": masked_device,
                "account_strategy": pool["strategy"],
                "credits_probe": True,
            },
            "models": [model_object(spec) for spec in list_models()],
        }
        return JSONResponse(payload)

    # ── 账号池 ──────────────────────────────────────────────────────────
    @app.get("/api/accounts", dependencies=[Depends(require_auth)])
    async def api_accounts(request: Request) -> JSONResponse:
        """账号列表 + 路由策略 + 下一个会被选中的账号。"""
        payload = ctx(request).accounts.snapshot()
        payload["credits_probe"] = True
        return JSONResponse(payload)

    @app.post("/api/accounts", dependencies=[Depends(require_auth)])
    async def api_accounts_create(request: Request) -> JSONResponse:
        state: AppState = ctx(request)
        body = await _json_object(request)
        cookie = str(body.get("cookie") or "").strip()
        if not cookie:
            raise HTTPException(status_code=400, detail="cookie 不能为空")
        header, missing = build_cookie_header(parse_cookie_string(cookie))
        if missing:
            raise HTTPException(
                status_code=400, detail="cookie 缺少必需项: " + ", ".join(missing)
            )
        account = state.accounts.create(
            name=str(body.get("name") or ""),
            cookie=cookie,
            credits=_credits_of(body),
            device_id=str(body.get("device_id") or ""),
            web_id=str(body.get("web_id") or ""),
            note=str(body.get("note") or ""),
        )
        log.info("新增账号「%s」", account.name)
        return JSONResponse(account.summary(), status_code=201)

    @app.post("/api/accounts/import-client", dependencies=[Depends(require_auth)])
    async def api_accounts_import(request: Request) -> JSONResponse:
        """把本机豆包客户端的登录态存成一个账号。"""
        state: AppState = ctx(request)
        body = await _json_object(request)
        try:
            creds = state.credentials.get(force=True)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"读取本机登录态失败: {exc}")
        if not creds.ok:
            raise HTTPException(
                status_code=400, detail="本机登录态不完整: " + ", ".join(creds.missing)
            )
        account = state.accounts.create(
            name=str(body.get("name") or "本机客户端"),
            cookie=creds.cookie_header,
            credits=_credits_of(body),
            device_id=state.device_id,
            web_id=state.web_id,
            note=str(body.get("note") or "由本机客户端导入"),
        )
        log.info("导入本机账号「%s」", account.name)
        return JSONResponse(account.summary(), status_code=201)

    @app.put("/api/accounts/settings", dependencies=[Depends(require_auth)])
    async def api_accounts_settings(request: Request) -> JSONResponse:
        state: AppState = ctx(request)
        body = await _json_object(request)
        strategy = str(body.get("strategy") or "").strip()
        if not state.accounts.set_strategy(strategy):
            raise HTTPException(
                status_code=400, detail="strategy 只能是 " + " / ".join(STRATEGIES)
            )
        return JSONResponse(state.accounts.snapshot())

    @app.patch("/api/accounts/{account_id}", dependencies=[Depends(require_auth)])
    async def api_accounts_update(account_id: str, request: Request) -> JSONResponse:
        state: AppState = ctx(request)
        body = await _json_object(request)
        changes: Dict[str, Any] = {}
        for key in ("name", "cookie", "device_id", "web_id", "note", "status"):
            if key in body:
                changes[key] = body[key]
        if "cookie" in changes:
            header, missing = build_cookie_header(
                parse_cookie_string(str(changes["cookie"] or ""))
            )
            if missing:
                raise HTTPException(
                    status_code=400, detail="cookie 缺少必需项: " + ", ".join(missing)
                )
        if "credits" in body:
            changes["credits"] = _credits_of(body)
        account = state.accounts.update(account_id, **changes)
        if account is None:
            raise HTTPException(status_code=404, detail="账号不存在")
        return JSONResponse(account.summary())

    @app.post("/api/accounts/{account_id}/refresh", dependencies=[Depends(require_auth)])
    async def api_accounts_refresh(account_id: str, request: Request) -> JSONResponse:
        """查一次该账号的真实积分余额（豆包积分面板同款接口）。"""
        state: AppState = ctx(request)
        account = state.accounts.get(account_id)
        if account is None:
            raise HTTPException(status_code=404, detail="账号不存在")
        header, missing = account.header()
        if missing:
            return JSONResponse(
                {
                    "ok": False,
                    "credits": account.credits,
                    "message": "cookie 缺少必需项: " + ", ".join(missing),
                    "account": account.summary(),
                }
            )
        session = UpstreamSession(
            cookie_header=header,
            device_id=account.device_id or state.device_id,
            web_id=account.web_id or state.web_id,
            label=account.name,
            account_id=account.id,
        )
        try:
            result = await state.upstream.fetch_credits(session)
        except UpstreamError as exc:
            if exc.kind == "auth":
                state.accounts.mark_failure(account.id, exc)
            refreshed = state.accounts.get(account_id) or account
            return JSONResponse(
                {
                    "ok": False,
                    "credits": refreshed.credits,
                    "message": exc.message,
                    "account": refreshed.summary(),
                }
            )

        notes = []
        if result["pending_tasks"]:
            notes.append(f"待领取任务 {result['pending_tasks']} 个")
        if result["has_history"] is False:
            notes.append("从无积分记录")
        note = " · ".join(notes)
        updated = state.accounts.set_credits(account_id, result["credits"], note) or account
        return JSONResponse(
            {
                "ok": True,
                "credits": result["credits"],
                "pending_tasks": result["pending_tasks"],
                "has_history": result["has_history"],
                "message": note or "ok",
                "account": updated.summary(),
            }
        )

    @app.delete("/api/accounts/{account_id}", dependencies=[Depends(require_auth)])
    async def api_accounts_remove(account_id: str, request: Request) -> JSONResponse:
        state: AppState = ctx(request)
        if not state.accounts.delete(account_id):
            raise HTTPException(status_code=404, detail="账号不存在")
        return JSONResponse({"ok": True, "id": account_id})

    @app.get("/healthz")
    async def healthz(request: Request) -> JSONResponse:
        state: AppState = ctx(request)
        pool = state.accounts.snapshot()
        try:
            creds = state.credentials.get()
            payload = {"status": "ok" if creds.ok else "degraded", "credentials": creds.summary()}
            code = 200 if creds.ok else 503
        except Exception as exc:  # noqa: BLE001
            payload = {"status": "error", "error": str(exc)}
            code = 503
        if payload["status"] != "ok" and pool["usable"]:
            payload = {
                "status": "ok",
                "credentials": {"ok": True, "source": "account-pool", "usable": pool["usable"]},
                "note": payload.get("error") or "本机登录态不可用，走账号池",
            }
            code = 200
        return JSONResponse(payload, status_code=code)

    # ── 模型列表 ────────────────────────────────────────────────────────
    @app.get("/v1/models", dependencies=[Depends(require_auth)])
    async def v1_models() -> Dict[str, Any]:
        return {"object": "list", "data": [model_object(spec) for spec in list_models()]}

    @app.get("/v1/models/{model_id}", dependencies=[Depends(require_auth)])
    async def v1_model(model_id: str) -> JSONResponse:
        for spec in list_models():
            if spec.name == model_id:
                return JSONResponse(model_object(spec))
        return JSONResponse(error_body(f"model not found: {model_id}", "bad_request"), status_code=404)

    # ── 对话补全 ────────────────────────────────────────────────────────
    @app.post("/v1/chat/completions", dependencies=[Depends(require_auth)])
    async def v1_chat_completions(
        request: Request,
        x_doubao_conversation_id: Optional[str] = Header(default=None),
    ):
        state: AppState = ctx(request)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(error_body("invalid JSON body", "bad_request"), status_code=400)
        if not isinstance(body, dict):
            return JSONResponse(error_body("body must be a JSON object", "bad_request"), status_code=400)

        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return JSONResponse(error_body("messages is required", "bad_request"), status_code=400)

        prompt = messages_to_prompt(messages)
        if not prompt.strip():
            return JSONResponse(error_body("empty prompt", "bad_request"), status_code=400)

        spec = resolve_model(body.get("model"), settings.default_model)
        reasoning_effort = resolve_reasoning_effort(
            body.get("reasoning_effort"), spec.reasoning_effort
        )
        conversation_id = (
            x_doubao_conversation_id
            or (body.get("metadata") or {}).get("conversation_id")
            or body.get("conversation_id")
            or ""
        )
        options = RequestOptions(
            bot_id=settings.bot_id,
            conversation_id=str(conversation_id),
            reasoning_effort=reasoning_effort,
        )

        stream = bool(body.get("stream"))
        include_usage = bool((body.get("stream_options") or {}).get("include_usage"))

        if stream:
            return StreamingResponse(
                _stream_response(
                    state, prompt, spec, options, include_usage, body.get("model") or spec.name
                ),
                media_type="text/event-stream",
                headers=SSE_HEADERS,
            )

        return await _collect_response(
            state, prompt, spec, options, body.get("model") or spec.name
        )

    # ── 旧版 completions（简单兼容） ─────────────────────────────────────
    @app.post("/v1/completions", dependencies=[Depends(require_auth)])
    async def v1_completions(request: Request):
        state: AppState = ctx(request)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(error_body("invalid JSON body", "bad_request"), status_code=400)
        prompt = body.get("prompt")
        if isinstance(prompt, list):
            prompt = "\n".join(str(p) for p in prompt)
        prompt = str(prompt or "")
        if not prompt.strip():
            return JSONResponse(error_body("prompt is required", "bad_request"), status_code=400)
        spec = resolve_model(body.get("model"), settings.default_model)
        options = RequestOptions(
            bot_id=settings.bot_id,
            reasoning_effort=resolve_reasoning_effort(body.get("reasoning_effort"), spec.reasoning_effort),
        )
        completion_id = "cmpl-" + new_completion_id().split("-", 1)[1]
        created = int(time.time())

        if body.get("stream"):
            async def legacy_stream() -> AsyncIterator[bytes]:
                try:
                    async for event in _events_with_failover(state, prompt, spec, options):
                        if event.kind == "error":
                            yield _sse({"error": error_body(event.error.message, event.error.kind, event.error.code)})
                            yield b"data: [DONE]\n\n"
                            return
                        if event.kind == "text":
                            yield _sse(
                                {
                                    "id": completion_id,
                                    "object": "text_completion",
                                    "created": created,
                                    "model": spec.name,
                                    "choices": [{"index": 0, "text": event.text, "finish_reason": None}],
                                }
                            )
                        elif event.kind == "done":
                            yield _sse(
                                {
                                    "id": completion_id,
                                    "object": "text_completion",
                                    "created": created,
                                    "model": spec.name,
                                    "choices": [{"index": 0, "text": "", "finish_reason": "stop"}],
                                }
                            )
                except UpstreamError as exc:
                    yield _sse({"error": error_body(exc.message, exc.kind, exc.code)})
                yield b"data: [DONE]\n\n"

            return StreamingResponse(legacy_stream(), media_type="text/event-stream", headers=SSE_HEADERS)

        text, error = await _collect_text(state, prompt, spec, options)
        if error is not None:
            return JSONResponse(
                error_body(error.message, error.kind, error.code), status_code=error.http_status
            )
        return {
            "id": completion_id,
            "object": "text_completion",
            "created": created,
            "model": spec.name,
            "choices": [{"index": 0, "text": text, "finish_reason": "stop"}],
        }

    return app


# ── 内部实现 ────────────────────────────────────────────────────────────────


def _human_duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} 秒"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} 分 {sec} 秒"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} 小时 {minutes} 分"
    days, hours = divmod(hours, 24)
    return f"{days} 天 {hours} 小时"


def _sse(payload: Dict[str, Any]) -> bytes:
    return ("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8")


async def _json_object(request: Request) -> Dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    return body


def _credits_of(body: Dict[str, Any]) -> Optional[int]:
    value = body.get("credits")
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="credits 必须是数字")


def _sessions(state: AppState) -> List[UpstreamSession]:
    """按路由策略排出本轮要尝试的账号；账号池为空时退回本机客户端。"""
    sessions: List[UpstreamSession] = []
    for account in state.accounts.candidates():
        header, missing = account.header()
        if missing:
            log.warning("账号「%s」cookie 缺少 %s，跳过", account.name, ", ".join(missing))
            continue
        sessions.append(
            UpstreamSession(
                cookie_header=header,
                device_id=account.device_id,
                web_id=account.web_id,
                label=account.name,
                account_id=account.id,
            )
        )
    if sessions:
        return sessions

    try:
        creds = state.credentials.get()
    except Exception as exc:  # noqa: BLE001
        log.warning("读取本机登录态失败: %s", exc)
        return []
    if not creds.ok:
        return []
    return [
        UpstreamSession(
            cookie_header=creds.cookie_header,
            device_id=state.device_id,
            web_id=state.web_id,
            label="本机客户端",
        )
    ]


async def _events_with_failover(
    state: AppState, prompt: str, spec: ModelSpec, options: RequestOptions
) -> AsyncIterator[StreamEvent]:
    """带账号切换的事件流。

    已经吐出正文之后就不能换号了（下游已收到半截内容），所以先缓冲事件，
    直到出现第一个正文/思考增量才「提交」；提交前的 auth / 风控 / 频控错误
    会换下一个账号重试。
    """
    sessions = _sessions(state)
    if not sessions:
        raise UpstreamError(
            "没有可用账号：请在面板「账号」页添加，或先登录豆包客户端", kind="auth"
        )

    last_error: Optional[UpstreamError] = None
    for index, session in enumerate(sessions):
        buffered: List[StreamEvent] = []
        committed = False
        error: Optional[UpstreamError] = None
        try:
            async for event in state.upstream.stream(
                prompt, spec, options, session=session
            ):
                if event.kind == "error":
                    error = event.error
                    break
                if not committed:
                    buffered.append(event)
                    if event.kind in ("text", "reasoning"):
                        # 一旦有正文就记成功：下游可能拿到 body_end 就断开流
                        if session.account_id:
                            state.accounts.mark_success(session.account_id)
                        committed = True
                        for item in buffered:
                            yield item
                        buffered = []
                    continue
                yield event
        except asyncio.CancelledError:
            raise
        except UpstreamError as exc:
            error = exc

        if error is None:
            for item in buffered:
                yield item
            if session.account_id and not committed:
                state.accounts.mark_success(session.account_id)
            return

        last_error = error
        if session.account_id:
            state.accounts.mark_failure(session.account_id, error)
        switchable = (
            not committed
            and index + 1 < len(sessions)
            and error.kind in ("auth", "risk", "rate")
        )
        if not switchable:
            raise error
        log.warning(
            "账号「%s」调用失败（%s），切换到下一个账号", session.label, error.message
        )

    if last_error is not None:
        raise last_error


async def _collect_text(
    state: AppState, prompt: str, spec: ModelSpec, options: RequestOptions
) -> tuple[str, Optional[UpstreamError]]:
    parts = []
    try:
        async for event in _events_with_failover(state, prompt, spec, options):
            if event.kind == "error":
                return "", event.error
            if event.kind == "text":
                parts.append(event.text)
    except UpstreamError as exc:
        return "", exc
    return "".join(parts), None


async def _collect_response(
    state: AppState, prompt: str, spec: ModelSpec, options: RequestOptions, model_name: str
):
    parts = []
    reasoning_parts = []
    conversation_id = ""
    try:
        async for event in _events_with_failover(state, prompt, spec, options):
            if event.kind == "error":
                return JSONResponse(
                    error_body(event.error.message, event.error.kind, event.error.code),
                    status_code=event.error.http_status,
                )
            if event.kind == "text":
                parts.append(event.text)
            elif event.kind == "reasoning":
                reasoning_parts.append(event.text)
            elif event.kind in ("meta", "body_end", "done") and event.state is not None:
                conversation_id = event.state.conversation_id or conversation_id
            # end_type=1 时正文已完整，无需等建议阶段（实测可省 2~3 秒）
            if event.kind == "body_end":
                break
    except UpstreamError as exc:
        return JSONResponse(error_body(exc.message, exc.kind, exc.code), status_code=exc.http_status)

    content = "".join(parts)
    result = build_completion(
        completion_id=new_completion_id(),
        model=model_name,
        content=content,
        reasoning="".join(reasoning_parts),
        prompt_text=prompt,
        conversation_id=conversation_id,
    )
    response = JSONResponse(result)
    if conversation_id:
        response.headers["x-doubao-conversation-id"] = conversation_id
    return response


async def _stream_response(
    state: AppState,
    prompt: str,
    spec: ModelSpec,
    options: RequestOptions,
    include_usage: bool,
    model_name: str,
) -> AsyncIterator[bytes]:
    completion_id = new_completion_id()
    created = int(time.time())

    # 首个 chunk 带 role
    yield _sse(
        build_chunk(
            completion_id=completion_id,
            model=model_name,
            created=created,
            delta={"role": "assistant", "content": ""},
        )
    )

    text_parts = []
    try:
        async for event in _events_with_failover(state, prompt, spec, options):
            if event.kind == "text":
                text_parts.append(event.text)
                yield _sse(
                    build_chunk(
                        completion_id=completion_id,
                        model=model_name,
                        created=created,
                        delta={"content": event.text},
                    )
                )
            elif event.kind == "reasoning":
                yield _sse(
                    build_chunk(
                        completion_id=completion_id,
                        model=model_name,
                        created=created,
                        delta={"reasoning_content": event.text},
                    )
                )
            elif event.kind == "error":
                yield _sse(error_body(event.error.message, event.error.kind, event.error.code))
                yield b"data: [DONE]\n\n"
                return
            elif event.kind in ("body_end", "done"):
                # 正文已完整（end_type=1）即可收尾，不必等建议/流结束
                yield _sse(
                    build_chunk(
                        completion_id=completion_id,
                        model=model_name,
                        created=created,
                        delta={},
                        finish_reason="stop",
                    )
                )
                if include_usage:
                    from .openai_api import build_usage

                    usage_chunk = build_chunk(
                        completion_id=completion_id,
                        model=model_name,
                        created=created,
                        delta={},
                    )
                    usage_chunk["choices"] = []
                    usage_chunk["usage"] = build_usage(prompt, "".join(text_parts))
                    yield _sse(usage_chunk)
                break
    except UpstreamError as exc:
        yield _sse(error_body(exc.message, exc.kind, exc.code))
        yield b"data: [DONE]\n\n"
        return
    except asyncio.CancelledError:
        raise

    yield b"data: [DONE]\n\n"


app = create_app()
