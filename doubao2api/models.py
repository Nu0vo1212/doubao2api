"""模型目录与档位映射。

豆包 /chat/completion 通过 `option` 里的几个字段决定「哪个模型 / 哪个模式」：

    对话模式（chat）：agent_mode=2, conversation_mode=1, mode_id="1"
    工作模式（work）：agent_mode=1, conversation_mode=2, mode_id="3"

真正决定模型的是 ``model_item_key``，它必须同时出现在三处：
    option.conversation_init_ext.model_item_key
    option.model_config.model_item_key
    option.aggregate_params.model_item_key

工作模式额外用 ``model_extra_params`` 指定上下文窗口档位
（``memory_profile`` + ``total_window_size``）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional, Tuple


@dataclass(frozen=True)
class ModelSpec:
    name: str  # 对外模型名
    key: str  # model_item_key
    work: bool  # True=工作模式，False=对话模式
    mode_id: str
    reasoning_effort: str = "3"
    memory_profile: str = ""
    total_window: str = ""
    display: str = ""
    context_length: int = 0
    description: str = ""

    @property
    def agent_mode(self) -> int:
        return 1 if self.work else 2

    @property
    def conversation_mode(self) -> int:
        return 2 if self.work else 1


# ── 模型清单 ────────────────────────────────────────────────────────────────
# 工作模式模型来自豆包客户端「工作」档位（逐个实测可用）；
# 对话模式模型为「快速 / 专家」。

CATALOG: Tuple[ModelSpec, ...] = (
    # ── 对话模式 ──
    ModelSpec(
        name="doubao-fast",
        key="0",
        work=False,
        mode_id="1",
        display="豆包 快速",
        description="豆包对话模式·快速",
    ),
    ModelSpec(
        name="doubao-expert",
        key="3",
        work=False,
        mode_id="1",
        display="豆包 专家",
        description="豆包对话模式·专家（更强推理）",
    ),
    # ── 工作模式 ──
    ModelSpec(
        name="auto",
        key="9",
        work=True,
        mode_id="3",
        memory_profile="256k",
        total_window="256000",
        display="自动",
        context_length=256000,
        description="豆包工作模式·自动路由",
    ),
    ModelSpec(
        name="doubao-2.1-lite",
        key="seed-lite-7b",
        work=True,
        mode_id="3",
        memory_profile="256k",
        total_window="256000",
        display="豆包 2.1 Lite",
        context_length=256000,
        description="豆包 2.1 Lite",
    ),
    ModelSpec(
        name="doubao-2.1-pro",
        key="5",
        work=True,
        mode_id="3",
        memory_profile="256k",
        total_window="256000",
        display="豆包 2.1 Pro",
        context_length=256000,
        description="豆包 2.1 Pro",
    ),
    ModelSpec(
        name="deepseek-v4-flash",
        key="person-deepseek-v4-1-flash-261017",
        work=True,
        mode_id="3",
        memory_profile="300k_230",
        total_window="300000",
        display="DeepSeek V4.1 Flash",
        context_length=300000,
        description="DeepSeek V4.1 Flash",
    ),
    ModelSpec(
        name="deepseek-v4-pro",
        key="person-deepseek-v4-pro-ga-260813",
        work=True,
        mode_id="3",
        memory_profile="300k_230",
        total_window="300000",
        display="DeepSeek V4 Pro",
        context_length=300000,
        description="DeepSeek V4 Pro",
    ),
    ModelSpec(
        name="kimi-k3",
        key="person-kimi-k3-261111",
        work=True,
        mode_id="3",
        memory_profile="300k_230",
        total_window="300000",
        display="Kimi K3",
        context_length=300000,
        description="Kimi K3",
    ),
    ModelSpec(
        name="kimi-k3.1-pro",
        key="person-kimi-k3-1-pro-261111",
        work=True,
        mode_id="3",
        memory_profile="300k_230",
        total_window="300000",
        display="Kimi K3.1 Pro",
        context_length=300000,
        description="Kimi K3.1 Pro",
    ),
    ModelSpec(
        name="kimi-k3.1-pro-fast",
        key="person-kimi-k3-1-pro-highspeed-261111",
        work=True,
        mode_id="3",
        memory_profile="300k_230",
        total_window="300000",
        display="Kimi K3.1 Pro 高速",
        context_length=300000,
        description="Kimi K3.1 Pro 高速版",
    ),
    ModelSpec(
        name="glm-5.3",
        key="person-glm-5-3-261111",
        work=True,
        mode_id="3",
        memory_profile="300k_230",
        total_window="300000",
        display="GLM 5.3",
        context_length=300000,
        description="GLM 5.3",
    ),
    ModelSpec(
        name="glm-5.3-flash",
        key="person-glm-5-3-flash-261111",
        work=True,
        mode_id="3",
        memory_profile="300k_230",
        total_window="300000",
        display="GLM 5.3 Flash",
        context_length=300000,
        description="GLM 5.3 Flash",
    ),
)

BY_NAME: Dict[str, ModelSpec] = {spec.name: spec for spec in CATALOG}

# 兼容常见叫法
ALIASES: Dict[str, str] = {
    "doubao": "deepseek-v4-flash",
    "deepseek": "deepseek-v4-flash",
    "doubao-seed": "auto",
    "seed": "auto",
    "fast": "doubao-fast",
    "expert": "doubao-expert",
    "doubao-2.1": "doubao-2.1-pro",
    "kimi": "kimi-k3.1-pro",
    "glm": "glm-5.3",
    "gpt-3.5-turbo": "deepseek-v4-flash",
    "gpt-4": "deepseek-v4-pro",
    "gpt-4o": "deepseek-v4-flash",
}

# 允许直接传 model_item_key
BY_KEY: Dict[str, ModelSpec] = {spec.key: spec for spec in CATALOG}

# 上游 reasoning_effort 取值 0–5，默认 3
EFFORT_LEVELS = {
    "minimal": "0",
    "low": "1",
    "medium": "3",
    "high": "5",
    "max": "5",
}


def resolve_model(name: Optional[str], default: str = "deepseek-v4-flash") -> ModelSpec:
    """把外部模型名解析成 ModelSpec；未知名称回退默认模型。"""
    raw = (name or "").strip()
    if not raw:
        return BY_NAME.get(default) or CATALOG[0]
    lowered = raw.lower()
    if lowered in BY_NAME:
        return BY_NAME[lowered]
    if lowered in ALIASES:
        return BY_NAME[ALIASES[lowered]]
    if raw in BY_KEY:
        return BY_KEY[raw]
    return BY_NAME.get(default) or CATALOG[0]


def resolve_reasoning_effort(value: Optional[str], fallback: str) -> str:
    """把 OpenAI 的 reasoning_effort 映射成豆包的 0–5 字符串。"""
    if not value:
        return fallback
    text = str(value).strip().lower()
    if text in EFFORT_LEVELS:
        return EFFORT_LEVELS[text]
    if text.isdigit() and 0 <= int(text) <= 5:
        return text
    return fallback


def list_models() -> Tuple[ModelSpec, ...]:
    return CATALOG
