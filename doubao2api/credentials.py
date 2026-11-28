"""从本机豆包桌面客户端提取并解密登录 Cookie。

原理：
  1. 客户端是 Chromium 内核，Cookie 存在
     ``<User Data>/Default/Network/Cookies``（SQLite）。
  2. 值用 AES-256-GCM 加密（``v10``/``v11`` 前缀），密钥存在
     ``<User Data>/Local State`` 的 ``os_crypt.encrypted_key``，
     由 Windows DPAPI 用当前用户身份保护。
  3. Chrome 130+ 在明文前加了 32 字节 ``SHA256(host_key)`` 前缀，需要剥掉。

客户端运行时会独占 Cookies 文件，所以这里用
``CreateFileW(FILE_SHARE_READ|WRITE|DELETE)`` 读取原始字节，
再用 ``sqlite3.Connection.deserialize`` 直接在内存里查询，不落临时文件。
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import logging
import os
import random
import secrets
import sqlite3
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

log = logging.getLogger("doubao2api.credentials")

# 鉴权最小集（缺任意一项上游会直接 401 / 风控）
REQUIRED_COOKIES = (
    "sessionid",
    "sessionid_ss",
    "sid_tt",
    "sid_guard",
    "uid_tt",
    "uid_tt_ss",
    "ttwid",
    "passport_csrf_token",
)
# 有则带上
OPTIONAL_COOKIES = ("d_ticket", "s_v_web_id", "odin_tt")

COOKIE_HOSTS = (".doubao.com", "doubao.com", "www.doubao.com")


# ── Windows 文件 / DPAPI ─────────────────────────────────────────────────────


_GENERIC_READ = 0x80000000
_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80
_INVALID_HANDLE = wintypes.HANDLE(-1).value


def _read_file_shared(path: Path) -> bytes:
    """允许其它进程同时读写的前提下读取整个文件。"""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    handle = kernel32.CreateFileW(
        str(path), _GENERIC_READ, _SHARE_ALL, None, _OPEN_EXISTING, _FILE_ATTRIBUTE_NORMAL, None
    )
    if not handle or handle == _INVALID_HANDLE:
        raise OSError(ctypes.get_last_error(), f"无法打开文件: {path}")
    try:
        chunks: List[bytes] = []
        buf = ctypes.create_string_buffer(1024 * 256)
        read = wintypes.DWORD(0)
        while True:
            ok = kernel32.ReadFile(handle, buf, len(buf), ctypes.byref(read), None)
            if not ok:
                raise OSError(ctypes.get_last_error(), f"读取失败: {path}")
            if read.value == 0:
                break
            chunks.append(buf.raw[: read.value])
        return b"".join(chunks)
    finally:
        kernel32.CloseHandle(handle)


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_unprotect(blob: bytes) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    buf = ctypes.create_string_buffer(blob, len(blob))
    data_in = _DataBlob(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    data_out = _DataBlob()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(data_in), None, None, None, None, 0, ctypes.byref(data_out)
    )
    if not ok:
        raise OSError(ctypes.get_last_error(), "DPAPI 解密失败")
    try:
        return ctypes.string_at(data_out.pbData, data_out.cbData)
    finally:
        kernel32.LocalFree(data_out.pbData)


# ── Chromium Cookie 解密 ─────────────────────────────────────────────────────


def _load_master_key(user_data_dir: Path) -> bytes:
    local_state = user_data_dir / "Local State"
    raw = _read_file_shared(local_state)
    data = json.loads(raw.decode("utf-8", "replace"))
    encoded = data.get("os_crypt", {}).get("encrypted_key")
    if not encoded:
        raise RuntimeError("Local State 中没有 os_crypt.encrypted_key")
    blob = base64.b64decode(encoded)
    if blob[:5] != b"DPAPI":
        raise RuntimeError("不支持的密钥格式（期望 DPAPI 前缀）")
    return _dpapi_unprotect(blob[5:])


def _decrypt_cookie_value(encrypted: bytes, key: bytes, host: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    prefix = encrypted[:3]
    if prefix in (b"v10", b"v11"):
        nonce = encrypted[3:15]
        ciphertext = encrypted[15:]
        plain = AESGCM(key).decrypt(nonce, ciphertext, None)
        # Chrome 130+：明文前 32 字节是 SHA256(host_key)
        if len(plain) > 32 and plain[:32] == hashlib.sha256(host.encode()).digest():
            plain = plain[32:]
        return plain.decode("utf-8", "replace")
    if prefix == b"v20":
        raise RuntimeError(
            "该 Cookie 使用 App-Bound 加密（v20），无法离线解密；"
            "请改用 DOUBAO_COOKIE 手动提供 cookie"
        )
    # 老版本：整个值就是 DPAPI blob
    return _dpapi_unprotect(encrypted).decode("utf-8", "replace")


def _read_cookie_db(user_data_dir: Path) -> Dict[str, Dict[str, str]]:
    db_path = user_data_dir / "Default" / "Network" / "Cookies"
    raw = _read_file_shared(db_path)
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(raw)
        rows = conn.execute(
            "SELECT host_key, name, encrypted_value, value FROM cookies"
        ).fetchall()
    finally:
        conn.close()

    key = _load_master_key(user_data_dir)
    out: Dict[str, Dict[str, str]] = {}
    for host, name, encrypted, value in rows:
        if host not in COOKIE_HOSTS:
            continue
        try:
            plain = _decrypt_cookie_value(encrypted, key, host) if encrypted else value
        except Exception as exc:  # noqa: BLE001 - 单个坏 cookie 不影响整体
            log.debug("解密 cookie 失败 %s/%s: %s", host, name, exc)
            continue
        out.setdefault(host, {})[name] = plain
    return out


# ── 公共 API ────────────────────────────────────────────────────────────────


def _read_cookie_db_with_retry(user_data_dir: Path, attempts: int = 5) -> Dict[str, Dict[str, str]]:
    """客户端偶尔会短暂独占/写一半 Cookies 文件，重试几次再报错。

    除了文件占用（OSError，例如 Windows 的 ERROR_SHARING_VIOLATION），
    客户端写入时还可能读到半截文件导致 sqlite deserialize 失败，这两类都重试。
    """
    last: Optional[Exception] = None
    for index in range(attempts):
        try:
            return _read_cookie_db(user_data_dir)
        except (OSError, sqlite3.Error) as exc:
            last = exc
            log.debug("读取 Cookies 失败（第 %s 次）: %s", index + 1, exc)
            if index + 1 < attempts:
                time.sleep(min(0.4 * (index + 1), 1.5))
    assert last is not None
    raise last


def default_user_data_dir() -> Optional[Path]:
    """自动探测豆包客户端 User Data 目录。"""
    candidates = []
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        candidates.append(Path(local_appdata) / "Doubao" / "User Data")
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "Doubao" / "User Data")
    candidates.append(Path.home() / "AppData" / "Local" / "Doubao" / "User Data")
    for candidate in candidates:
        if (candidate / "Default" / "Network" / "Cookies").exists():
            return candidate
    return None


def parse_cookie_string(raw: str) -> Dict[str, str]:
    pairs: Dict[str, str] = {}
    for part in raw.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        key, value = part.split("=", 1)
        pairs[key.strip()] = value.strip()
    return pairs


def build_cookie_header(pairs: Dict[str, str]) -> Tuple[str, List[str]]:
    """按固定顺序拼出最小 cookie 串，返回 (header, 缺失项)。"""
    missing = [name for name in REQUIRED_COOKIES if not pairs.get(name)]
    ordered: List[str] = []
    for name in REQUIRED_COOKIES:
        if pairs.get(name):
            ordered.append(f"{name}={pairs[name]}")
    for name in OPTIONAL_COOKIES:
        if pairs.get(name):
            ordered.append(f"{name}={pairs[name]}")
    return "; ".join(ordered), missing


@dataclass
class Credentials:
    cookie_header: str
    source: str
    extracted_at: float
    sessionid: str = ""
    missing: Tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.missing

    def summary(self) -> Dict[str, object]:
        sid = self.sessionid
        masked = f"{sid[:6]}…{sid[-4:]}" if len(sid) > 12 else "***"
        return {
            "ok": self.ok,
            "source": self.source,
            "sessionid": masked,
            "missing": list(self.missing),
            "age_seconds": int(time.time() - self.extracted_at),
        }


class CredentialStore:
    """带缓存与自动刷新的凭证来源。"""

    def __init__(
        self,
        static_cookie: str = "",
        user_data_dir: Optional[str] = None,
        refresh_seconds: int = 300,
        cache_file: Optional[str] = None,
    ) -> None:
        self._static_cookie = static_cookie.strip()
        self._user_data_dir = Path(user_data_dir) if user_data_dir else None
        self._refresh_seconds = max(10, refresh_seconds)
        self._cache_file = Path(cache_file) if cache_file else None
        self._lock = threading.Lock()
        self._cached: Optional[Credentials] = None
        self._cached_at = 0.0

    # -- 内部 ---------------------------------------------------------------
    def _resolve_user_data_dir(self) -> Path:
        if self._user_data_dir:
            return self._user_data_dir
        found = default_user_data_dir()
        if not found:
            raise FileNotFoundError(
                "未找到豆包客户端 User Data 目录，"
                "请确认已安装并登录豆包桌面客户端，或设置 DOUBAO_USER_DATA_DIR"
            )
        return found

    def _extract(self) -> Credentials:
        if self._static_cookie:
            pairs = parse_cookie_string(self._static_cookie)
            header, missing = build_cookie_header(pairs)
            return Credentials(
                cookie_header=header,
                source="env:DOUBAO_COOKIE",
                extracted_at=time.time(),
                sessionid=pairs.get("sessionid", ""),
                missing=tuple(missing),
            )

        user_data_dir = self._resolve_user_data_dir()
        cookies = _read_cookie_db_with_retry(user_data_dir)
        merged: Dict[str, str] = {}
        for host in COOKIE_HOSTS:
            merged.update(cookies.get(host, {}))
        header, missing = build_cookie_header(merged)
        return Credentials(
            cookie_header=header,
            source=f"client:{user_data_dir}",
            extracted_at=time.time(),
            sessionid=merged.get("sessionid", ""),
            missing=tuple(missing),
        )

    # -- 公共 ---------------------------------------------------------------
    def _load_cache(self) -> Optional[Credentials]:
        """进程重启后仍能用上次读到的 cookie 顶着（客户端占用文件时有奇效）。"""
        if not self._cache_file or not self._cache_file.exists():
            return None
        try:
            data = json.loads(self._cache_file.read_text(encoding="utf-8"))
            header = str(data.get("cookie_header") or "")
            saved_at = float(data.get("saved_at") or 0)
        except (OSError, ValueError, TypeError):
            return None
        if not header or time.time() - saved_at > 7 * 86400:
            return None
        return Credentials(
            cookie_header=header,
            source=f"cache:{self._cache_file.name}",
            extracted_at=saved_at,
            sessionid=str(data.get("sessionid") or ""),
            missing=tuple(data.get("missing") or ()),
        )

    def _save_cache(self, creds: Credentials) -> None:
        if not self._cache_file or not creds.ok or creds.source.startswith("cache:"):
            return
        try:
            self._cache_file.write_text(
                json.dumps(
                    {
                        "cookie_header": creds.cookie_header,
                        "sessionid": creds.sessionid,
                        "missing": list(creds.missing),
                        "saved_at": creds.extracted_at,
                        "source": creds.source,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except OSError as exc:
            log.debug("写入 cookie 缓存失败: %s", exc)

    def get(self, force: bool = False) -> Credentials:
        with self._lock:
            fresh = (
                self._cached is not None
                and not force
                and time.time() - self._cached_at < self._refresh_seconds
            )
            if fresh:
                return self._cached  # type: ignore[return-value]
            try:
                creds = self._extract()
            except Exception as exc:  # noqa: BLE001
                fallback = self._cached or self._load_cache()
                if fallback is not None:
                    log.warning("读取客户端登录态失败（%s），改用上次缓存的 cookie", exc)
                    # 也算一次「已刷新」，否则每个请求都要卡在读文件的重试上
                    self._cached = fallback
                    self._cached_at = time.time()
                    return fallback
                raise
            self._cached = creds
            self._cached_at = time.time()
            if creds.missing:
                log.warning("cookie 缺少必需项: %s", ", ".join(creds.missing))
            else:
                log.info("已获取登录态（%s）", creds.source)
                self._save_cache(creds)
            return creds

    def invalidate(self) -> None:
        with self._lock:
            self._cached_at = 0.0


# ── 设备面标识（持久化，保证 fp / tea_uuid / device_id 三者自洽） ─────────────


def _read_state(state_file: Path) -> Dict[str, str]:
    if not state_file.exists():
        return {}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(state_file: Path, state: Dict[str, str]) -> None:
    try:
        state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except OSError as exc:
        log.debug("写入状态文件失败: %s", exc)


def load_or_create_device_identity(
    state_file: Path, device_id: str = "", web_id: str = ""
) -> Tuple[str, str]:
    state = _read_state(state_file)

    resolved_device = device_id or state.get("device_id") or ""
    resolved_web = web_id or state.get("web_id") or ""

    if not resolved_device:
        resolved_device = str(random.randint(10**14, 10**15 - 1))
    if not resolved_web:
        resolved_web = str(random.randint(7 * 10**18, 8 * 10**18 - 1))

    if state.get("device_id") != resolved_device or state.get("web_id") != resolved_web:
        state["device_id"] = resolved_device
        state["web_id"] = resolved_web
        _write_state(state_file, state)

    return resolved_device, resolved_web


def load_or_create_api_key(state_file: Path, configured: str = "") -> str:
    """下游鉴权密钥：优先用配置值，其次状态文件里已有的（允许自定义任意非空值）。"""
    configured = configured.strip()
    if configured:
        return configured
    state = _read_state(state_file)
    existing = state.get("api_key")
    if isinstance(existing, str) and existing.strip():
        return existing.strip()
    key = "sk-doubao-" + secrets.token_hex(16)
    state["api_key"] = key
    _write_state(state_file, state)
    return key
