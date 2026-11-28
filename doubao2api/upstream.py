"""豆包 /chat/completion 上游客户端与 SSE 解析。

协议要点（均为实测结论）：
  * 不需要 ``a_bogus`` / ``msToken`` 签名；设备面 query 只需成套自洽。
  * 鉴权靠 cookie；请求头 ``agw-js-conv: str`` 是 SSE 网关要求的固定值。
  * 正文增量来自三条互不重叠的通道，需全部拼接：
        CHUNK_DELTA.text
        STREAM_MSG_NOTIFY.content.content_block[block_type=10000]
        STREAM_CHUNK.patch_op[patch_object=1].patch_value.content_block[block_type=10000]
  * 思考过程是 ``block_type=10040`` 的 thinking_block（标题级文案）。
  * ``SSE_REPLY_END.end_type=1`` 表示正文已完整（附带 brief 预览串）；
    ``end_type=3`` 表示流真正结束。
  * 错误三支：HTTP 非 200、``gateway-error``、``STREAM_ERROR``。
"""

from __future__ import annotations

import asyncio
import codecs
import json
import logging
import random
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import httpx

from .config import Settings
from .credentials import CredentialStore
from .models import ModelSpec

log = logging.getLogger("doubao2api.upstream")

COMPLETION_PATH = "/chat/completion"
# 积分余额：豆包积分面板同款接口（需带设备面 query，POST 空 need_tasks）
CREDIT_PATH = "/commerce/benefit_supply/credit/get_credit_num_optional_tasks"

# 风控错误码
CODE_AUTH = 710012000
CODE_CAPTCHA = 710022004
CODE_RATE = 710022002

NO_RETRY_CODES = {CODE_AUTH, CODE_CAPTCHA}
RETRYABLE_CODES = {CODE_RATE}


# ── 错误类型 ────────────────────────────────────────────────────────────────


class UpstreamError(Exception):
    """上游错误。kind 决定映射到下游的 HTTP 状态。"""

    def __init__(self, message: str, kind: str = "upstream", code: Any = None):
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.code = code

    @property
    def http_status(self) -> int:
        return {
            "auth": 401,
            "risk": 503,
            "rate": 429,
            "upstream": 502,
            "transport": 502,
            "bad_request": 400,
        }.get(self.kind, 500)

    @property
    def retryable(self) -> bool:
        if isinstance(self.code, int) and self.code in NO_RETRY_CODES:
            return False
        if self.kind == "rate":
            return True
        return isinstance(self.code, int) and self.code in RETRYABLE_CODES


def _classify(code: Any, message: str) -> str:
    try:
        numeric = int(code)
    except (TypeError, ValueError):
        numeric = -1
    if numeric == CODE_AUTH or "user invalid" in message.lower():
        return "auth"
    if numeric == CODE_CAPTCHA:
        return "risk"
    if numeric == CODE_RATE:
        return "rate"
    return "upstream"


# ── 请求构造 ────────────────────────────────────────────────────────────────


@dataclass
class RequestOptions:
    bot_id: str
    conversation_id: str = ""
    reasoning_effort: str = "3"
    device_name: str = ""


@dataclass
class UpstreamSession:
    """一次调用用到的账号面信息（多账号池按此切换）。"""

    cookie_header: str
    device_id: str = ""
    web_id: str = ""
    label: str = ""
    account_id: str = ""


