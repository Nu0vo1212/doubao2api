"""用官方 openai SDK 端到端验证网关（非流式 / 流式 / reasoning_content）。

先启动服务（python run.py），再运行：python tests/sdk_smoke.py
需要额外装 openai：pip install openai
"""

import json
import os
import sys
import time

try:
    from openai import OpenAI
except ImportError:
    print("缺少 openai 包：pip install openai")
    raise SystemExit(2)


def _load_key():
    key = os.environ.get("DOUBAO_API_KEY", "").strip()
    if key:
        return key
    try:
        with open(".doubao2api-state.json", encoding="utf-8") as fh:
            return json.load(fh).get("api_key", "")
    except OSError:
        return ""


BASE = "http://127.0.0.1:9876/v1"
KEY = _load_key() or "not-needed"
client = OpenAI(base_url=BASE, api_key=KEY, timeout=180)
print("API Key:", (KEY[:11] + "…" + KEY[-4:]) if KEY.startswith("sk-") else KEY)


def check(name, ok, detail=""):
    print(f"{'✅' if ok else '❌'} {name:<28} {detail}")
    return ok


results = []

print("== models.list() ==")
t0 = time.time()
models = client.models.list()
ids = [m.id for m in models.data]
print(f"HTTP 200, {len(ids)} 个模型, {time.time()-t0:.1f}s")
print(" ", ", ".join(ids))
results.append(check("models.list", "deepseek-v4-flash" in ids, f"{len(ids)} models"))

print("\n== chat.completions.create（非流式）==")
t0 = time.time()
resp = client.chat.completions.create(
    model="deepseek-v4-flash",
    messages=[{"role": "user", "content": "请只回复两个字：可以"}],
)
text = resp.choices[0].message.content or ""
print(f"HTTP 200, {time.time()-t0:.1f}s, model={resp.model}, finish={resp.choices[0].finish_reason}")
print(" content:", text[:80])
print(" usage  :", resp.usage)
results.append(check("非流式补全", bool(text.strip()), f"{len(text)} 字"))
results.append(check("usage 可用", resp.usage is not None and resp.usage.total_tokens > 0, str(resp.usage.total_tokens)))

print("\n== chat.completions.create（流式）==")
t0 = time.time()
parts = []
usage = None
finish = None
stream = client.chat.completions.create(
    model="kimi-k3.1-pro",
    messages=[{"role": "user", "content": "数一下 1 到 5，只输出数字，用逗号分隔"}],
    stream=True,
    stream_options={"include_usage": True},
)
chunks = 0
for chunk in stream:
    chunks += 1
    if chunk.usage:
        usage = chunk.usage
    for choice in chunk.choices:
        if choice.delta.content:
            parts.append(choice.delta.content)
        if choice.finish_reason:
            finish = choice.finish_reason
text = "".join(parts)
print(f"HTTP 200, {time.time()-t0:.1f}s, {chunks} chunks, finish={finish}")
print(" content:", text[:100])
print(" usage  :", usage)
results.append(check("流式补全", bool(text.strip()), f"{chunks} chunks"))
results.append(check("finish_reason", finish == "stop", str(finish)))
results.append(check("流式 usage", usage is not None and usage.total_tokens > 0, str(usage.total_tokens if usage else None)))

print("\n== 流式 reasoning_content（深度思考）==")
t0 = time.time()
reasoning, answer = [], []
stream = client.chat.completions.create(
    model="deepseek-v4-flash",
    reasoning_effort="high",
    messages=[
        {"role": "user", "content": "一个笼子里有鸡和兔共 35 个头、94 只脚，各几只？请说明推理步骤"}
    ],
    stream=True,
)
for chunk in stream:
    for choice in chunk.choices:
        delta = choice.delta
        rc = (delta.model_extra or {}).get("reasoning_content")
        if rc:
            reasoning.append(rc)
        if delta.content:
            answer.append(delta.content)
reasoning_text = "".join(reasoning)
answer_text = "".join(answer)
print(f"{time.time()-t0:.1f}s")
print(" reasoning:", (reasoning_text or "(无)")[:160].replace("\n", " "))
print(" content  :", answer_text[:120].replace("\n", " "))
results.append(check("流式 reasoning_content", bool(reasoning_text.strip()), f"{len(reasoning_text)} 字"))
results.append(check("流式正文", bool(answer_text.strip()), f"{len(answer_text)} 字"))

print("\n== 多轮对话 ==")
resp = client.chat.completions.create(
    model="doubao-fast",
    messages=[
        {"role": "user", "content": "我叫小明，记住这个名字"},
        {"role": "assistant", "content": "好的，小明，我记住了。"},
        {"role": "user", "content": "我叫什么名字？只回答名字"},
    ],
)
text = resp.choices[0].message.content or ""
print(" content:", text[:60])
results.append(check("多轮对话", "小明" in text, text[:20]))

print("\n== 别名 / 未知模型回退 ==")
for name in ("gpt-4o", "no-such-model"):
    resp = client.chat.completions.create(
        model=name,
        messages=[{"role": "user", "content": "回复：OK"}],
    )
    text = resp.choices[0].message.content or ""
    print(f" {name:<14} -> model={resp.model}, content={text[:30]}")
    results.append(check(f"回退 {name}", bool(text.strip()), f"{len(text)} 字"))

passed = sum(1 for r in results if r)
print(f"\n通过 {passed}/{len(results)}")
raise SystemExit(0 if passed == len(results) else 1)
