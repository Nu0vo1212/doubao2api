"""配置：环境变量 / .env / config.json 三层覆盖。

优先级（高 → 低）：
    1. 环境变量
    2. 项目根目录 .env
    3. 代码内默认值
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    """把 .env 里的键值注入 os.environ（不覆盖已有环境变量）。"""
    path = PROJECT_ROOT / ".env"
    if not path.exists():
        return
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if value[:1] in ("'", '"') and value[-1:] == value[:1]:
            value = value[1:-1]
        os.environ.setdefault(key, value)


_load_dotenv()


def _env_str(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    return default if value is None or value == "" else value


def _env_int(name: str, default: int) -> int:
    raw = _env_str(name, "")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass
class Settings:
    # ── 服务 ────────────────────────────────────────────────────────────────
    host: str = field(default_factory=lambda: _env_str("DOUBAO_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _env_int("DOUBAO_PORT", 9876))
    # 非空时要求下游带 Authorization: Bearer <api_key>
    api_key: str = field(default_factory=lambda: _env_str("DOUBAO_API_KEY", ""))
    log_level: str = field(
        default_factory=lambda: _env_str("DOUBAO_LOG_LEVEL", "info").upper()
    )

    # ── 上游 ────────────────────────────────────────────────────────────────
    base_url: str = field(
        default_factory=lambda: _env_str("DOUBAO_BASE_URL", "https://www.doubao.com")
    )
    pc_version: str = field(
        default_factory=lambda: _env_str("DOUBAO_PC_VERSION", "2.38.8")
    )
    chromium_version: str = field(
        default_factory=lambda: _env_str("DOUBAO_CHROMIUM_VERSION", "147.0.7727.149")
    )
    runtime_version: str = field(
        default_factory=lambda: _env_str("DOUBAO_RUNTIME_VERSION", "3.41.2")
    )
    bot_id: str = field(
        default_factory=lambda: _env_str("DOUBAO_BOT_ID", "7338286299411103781")
    )
    timeout: int = field(default_factory=lambda: _env_int("DOUBAO_TIMEOUT", 300))
    # 单账号串行更安全（豆包对并发较敏感）；需要提速可调大
    max_concurrency: int = field(
        default_factory=lambda: max(1, _env_int("DOUBAO_MAX_CONCURRENCY", 1))
    )
    max_retries: int = field(
        default_factory=lambda: max(0, _env_int("DOUBAO_MAX_RETRIES", 2))
    )

    # ── 凭证 ────────────────────────────────────────────────────────────────
    # 直接指定 cookie 串（跳过客户端提取），形如 "sessionid=...; sid_tt=..."
    cookie: str = field(default_factory=lambda: _env_str("DOUBAO_COOKIE", ""))
    # 豆包客户端 User Data 目录；留空则自动探测
    user_data_dir: str = field(
        default_factory=lambda: _env_str("DOUBAO_USER_DATA_DIR", "")
    )
    # Cookie 缓存刷新间隔（秒）
    cookie_refresh_seconds: int = field(
        default_factory=lambda: _env_int("DOUBAO_COOKIE_REFRESH", 300)
    )
    # 设备面参数；留空则自动生成并持久化
    device_id: str = field(default_factory=lambda: _env_str("DOUBAO_DEVICE_ID", ""))
    web_id: str = field(default_factory=lambda: _env_str("DOUBAO_WEB_ID", ""))

    # ── 多账号 ──────────────────────────────────────────────────────────────
    # 路由策略：credits（积分优先）| round_robin（轮询）
    account_strategy: str = field(
        default_factory=lambda: _env_str("DOUBAO_ACCOUNT_STRATEGY", "credits")
    )
    # 积分查询端点（留空 = 豆包积分面板内置接口）；可填相对路径或完整 URL
    credits_endpoint: str = field(
        default_factory=lambda: _env_str("DOUBAO_CREDITS_ENDPOINT", "")
    )
    # 从积分响应里取值的路径
    credits_path: str = field(
        default_factory=lambda: _env_str(
            "DOUBAO_CREDITS_PATH", "data.credit_info.total_credit_num"
        )
    )

    # ── 模型 ────────────────────────────────────────────────────────────────
    default_model: str = field(
        default_factory=lambda: _env_str("DOUBAO_DEFAULT_MODEL", "deepseek-v4-flash")
    )

    @property
    def state_file(self) -> Path:
        """持久化随机生成的 device_id / web_id，保证跨进程自洽。"""
        return PROJECT_ROOT / ".doubao2api-state.json"

    @property
    def config_file(self) -> Path:
        return PROJECT_ROOT / "config.json"

    @property
    def accounts_file(self) -> Path:
        """多账号池（含 cookie，属于敏感文件，已在 .gitignore 里）。"""
        return PROJECT_ROOT / ".doubao2api-accounts.json"

    def load_overrides(self) -> None:
        """可选的 config.json 覆盖（仅覆盖显式出现的字段）。"""
        path = self.config_file
        if not path.exists():
            return
        try:
            data: Dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for key, value in data.items():
            if hasattr(self, key) and not key.startswith("_"):
                setattr(self, key, value)


def get_settings() -> Settings:
    settings = Settings()
    settings.load_overrides()
    return settings