class UpstreamClient:
    """单账号豆包上游客户端。"""

    def __init__(
        self,
        settings: Settings,
        credentials: CredentialStore,
        device_id: str,
        web_id: str,
    ) -> None:
        self.settings = settings
        self.credentials = credentials
        self.device_id = device_id
        self.web_id = web_id
        self._semaphore = asyncio.Semaphore(settings.max_concurrency)
        self._client: Optional[httpx.AsyncClient] = None

    # -- HTTP 客户端 ---------------------------------------------------------
    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.settings.timeout, connect=30.0),
                follow_redirects=False,
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # -- 设备面 query -------------------------------------------------------
    def _build_query(self, device_id: str = "", web_id: str = "") -> str:
        s = self.settings
        device = device_id or self.device_id
        web = web_id or self.web_id
        pairs: List[Tuple[str, str]] = [
            ("aid", "582478"),
            ("real_aid", "582478"),
            ("channel", "win"),
            ("chromium_version", s.chromium_version),
            ("client_platform", "pc_client"),
            ("device_id", device),
            ("device_platform", "web"),
            ("doubao_device_platform", "desktop"),
            ("doubao_pc_version", s.pc_version),
            ("fp", "verify_" + device),
            ("language", "zh"),
            ("pc_version", s.pc_version),
            ("pkg_type", "release_version"),
            ("region", "CN"),
            ("runtime", "web"),
            ("runtime_version", s.runtime_version),
            ("samantha_web", "1"),
            ("sys_region", "CN"),
            ("tea_uuid", device),
            ("tz_name", "Asia/Shanghai"),
            ("use-olympus-account", "1"),
            ("version_code", "20800"),
            ("web_id", web),
            ("web_platform", "desktop"),
            ("web_tab_id", str(uuid.uuid4())),
        ]
        return "&".join(
            f"{key}={urllib.parse.quote(value, safe='')}" for key, value in pairs
        )

    def _user_agent(self) -> str:
        s = self.settings
        major = s.chromium_version.split(".")[0]
        return (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{s.chromium_version} Safari/537.36 "
            f"SamanthaDoubao/{s.pc_version}"
        ) if major else (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{s.chromium_version} Safari/537.36"
        )

    # -- 请求体 -------------------------------------------------------------
    def build_body(
        self, text: str, spec: ModelSpec, opts: RequestOptions, device_id: str = ""
    ) -> Dict[str, Any]:
        now_ms = int(time.time() * 1000)
        local_conv = f"local_{now_ms * 1000}"
        message_id = str(uuid.uuid4())
        block = {
            "block_type": 10000,
            "content": {
                "text_block": {
                    "text": text,
                    "icon_url": "",
                    "icon_url_dark": "",
                    "summary": "",
                },
                "pc_event_block": "",
            },
            "block_id": str(uuid.uuid4()),
            "parent_id": "",
            "meta_info": [],
            "append_fields": [],
        }

        body: Dict[str, Any] = {
            "client_meta": {
                "local_conversation_id": local_conv,
                "conversation_id": opts.conversation_id,
                "bot_id": opts.bot_id,
                "last_section_id": "",
                "last_message_index": None,
                "local_permissions": [
                    {"permission_name": "ACCESS_COARSE_LOCATION", "status": 1},
                    {"permission_name": "ACCESS_FINE_LOCATION", "status": 1},
                    {"permission_name": "ACCESS_BACKGROUND_LOCATION", "status": 1},
                ],
            },
            "messages": [
                {
                    "local_message_id": message_id,
                    "content_block": [block],
                    "message_status": 0,
                }
            ],
        }

        deep_think = 10001 if spec.work else 0
        option: Dict[str, Any] = {
            "create_time_ms": now_ms,
            "answer_with_suggest": False,
            "agent_mode": spec.agent_mode,
            "need_deep_think": deep_think,
            "unique_key": str(uuid.uuid4()),
            "start_seq": 0,
            "need_create_conversation": opts.conversation_id == "",
            "conversation_init_option": {"need_ack_conversation": True},
            "sse_recv_event_options": {"support_chunk_delta": True},
            "support_lazy_fetch_stream": True,
            "is_old_user": True,
            "message_storage_type": 0,
            "conversation_mode": spec.conversation_mode,
        }

        init_ext: Dict[str, Any] = {
            "model_item_key": spec.key,
            "reasoning_effort": opts.reasoning_effort,
            "mode_id": spec.mode_id,
        }

        task_param = {
            "runtime_type": 2,
            "sandbox_auth_type": 1,
            "device_name": opts.device_name,
            "folder_name": "",
            "local_app_id": "582478",
            "local_device_id": device_id or self.device_id,
            "workspace": "",
        }
        init_ext["agent_task_param"] = _compact_json(task_param)
        option["conversation_init_ext"] = init_ext

        option["model_config"] = {
            "model_item_key": spec.key,
            "model_extra_params": {
                "memory_profile": spec.memory_profile,
                "total_window_size": spec.total_window,
            },
            "reasoning_effort": _safe_int(opts.reasoning_effort),
        }
        option["aggregate_params"] = {
            "mention_skill_list": "[]",
            "mention_plugin_list": "[]",
            "mention_ext": "[{}]",
            "conversation_mode": str(spec.conversation_mode),
            "mode_id": spec.mode_id,
            "model_item_key": spec.key,
            "agent_mode": str(spec.agent_mode),
            "reasoning_effort": opts.reasoning_effort,
            "provider_id": "",
        }

        if spec.work:
            client_option = {
                "enable_sandbox": False,
                "os": "Windows",
                "shared_folder_path": [],
                "agent_workspace": {"agent_workspace": "", "local_skill_paths": []},
                "client_env_id": str(uuid.uuid4()),
                "sandbox_id": "sandbox-" + str(uuid.uuid4()),
                "sandbox_auth_type": 1,
            }
            general_task_param = {
                "action": 0,
                "thread_local_message_id": [message_id],
                "client_option": client_option,
                "runtime_type": 2,
                "agent_task_param": task_param,
                "agent_task_param_change": {
                    "runtime_changed": False,
                    "device_changed": False,
                    "sandbox_auth_type_changed": False,
                },
                "need_modify_conversation": False,
                "task_input_json": _compact_json(
                    {
                        "agents_md": {"files": [], "state": 2},
                        "schema_version": 1,
                        "home_dir": "",
                        "project_context": {},
                        "localConnectors": [],
                    }
                ),
            }
            option["general_task_param"] = general_task_param
            option["ext"] = {
                "general_task_param": _compact_json(general_task_param),
                "use_deep_think": str(deep_think),
                "agent_mode": str(spec.agent_mode),
                "is_finish": "1",
                "conversation_init_option": '{"need_ack_conversation":true}',
                "commerce_credit_config_enable": "0",
            }

        body["option"] = option
        body["user_context"] = []
        if "ext" not in option:
            body["ext"] = {"use_deep_think": str(deep_think), "is_finish": "1"}
        return body

    # -- 请求头 -------------------------------------------------------------
    def _build_headers(self, cookie_header: str) -> Dict[str, str]:
        base = self.settings.base_url.rstrip("/")
        return {
            "content-type": "application/json",
            "agw-js-conv": "str",
            "user-agent": self._user_agent(),
            "accept": "*/*",
            "accept-encoding": "identity",
            "accept-language": "zh-CN,zh;q=0.9",
            "origin": base,
            "referer": base + "/",
            "cookie": cookie_header,
            "priority": "u=1, i",
        }

    # -- 积分查询 -----------------------------------------------------------
    async def fetch_credits(self, session: Optional["UpstreamSession"] = None) -> Dict[str, Any]:
        """查询账号积分余额，并带一点上下文（待领取任务 / 是否有过记录）。

        用的是豆包积分面板背后的接口，必须带设备面 query，否则网关只回
        ``710010702 系统错误``。端点/取值路径都可用配置覆盖。
        """
        if session is None:
            creds = self.credentials.get()
            if not creds.ok:
                raise UpstreamError(
                    "缺少登录态 cookie: " + ", ".join(creds.missing), kind="auth"
                )
            session = UpstreamSession(
                cookie_header=creds.cookie_header,
                device_id=self.device_id,
                web_id=self.web_id,
                label="本机客户端",
            )

        path = (self.settings.credits_endpoint or "").strip() or CREDIT_PATH
        if not path.startswith("/"):
            path = "/" + path
        query = self._build_query(session.device_id, session.web_id)
        url = f"{self.settings.base_url.rstrip('/')}{path}?{query}"
        headers = self._build_headers(session.cookie_header)
        headers["accept"] = "application/json, text/plain, */*"

        try:
            response = await self._get_client().post(
                url, headers=headers, json={"need_tasks": True}
            )
        except httpx.HTTPError as exc:
            raise UpstreamError(f"积分查询连接失败: {exc}", kind="transport") from exc

        if response.status_code != 200:
            raise UpstreamError(
                f"积分接口 HTTP {response.status_code}: {response.text[:200]}",
                kind="auth" if response.status_code in (401, 403) else "upstream",
                code=response.status_code,
            )
        try:
            payload = response.json()
        except ValueError:
            raise UpstreamError("积分接口返回的不是 JSON", kind="upstream")

        if isinstance(payload, dict):
            code = payload.get("code")
            if code not in (None, 0):
                raise UpstreamError(
                    f"积分接口报错 {code}: {payload.get('msg') or payload.get('message')}",
                    kind="upstream",
                    code=code,
                )
        value = _dig(payload, self.settings.credits_path)
        if value is None:
            raise UpstreamError(
                f"积分响应里没有 {self.settings.credits_path}", kind="upstream"
            )
        try:
            credits = int(float(value))
        except (TypeError, ValueError):
            raise UpstreamError(f"积分不是数字: {value!r}", kind="upstream")

        data = payload.get("data") if isinstance(payload, dict) else None
        tasks = (data or {}).get("optional_tasks") or []
        pending = 0
        for task in tasks if isinstance(tasks, list) else []:
            if isinstance(task, dict) and str(task.get("button_status")) == "1":
                pending += 1

        return {
            "credits": credits,
            "pending_tasks": pending,
            "has_history": await self._credit_has_history(session, query, headers),
        }

    async def _credit_has_history(
        self, session: "UpstreamSession", query: str, headers: Dict[str, str]
    ) -> Optional[bool]:
        """有没有积分获得/消耗记录；查不到就返回 None，不当作失败。"""
        url = (
            f"{self.settings.base_url.rstrip('/')}"
            f"/commerce/benefit_supply/credit/get_credit_usage_history?{query}"
        )
        try:
            response = await self._get_client().post(url, headers=headers, json={"size": 10})
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            return None
        if response.status_code != 200 or not isinstance(payload, dict):
            return None
        if payload.get("code") not in (None, 0):
            return None
        items = (payload.get("data") or {}).get("items") or []
        return bool(items)

    # -- 主入口 -------------------------------------------------------------
    async def stream(
        self,
        prompt: str,
        spec: ModelSpec,
        opts: RequestOptions,
        *,
        session: Optional["UpstreamSession"] = None,
        attempts: Optional[int] = None,
    ) -> AsyncIterator["StreamEvent"]:
        """执行一次对话，产出规整化事件。

        session 为空时用本机客户端登录态；多账号池会显式传入。
        自动重试可重试错误（频控 710022002）。
        """
        max_attempts = 1 + (self.settings.max_retries if attempts is None else attempts)
        last_error: Optional[UpstreamError] = None

        for attempt in range(max_attempts):
            async with self._semaphore:
                try:
                    async for event in self._stream_once(prompt, spec, opts, session):
                        yield event
                    return
                except UpstreamError as exc:
                    last_error = exc
                    if not exc.retryable or attempt + 1 >= max_attempts:
                        raise
                    delay = min(2.0 ** attempt, 8.0) + random.uniform(0, 0.5)
                    log.warning(
                        "上游可重试错误（%s），%.1fs 后重试 %d/%d",
                        exc.message,
                        delay,
                        attempt + 1,
                        max_attempts - 1,
                    )
                    await asyncio.sleep(delay)
                except httpx.HTTPError as exc:
                    last_error = UpstreamError(f"连接上游失败: {exc}", kind="transport")
                    if attempt + 1 >= max_attempts:
                        raise last_error from exc
                    await asyncio.sleep(min(2.0 ** attempt, 8.0))
        if last_error is not None:
            raise last_error

    async def _stream_once(
        self,
        prompt: str,
        spec: ModelSpec,
        opts: RequestOptions,
        session: Optional["UpstreamSession"] = None,
    ) -> AsyncIterator["StreamEvent"]:
        if session is None:
            creds = self.credentials.get()
            if not creds.ok:
                raise UpstreamError(
                    "缺少登录态 cookie: " + ", ".join(creds.missing), kind="auth"
                )
            session = UpstreamSession(
                cookie_header=creds.cookie_header,
                device_id=self.device_id,
                web_id=self.web_id,
                label="本机客户端",
            )
        elif not session.cookie_header:
            raise UpstreamError("该账号没有可用 cookie", kind="auth")

        body = self.build_body(prompt, spec, opts, session.device_id)
        query = self._build_query(session.device_id, session.web_id)
        url = f"{self.settings.base_url.rstrip('/')}{COMPLETION_PATH}?{query}"
        payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = self._build_headers(session.cookie_header)

        client = self._get_client()
        log.debug("POST %s model=%s work=%s", COMPLETION_PATH, spec.name, spec.work)

        async with client.stream("POST", url, headers=headers, content=payload) as response:
            if response.status_code != 200:
                raw = await response.aread()
                text = raw[:500].decode("utf-8", "replace")
                kind = "auth" if response.status_code in (401, 403) else "upstream"
                raise UpstreamError(
                    f"HTTP {response.status_code}: {text}", kind=kind, code=response.status_code
                )

            state = StreamState(log_id=response.headers.get("x-tt-logid", ""))
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            buffer = ""
            event_name = ""
            data_lines: List[str] = []
            finished = False

            async for chunk in response.aiter_bytes():
                buffer += decoder.decode(chunk)
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    line = line.rstrip("\r")
                    if line == "":
                        if event_name:
                            async for ev in self._dispatch(
                                event_name, "\n".join(data_lines), state
                            ):
                                yield ev
                                if ev.kind in ("done", "error"):
                                    finished = True
                        event_name = ""
                        data_lines = []
                        if finished:
                            return
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        event_name = line[6:].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].strip())
                    elif line.startswith("id:"):
                        pass

            # 流结束但还有未派发的一帧
            if event_name and not finished:
                async for ev in self._dispatch(event_name, "\n".join(data_lines), state):
                    yield ev

    # -- 事件派发 -----------------------------------------------------------
    async def _dispatch(
        self, event_name: str, raw: str, state: "StreamState"
    ) -> AsyncIterator["StreamEvent"]:
        data: Dict[str, Any]
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}

        if event_name == "SSE_HEARTBEAT" or event_name == "STREAM_TIMEOUT_CONTROL":
            return

        if event_name == "SSE_ACK":
            ack = data.get("ack_client_meta") or {}
            if ack.get("conversation_id"):
                state.conversation_id = ack["conversation_id"]
            if ack.get("section_id"):
                state.section_id = ack["section_id"]
            query_list = data.get("query_list") or []
            if query_list and isinstance(query_list[0], dict):
                state.question_id = query_list[0].get("question_id", "")
            yield StreamEvent(kind="meta", state=state)
            return

        if event_name == "FULL_MSG_NOTIFY":
            message = data.get("message") or {}
            ext = message.get("ext") or {}
            if ext.get("model_type"):
                state.model_type = ext["model_type"]
            return

        if event_name == "STREAM_MSG_NOTIFY":
            content = data.get("content") or {}
            meta = data.get("meta") or {}
            if meta.get("message_id"):
                state.answer_message_id = meta["message_id"]
            ext = content.get("ext") or {}
            if ext.get("model_type"):
                state.model_type = ext["model_type"]
            for piece in _text_from_blocks(content.get("content_block")):
                state.text_parts.append(piece)
                yield StreamEvent(kind="text", text=piece)
            for piece in _reasoning_from_blocks(content.get("content_block")):
                if piece == state.last_reasoning:
                    continue
                state.last_reasoning = piece
                yield StreamEvent(kind="reasoning", text=piece)
            return

        if event_name == "CHUNK_DELTA":
            text = data.get("text") or ""
            if text:
                state.text_parts.append(text)
                yield StreamEvent(kind="text", text=text)
            return

        if event_name == "STREAM_CHUNK":
            for op in data.get("patch_op") or []:
                if not isinstance(op, dict):
                    continue
                try:
                    target = int(op.get("patch_object", -1))
                except (TypeError, ValueError):
                    continue
                value = op.get("patch_value") or {}
                if target == 1:
                    for piece in _text_from_blocks(value.get("content_block")):
                        state.text_parts.append(piece)
                        yield StreamEvent(kind="text", text=piece)
                    for piece in _reasoning_from_blocks(value.get("content_block")):
                        if piece == state.last_reasoning:
                            continue
                        state.last_reasoning = piece
                        yield StreamEvent(kind="reasoning", text=piece)
                elif target == 50:
                    ext = value.get("ext") or {}
                    if ext.get("is_finish") in ("1", 1):
                        state.is_finish = True
            return

        if event_name == "SSE_REPLY_END":
            end_type = data.get("end_type")
            if end_type == 1:
                attr = data.get("msg_finish_attr") or {}
                state.brief = attr.get("brief", "") or state.brief
                if attr.get("msgid"):
                    state.answer_message_id = attr["msgid"]
                state.body_complete = True
                yield StreamEvent(kind="body_end", state=state)
            elif end_type == 3:
                state.stream_done = True
                yield StreamEvent(kind="done", state=state)
            return

        if event_name == "STREAM_ERROR":
            code = data.get("error_code")
            message = data.get("error_msg") or "doubao stream error"
            extra = data.get("extra") or {}
            decision = extra.get("decision")
            if decision:
                try:
                    parsed = json.loads(decision)
                    message = (
                        f"{message} (风控要求验证: type={parsed.get('type')} "
                        f"subtype={parsed.get('subtype')})"
                    )
                except ValueError:
                    pass
            error = UpstreamError(
                f"{message} [logid={state.log_id}]",
                kind=_classify(code, message),
                code=code,
            )
            yield StreamEvent(kind="error", error=error)
            return

        if event_name == "gateway-error":
            message = json.dumps(data, ensure_ascii=False)
            code = None
            inner_raw = data.get("message")
            if isinstance(inner_raw, str):
                try:
                    inner = json.loads(inner_raw)
                    code = inner.get("code")
                    message = inner.get("message") or message
                except ValueError:
                    message = inner_raw
            error = UpstreamError(
                f"gateway-error: {message[:300]}", kind=_classify(code, message), code=code
            )
            yield StreamEvent(kind="error", error=error)
            return

        log.debug("未处理的上游事件: %s", event_name)


