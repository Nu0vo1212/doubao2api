import json, os, sys, time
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
print("API Key:", (KEY[:11] + "…" + KEY[-4:]) if KEY else "(未取到)")

print("== 控制面板 ==")
r = httpx.get(f"{BASE}/", timeout=30)
print("HTTP", r.status_code, "html", "doubao2api" in r.text, len(r.text), "bytes")
r = httpx.get(f"{BASE}/api/overview", timeout=30, headers=H)
d = r.json()
print("HTTP", r.status_code, "models:", len(d["models"]), "health:", d["health"]["status"])
print("logo:", httpx.get(f"{BASE}/static/logo.png", timeout=30).status_code)
print("无 key 访问:", httpx.get(f"{BASE}/v1/models", timeout=30).status_code)

print("\n== /v1/models ==")
r = httpx.get(f"{BASE}/v1/models", timeout=30, headers=H)
print("HTTP", r.status_code)
data = r.json()
print("count:", len(data["data"]))
for m in data["data"][:3]:
    print(" ", json.dumps(m, ensure_ascii=False))
print("  ...")

print("\n== /v1/chat/completions (non-stream) ==")
t0 = time.time()
r = httpx.post(f"{BASE}/v1/chat/completions", json={
    "model": "deepseek-v4-flash",
    "messages": [
        {"role": "system", "content": "你是简洁助手，回答不超过20字。"},
        {"role": "user", "content": "用一句话介绍你自己"},
    ],
}, timeout=120, headers=H)
print("HTTP", r.status_code, f"{time.time()-t0:.1f}s")
body = r.json()
print(json.dumps(body, ensure_ascii=False, indent=1)[:1200])
print("conv header:", r.headers.get("x-doubao-conversation-id"))

print("\n== /v1/chat/completions (stream) ==")
t0 = time.time()
chunks = []
with httpx.stream("POST", f"{BASE}/v1/chat/completions", json={
    "model": "kimi-k3.1-pro",
    "messages": [{"role": "user", "content": "数一下 1 到 5，只输出数字"}],
    "stream": True,
    "stream_options": {"include_usage": True},
}, timeout=120, headers=H) as resp:
    print("HTTP", resp.status_code)
    for line in resp.iter_lines():
        if not line:
            continue
        if line.startswith("data: "):
            payload = line[6:]
            if payload == "[DONE]":
                print("[DONE]")
                break
            obj = json.loads(payload)
            if "error" in obj:
                print("ERROR", obj)
                break
            choices = obj.get("choices") or []
            if obj.get("usage"):
                print("usage:", obj["usage"])
            if not choices:
                continue
            ch = choices[0]
            delta = ch.get("delta", {})
            if delta.get("content"):
                chunks.append(delta["content"])
            if ch.get("finish_reason"):
                print("finish_reason:", ch["finish_reason"])
print(f"{time.time()-t0:.1f}s  text:", "".join(chunks))
