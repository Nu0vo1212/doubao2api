"""多账号池：持久化、积分路由、失败标记与积分探测。

一个「账号」= 一份豆包登录 Cookie（可带独立设备标识）+ 可选积分/备注。
数据存在项目根目录 ``.doubao2api-accounts.json``（已 gitignore，不进仓库）。

路由策略（``DOUBAO_ACCOUNT_STRATEGY``）：
  * ``credits``（默认）：积分高的先上；积分未知的排后面；同分时最久未用优先
  * ``round_robin``：只按最久未用排序，均摊请求

积分来源：豆包没有公开文档，这里用的是积分面板背后的接口
``/commerce/benefit_supply/credit/get_credit_num_optional_tasks``
（见 ``upstream.fetch_credits``），所以面板里点「刷新积分」就能拿到真实余额；
也可以手动填写，二者等价，都是给路由排序用的。
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .credentials import build_cookie_header, parse_cookie_string

log = logging.getLogger("doubao2api.accounts")

STRATEGIES = ("credits", "round_robin")
STATUSES = ("ok", "invalid", "exhausted")

# 上游报错里出现这些词就认为这个号的额度/积分用完了
EXHAUSTED_HINTS = ("积分", "额度", "余额", "credit", "quota", "insufficient")


@dataclass
class Account:
    id: str
    name: str
    cookie: str = ""
    device_id: str = ""
    web_id: str = ""
    credits: Optional[int] = None
    credits_updated_at: float = 0.0
    credits_note: str = ""
    last_used_at: float = 0.0
    requests: int = 0
    failures: int = 0
    status: str = "ok"
    note: str = ""
    last_error: str = ""
    created_at: float = 0.0

    # -- 派生信息 -----------------------------------------------------------
    def header(self) -> Tuple[str, List[str]]:
        """返回 (cookie 头, 缺失的必需项)。"""
        return build_cookie_header(parse_cookie_string(self.cookie))

    @property
    def usable(self) -> bool:
        return self.status == "ok"

    def summary(self) -> Dict[str, Any]:
        _, missing = self.header()
        sid = parse_cookie_string(self.cookie).get("sessionid", "")
        masked = f"{sid[:6]}…{sid[-4:]}" if len(sid) > 12 else ("***" if sid else "")
        return {
            "id": self.id,
            "name": self.name,
            "sessionid": masked,
            "credits": self.credits,
            "credits_updated_at": self.credits_updated_at,
            "credits_note": self.credits_note,
            "status": self.status,
            "note": self.note,
            "device_id": self.device_id,
            "web_id": self.web_id,
            "last_used_at": self.last_used_at,
            "requests": self.requests,
            "failures": self.failures,
            "last_error": self.last_error,
            "missing": missing,
            "usable": self.usable and not missing,
            "created_at": self.created_at,
        }


class AccountStore:
    """账号文件的读写与路由选择（线程安全）。"""

    def __init__(self, path: Path, strategy: str = "credits") -> None:
        self._path = path
        self._strategy = strategy if strategy in STRATEGIES else "credits"
        self._lock = threading.RLock()
        self._accounts: List[Account] = []
        self._load()

    # -- 持久化 -------------------------------------------------------------
    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("读取账号文件失败: %s", exc)
            return
        if not isinstance(data, dict):
            return
        strategy = data.get("strategy")
        if strategy in STRATEGIES:
            self._strategy = strategy
        for raw in data.get("accounts") or []:
            if isinstance(raw, dict) and raw.get("id"):
                self._accounts.append(_from_dict(raw))

    def _save(self) -> None:
        payload = {
            "strategy": self._strategy,
            "accounts": [
                {f.name: getattr(acc, f.name) for f in fields(Account)}
                for acc in self._accounts
            ],
        }
        try:
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            tmp.replace(self._path)
        except OSError as exc:
            log.warning("写入账号文件失败: %s", exc)

    # -- 查询 ---------------------------------------------------------------
    @property
    def strategy(self) -> str:
        return self._strategy

    def set_strategy(self, strategy: str) -> bool:
        if strategy not in STRATEGIES:
            return False
        with self._lock:
            self._strategy = strategy
            self._save()
        return True

    def list(self) -> List[Account]:
        with self._lock:
            return list(self._accounts)

    def get(self, account_id: str) -> Optional[Account]:
        with self._lock:
            return next((a for a in self._accounts if a.id == account_id), None)

    # -- 变更 ---------------------------------------------------------------
    def create(
        self,
        name: str,
        cookie: str,
        *,
        credits: Optional[int] = None,
        device_id: str = "",
        web_id: str = "",
        note: str = "",
    ) -> Account:
        with self._lock:
            now = time.time()
            acc = Account(
                id="acc_" + secrets.token_hex(6),
                name=(name or "").strip()[:60] or f"账号 {len(self._accounts) + 1}",
                cookie=cookie.strip(),
                device_id=(device_id or "").strip(),
                web_id=(web_id or "").strip(),
                credits=credits,
                credits_updated_at=now if credits is not None else 0.0,
                note=(note or "").strip()[:200],
                created_at=now,
            )
            self._accounts.append(acc)
            self._save()
            return acc

    def update(self, account_id: str, **changes: Any) -> Optional[Account]:
        with self._lock:
            acc = self.get(account_id)
            if acc is None:
                return None
            if "credits" in changes:
                value = changes["credits"]
                acc.credits = None if value is None else int(value)
                acc.credits_updated_at = time.time() if value is not None else 0.0
            for key in ("name", "cookie", "device_id", "web_id", "note"):
                if key not in changes:
                    continue
                text = str(changes[key] or "").strip()
                if not text:
                    continue  # 空值视为「不改」，避免误清 cookie
                setattr(acc, key, text[:200] if key == "note" else text[:6000])
            status = changes.get("status")
            if isinstance(status, str) and status in STATUSES:
                acc.status = status
            self._save()
            return acc

    def delete(self, account_id: str) -> bool:
        with self._lock:
            before = len(self._accounts)
            self._accounts = [a for a in self._accounts if a.id != account_id]
            changed = len(self._accounts) != before
            if changed:
                self._save()
            return changed

    # -- 路由与记账 ---------------------------------------------------------
    def candidates(self, exclude: Iterable[str] = ()) -> List[Account]:
        """按当前策略排出可尝试的账号顺序。"""
        skip = set(exclude)
        with self._lock:
            items = [
                a for a in self._accounts if a.id not in skip and a.status == "ok"
            ]
            strategy = self._strategy
        if strategy == "round_robin":
            items.sort(key=lambda a: a.last_used_at or 0.0)
        else:
            items.sort(
                key=lambda a: (
                    0 if a.credits is not None else 1,
                    -(a.credits or 0),
                    a.last_used_at or 0.0,
                )
            )
        return items

    def mark_success(self, account_id: str) -> None:
        with self._lock:
            acc = self.get(account_id)
            if acc is None:
                return
            acc.requests += 1
            acc.failures = 0
            acc.last_used_at = time.time()
            if acc.status == "invalid":
                acc.status = "ok"  # 手动重试成功了就恢复
            self._save()

    def mark_failure(self, account_id: str, error: Any) -> None:
        with self._lock:
            acc = self.get(account_id)
            if acc is None:
                return
            acc.failures += 1
            acc.last_error = str(getattr(error, "message", error))[:200]
            kind = getattr(error, "kind", "upstream")
            lowered = acc.last_error.lower()
            if kind == "auth":
                acc.status = "invalid"
            elif any(hint in lowered for hint in EXHAUSTED_HINTS):
                acc.status = "exhausted"
                acc.credits = 0
                acc.credits_updated_at = time.time()
            self._save()

    def set_credits(
        self, account_id: str, credits: Optional[int], note: str = ""
    ) -> Optional[Account]:
        with self._lock:
            acc = self.update(account_id, credits=credits)
            if acc is not None:
                acc.credits_note = (note or "")[:120]
                if credits is not None and credits > 0 and acc.status == "exhausted":
                    acc.status = "ok"
                self._save()
            return acc

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            items = [a.summary() for a in self._accounts]
            strategy = self._strategy
        usable = [item for item in items if item["usable"]]
        known = [item["credits"] for item in usable if item["credits"] is not None]
        return {
            "strategy": strategy,
            "strategies": list(STRATEGIES),
            "total": len(items),
            "usable": len(usable),
            "known_credits": sum(known),
            "unfilled": sum(1 for item in usable if item["credits"] is None),
            "next_id": self.candidates()[0].id if self.candidates() else None,
            "accounts": items,
        }


def _from_dict(raw: Dict[str, Any]) -> Account:
    def _text(key: str) -> str:
        value = raw.get(key)
        return value.strip() if isinstance(value, str) else ""

    def _number(key: str, default: float = 0.0) -> float:
        try:
            return float(raw.get(key) or default)
        except (TypeError, ValueError):
            return default

    credits: Optional[int]
    try:
        credits = None if raw.get("credits") is None else int(raw["credits"])
    except (TypeError, ValueError):
        credits = None

    status = raw.get("status")
    return Account(
        id=_text("id"),
        name=_text("name") or "账号",
        cookie=_text("cookie"),
        device_id=_text("device_id"),
        web_id=_text("web_id"),
        credits=credits,
        credits_updated_at=_number("credits_updated_at"),
        credits_note=_text("credits_note"),
        last_used_at=_number("last_used_at"),
        requests=int(_number("requests")),
        failures=int(_number("failures")),
        status=status if status in STATUSES else "ok",
        note=_text("note"),
        last_error=_text("last_error"),
        created_at=_number("created_at"),
    )