# ── 状态与事件 ──────────────────────────────────────────────────────────────


@dataclass
class StreamState:
    log_id: str = ""
    conversation_id: str = ""
    section_id: str = ""
    question_id: str = ""
    answer_message_id: str = ""
    model_type: str = ""
    brief: str = ""
    body_complete: bool = False
    stream_done: bool = False
    is_finish: bool = False
    text_parts: List[str] = field(default_factory=list)
    # thinking_block 是快照，同一标题会反复下发，用它去重
    last_reasoning: str = ""

    @property
    def text(self) -> str:
        return "".join(self.text_parts)


@dataclass
class StreamEvent:
    kind: str  # meta | text | reasoning | body_end | done | error
    text: str = ""
    state: Optional[StreamState] = None
    error: Optional[UpstreamError] = None


# ── 工具函数 ────────────────────────────────────────────────────────────────


def _text_from_blocks(blocks: Any) -> List[str]:
    pieces: List[str] = []
    if not isinstance(blocks, list):
        return pieces
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("block_type") != 10000:
            continue
        content = block.get("content") or {}
        text_block = content.get("text_block") or {}
        text = text_block.get("text")
        if text:
            pieces.append(text)
    return pieces


def _reasoning_from_blocks(blocks: Any) -> List[str]:
    pieces: List[str] = []
    if not isinstance(blocks, list):
        return pieces
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("block_type") != 10040:
            continue
        content = block.get("content") or {}
        thinking = content.get("thinking_block") or {}
        title = thinking.get("streaming_title") or thinking.get("finish_title")
        if title:
            pieces.append(title)
    return pieces


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _dig(payload: Any, path: str) -> Any:
    """按 ``a.b.0.c`` 取值，数字段当数组下标。"""
    current = payload
    for part in [p for p in (path or "").split(".") if p]:
        if isinstance(current, dict):
            if part not in current:
                return None
            current = current[part]
        elif isinstance(current, list):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return current


def _safe_int(value: Any) -> int:
    try:
        return int(str(value).strip() or 0)
    except (TypeError, ValueError):
        return 0
