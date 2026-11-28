import json
import os
import time

import httpx

BASE = "http://127.0.0.1:9876"


def _load_key():
    key = os.environ.get("DOUBAO_API_KEY", "").strip()
    if key:
        return key
    try:
        with open(".doubao2api-state.json", encoding="utf-8") as fh:
            return json.load(fh).get("api_key", "")
    except OSError:
        return ""


KEY = _load_key()
H = {"Authorization": f"Bearer {KEY}"} if KEY else {}


def chat(payload, **kw):
    r = httpx.post(f"{BASE}/v1/chat/completions", json=payload, timeout=180, headers=H, **kw)
    return r


print("== 对话模式 doubao-fast（验证 STREAM_MSG_NOTIFY 首块）==")
r = chat({"model": "doubao-fast", "messages": [{"role": "user", "content": "说三个字：你好呀"}]})
print("HTTP", r.status_code, "->", r.json()["choices"][0]["message"]["content"])

print("\n== 多轮对话 ==")
r = chat({
    "model": "deepseek-v4-flash",
    "messages": [
        {"role": "user", "content": "我叫小明，记住这个名字"},
        {"role": "assistant", "content": "好的，小明，我记住了。"},
        {"role": "user", "content": "我叫什么名字？只回答名字"},
    ],
})
print("HTTP", r.status_code, "->", r.json()["choices"][0]["message"]["content"])

print("\n== 未知模型回退 ==")
r = chat({"model": "no-such-model", "messages": [{"role": "user", "content": "回复：OK"}]})
body = r.json()
print("HTTP", r.status_code, "model:", body.get("model"), "->", body["choices"][0]["message"]["content"][:60])

print("\n== 空 messages 报错 ==")
r = chat({"model": "auto", "messages": []})
print("HTTP", r.status_code, "->", json.dumps(r.json(), ensure_ascii=False)[:160])

print("\n== 流式 reasoning_content（工作模式深度思考）==")
reasoning = []
text = []
t0 = time.time()
with httpx.stream("POST", f"{BASE}/v1/chat/completions", json={
    "model": "deepseek-v4-flash",
    "messages": [{"role": "user", "content": "9.11 和 9.9 哪个大？简短回答"}],
    "stream": True,
}, timeout=180, headers=H) as resp:
    for line in resp.iter_lines():
        if not line or not line.startswith("data: "):
            continue
        payload = line[6:]
        if payload == "[DONE]":
            break
        obj = json.loads(payload)
        for ch in obj.get("choices") or []:
            d = ch.get("delta") or {}
            if d.get("reasoning_content"):
                reasoning.append(d["reasoning_content"])
            if d.get("content"):
                text.append(d["content"])
print(f"{time.time()-t0:.1f}s")
print("reasoning:", ("".join(reasoning) or "(无)")[:200])
print("content  :", "".join(text)[:200])

print("\n== 旧版 /v1/completions ==")
r = httpx.post(f"{BASE}/v1/completions", json={"model": "auto", "prompt": "回复两个字：完成"}, timeout=120, headers=H)
print("HTTP", r.status_code, "->", r.json()["choices"][0]["text"][:60])
