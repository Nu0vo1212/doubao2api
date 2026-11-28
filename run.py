"""doubao2api 命令行入口。

用法：
    python run.py                 # 启动服务
    python run.py check           # 自检：登录态 + 模型逐个实测
    python run.py check --model deepseek-v4-flash
    python run.py models          # 打印模型清单
    python run.py cookie          # 打印脱敏后的登录态
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import List, Optional

from doubao2api import __version__
from doubao2api.config import get_settings
from doubao2api.credentials import (
    CredentialStore,
    load_or_create_api_key,
    load_or_create_device_identity,
)
from doubao2api.models import list_models, resolve_model
from doubao2api.upstream import RequestOptions, UpstreamClient, UpstreamError


def _setup_console() -> None:
    # Windows 控制台默认 GBK，中文/emoji 会炸；尽量切到 UTF-8
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass


def cmd_models(_: argparse.Namespace) -> int:
    print(f"doubao2api {__version__} —— 共 {len(list_models())} 个模型\n")
    header = f"{'模型名':<24}{'模式':<8}{'model_item_key':<44}{'上下文':<10}说明"
    print(header)
    print("-" * len(header))
    for spec in list_models():
        mode = "工作" if spec.work else "对话"
        context = f"{spec.context_length:,}" if spec.context_length else "-"
        print(f"{spec.name:<24}{mode:<8}{spec.key:<44}{context:<10}{spec.display}")
    return 0


def cmd_key(_: argparse.Namespace) -> int:
    settings = get_settings()
    key = load_or_create_api_key(settings.state_file, settings.api_key)
    print(key)
    return 0


def cmd_cookie(_: argparse.Namespace) -> int:
    settings = get_settings()
    store = CredentialStore(
        static_cookie=settings.cookie,
        user_data_dir=settings.user_data_dir or None,
        refresh_seconds=settings.cookie_refresh_seconds,
    )
    creds = store.get(force=True)
    print(json.dumps(creds.summary(), ensure_ascii=False, indent=2))
    device_id, web_id = load_or_create_device_identity(
        settings.state_file, settings.device_id, settings.web_id
    )
    print(f"device_id = {device_id}")
    print(f"web_id    = {web_id}")
    return 0 if creds.ok else 1


async def _probe(client: UpstreamClient, model: str, prompt: str) -> tuple[bool, str]:
    spec = resolve_model(model, model)
    options = RequestOptions(bot_id=client.settings.bot_id, reasoning_effort=spec.reasoning_effort)
    parts: List[str] = []
    try:
        async for event in client.stream(prompt, spec, options):
            if event.kind == "error":
                return False, f"{event.error.kind}: {event.error.message}"
            if event.kind == "text":
                parts.append(event.text)
    except UpstreamError as exc:
        return False, f"{exc.kind}: {exc.message}"
    text = "".join(parts).strip()
    if not text:
        return False, "空响应"
    return True, text


async def cmd_check(args: argparse.Namespace) -> int:
    settings = get_settings()
    store = CredentialStore(
        static_cookie=settings.cookie,
        user_data_dir=settings.user_data_dir or None,
        refresh_seconds=settings.cookie_refresh_seconds,
    )
    creds = store.get(force=True)
    print("登录态：", json.dumps(creds.summary(), ensure_ascii=False))
    if not creds.ok:
        print("缺少必需 cookie，请先在豆包客户端登录。")
        return 1

    device_id, web_id = load_or_create_device_identity(
        settings.state_file, settings.device_id, settings.web_id
    )
    client = UpstreamClient(settings, store, device_id, web_id)
    try:
        if args.model:
            targets = [args.model]
        else:
            targets = [spec.name for spec in list_models()]

        prompt = args.prompt or "请只回复两个字：可以"
        failures = 0
        for name in targets:
            ok, detail = await _probe(client, name, prompt)
            mark = "✅" if ok else "❌"
            if not ok:
                failures += 1
            print(f"{mark} {name:<24} {detail[:120]}")
        print()
        print(f"通过 {len(targets) - failures}/{len(targets)}")
        return 0 if failures == 0 else 1
    finally:
        await client.aclose()


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    settings = get_settings()
    if args.host:
        settings.host = args.host
    if args.port:
        settings.port = args.port
    uvicorn.run(
        "doubao2api.server:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        reload=args.reload,
    )
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    _setup_console()
    parser = argparse.ArgumentParser(prog="doubao2api", description="豆包客户端 → OpenAI 兼容网关")
    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="启动服务（默认）")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    serve.add_argument("--reload", action="store_true")

    check = sub.add_parser("check", help="自检登录态并逐个实测模型")
    check.add_argument("--model", help="只测指定模型")
    check.add_argument("--prompt", help="自定义测试提示词")

    sub.add_parser("models", help="打印模型清单")
    sub.add_parser("cookie", help="打印脱敏登录态")
    sub.add_parser("key", help="打印下游鉴权用的 API Key")

    args = parser.parse_args(argv)
    if args.command in (None, "serve"):
        return cmd_serve(args if args.command else parser.parse_args(["serve"]))
    if args.command == "models":
        return cmd_models(args)
    if args.command == "cookie":
        return cmd_cookie(args)
    if args.command == "key":
        return cmd_key(args)
    if args.command == "check":
        return asyncio.run(cmd_check(args))
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
