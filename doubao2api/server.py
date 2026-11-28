"""FastAPI 应用：OpenAI 兼容端点。"""

from __future__ import annotations

import asyncio
import json
import logging
import platform
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .config import Settings, get_settings
from .credentials import (
    CredentialStore,
    load_or_create_api_key,
    load_or_create_device_identity,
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
from .upstream import RequestOptions, StreamEvent, UpstreamClient, UpstreamError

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
        )
        self.device_id, self.web_id = load_or_create_device_identity(
            settings.state_file, settings.device_id, settings.web_id
        )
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
        try:
            creds = state.credentials.get()
            health: Dict[str, Any] = {
                "status": "ok" if creds.ok else "degraded",
                "credentials": creds.summary(),
            }
        except Exception as exc:  # noqa: BLE001
            health = {"status": "error", "credentials": {}, "error": str(exc)}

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
            },
            "models": [model_object(spec) for spec in list_models()],
        }
        return JSONResponse(payload)

    @app.get("/healthz")
    async def healthz(request: Request) -> JSONResponse:
        state: AppState = ctx(request)
        try:
            creds = state.credentials.get()
            payload = {"status": "ok" if creds.ok else "degraded", "credentials": creds.summary()}
            code = 200 if creds.ok else 503
        except Exception as exc:  # noqa: BLE001
            payload = {"status": "error", "error": str(exc)}
            code = 503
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
                    state.upstream, prompt, spec, options, include_usage, body.get("model") or spec.name
                ),
                media_type="text/event-stream",
                headers=SSE_HEADERS,
            )

        return await _collect_response(
            state.upstream, prompt, spec, options, body.get("model") or spec.name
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
                async for event in state.upstream.stream(prompt, spec, options):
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
                yield b"data: [DONE]\n\n"

            return StreamingResponse(legacy_stream(), media_type="text/event-stream", headers=SSE_HEADERS)

        text, error = await _collect_text(state.upstream, prompt, spec, options)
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


async def _collect_text(
    upstream: UpstreamClient, prompt: str, spec: ModelSpec, options: RequestOptions
) -> tuple[str, Optional[UpstreamError]]:
    parts = []
    try:
        async for event in upstream.stream(prompt, spec, options):
            if event.kind == "error":
                return "", event.error
            if event.kind == "text":
                parts.append(event.text)
    except UpstreamError as exc:
        return "", exc
    return "".join(parts), None


async def _collect_response(
    upstream: UpstreamClient, prompt: str, spec: ModelSpec, options: RequestOptions, model_name: str
):
    parts = []
    reasoning_parts = []
    conversation_id = ""
    try:
        async for event in upstream.stream(prompt, spec, options):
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
    upstream: UpstreamClient,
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
        async for event in upstream.stream(prompt, spec, options):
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
