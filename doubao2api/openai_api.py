"""OpenAI 协议翻译：请求 → 豆包 prompt，豆包事件 → OpenAI 响应。"""

from __future__ import annotations

import time
import uuid
from typing import Any, Dict, Iterable, List, Optional


# ── 请求侧 ──────────────────────────────────────────────────────────────────


def _content_to_text(content: Any) -> str:
    """content 可能是字符串，也可能是 OpenAI 的多模态数组。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") in ("text", "input_text") and item.get("text"):
                    parts.append(str(item["text"]))
                elif item.get("type") == "image_url":
                    parts.append("[图片]")
        return "".join(parts)
    return str(content)


def messages_to_prompt(messages: Iterable[Dict[str, Any]]) -> str:
    """把 OpenAI messages 压成一段 prompt。

    豆包 /chat/completion 只接受单条文本，所以首轮把历史拼成一段；
    这样既保留上下文，又不需要维护服务端会话。
    """
    items = [m for m in messages if isinstance(m, dict)]
    if not items:
        return ""

    system_parts: List[str] = []
    dialogue: List[Dict[str, str]] = []
    for message in items:
        role = str(message.get("role") or "user")
        text = _content_to_text(message.get("content")).strip()
        if not text:
            continue
        if role in ("system", "developer"):
            system_parts.append(text)
        elif role == "assistant":
            dialogue.append({"role": "assistant", "text": text})
        else:
            dialogue.append({"role": "user", "text": text})

    if not dialogue:
        return "\n".join(system_parts)

    # 只保留最后一条 user 作为真正的问题，其余压成上下文
    last_user_index = -1
    for index in range(len(dialogue) - 1, -1, -1):
        if dialogue[index]["role"] == "user":
            last_user_index = index
            break
    if last_user_index < 0:
        last_user_index = len(dialogue) - 1

    last_text = dialogue[last_user_index]["text"]
    history = dialogue[:last_user_index]
    if not history:
        if system_parts:
            return "系统：" + "\n".join(system_parts) + "\n用户：" + last_text
        return last_text

    lines: List[str] = []
    if system_parts:
        lines.append("系统：" + "\n".join(system_parts))
    for entry in history:
        label = "用户" if entry["role"] == "user" else "助手"
        lines.append(f"{label}：{entry['text']}")
    lines.append("用户：" + last_text)
    return "\n".join(lines)


# ── 响应侧 ──────────────────────────────────────────────────────────────────


def new_completion_id() -> str:
    return "chatcmpl-" + uuid.uuid4().hex[:24]


def estimate_tokens(text: str) -> int:
    """粗略估算 token：CJK 每字 1 token，其余每 4 字符 1 token。"""
    if not text:
        return 0
    cjk = 0
    other = 0
    for ch in text:
        if "\u4e00" <= ch <= "\u9fff" or "\u3040" <= ch <= "\u30ff":
            cjk += 1
        else:
            other += 1
    return cjk + (other + 3) // 4


def build_usage(prompt_text: str, completion_text: str) -> Dict[str, int]:
    prompt_tokens = estimate_tokens(prompt_text)
    completion_tokens = estimate_tokens(completion_text)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }


def build_completion(
    *,
    completion_id: str,
    model: str,
    content: str,
    reasoning: str = "",
    created: Optional[int] = None,
    prompt_text: str = "",
    conversation_id: str = "",
    finish_reason: str = "stop",
) -> Dict[str, Any]:
    message: Dict[str, Any] = {"role": "assistant", "content": content}
    if reasoning:
        message["reasoning_content"] = reasoning
    result: Dict[str, Any] = {
        "id": completion_id,
        "object": "chat.completion",
        "created": created or int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
        "usage": build_usage(prompt_text, content),
    }
    if conversation_id:
        result["doubao_conversation_id"] = conversation_id
    return result


def build_chunk(
    *,
    completion_id: str,
    model: str,
    created: int,
    delta: Dict[str, Any],
    finish_reason: Optional[str] = None,
    index: int = 0,
) -> Dict[str, Any]:
    return {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": index,
                "delta": delta,
                "finish_reason": finish_reason,
            }
        ],
    }


def model_object(spec: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "id": spec.name,
        "object": "model",
        "created": 0,
        "owned_by": "doubao",
    }
    if getattr(spec, "display", ""):
        payload["display_name"] = spec.display
    if getattr(spec, "description", ""):
        payload["description"] = spec.description
    if getattr(spec, "context_length", 0):
        payload["context_length"] = spec.context_length
    payload["mode"] = "work" if spec.work else "chat"
    payload["model_item_key"] = spec.key
    return payload


def error_body(message: str, kind: str = "upstream", code: Any = None) -> Dict[str, Any]:
    return {
        "error": {
            "message": message,
            "type": kind,
            "code": code,
            "param": None,
        }
    }
