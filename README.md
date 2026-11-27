# doubao2api

把 **本机已登录的豆包（Doubao）桌面客户端** 封装成 **OpenAI 兼容 API**。

不需要逆向签名、不需要抓包：直接读取客户端本地保存的登录 Cookie，
调用客户端使用的 `/chat/completion` 接口，再把 SSE 转成 OpenAI 协议。

```
OpenAI SDK / Cherry Studio / DSH / LobeChat …
            │  POST /v1/chat/completions
            ▼
       doubao2api  ──  读取本机豆包客户端 Cookie
            │  POST www.doubao.com/chat/completion
            ▼
        豆包（对话模式 / 工作模式，12 个模型可切）
```

---

## 特性

- ✅ `/v1/models`、`/v1/chat/completions`（流式 + 非流式）、`/v1/completions`
- ✅ **自动读取并解密** 豆包客户端 Cookie（Chromium AES-GCM + Windows DPAPI）
- ✅ 12 个模型：豆包快速/专家、豆包 2.1、DeepSeek V4、Kimi K3、GLM 5.3 …
- ✅ 思考过程映射为 `reasoning_content`
- ✅ 上游频控（`710022002`）自动重试，鉴权失败（`710012000`）明确报 401
- ✅ 单文件依赖，纯 Python，无 Go/Node 工具链

---

## 快速开始

### 1. 环境要求

- Windows（Cookie 解密依赖 DPAPI）
- Python 3.10+
- 已安装并 **登录** 豆包桌面客户端（可以先关掉，也可以保持运行）

### 2. 启动

双击 `start.bat`，或：

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python run.py
```

默认监听 `http://127.0.0.1:9876`。

### 3. 自检

```powershell
python run.py cookie     # 看登录态是否读到
python run.py models     # 看模型清单
python run.py check      # 逐个模型实测（会真实发请求）
```

`check` 全绿说明一切就绪：

```
✅ doubao-fast              可以
✅ deepseek-v4-flash        可以
...
通过 12/12
```

### 4. 端到端测试

```powershell
python run.py                    # 另开一个窗口把服务跑起来
python tests\smoke_http.py       # 裸 HTTP：模型列表 / 非流式 / 流式
python tests\smoke_extra.py      # 多轮 / 回退 / 空 messages / reasoning / 旧版 completions
python tests\sdk_smoke.py        # 官方 openai SDK（需 pip install openai）
```

### 5. 调用

```bash
curl http://127.0.0.1:9876/v1/models
```

```bash
curl http://127.0.0.1:9876/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "deepseek-v4-flash",
    "messages": [{"role":"user","content":"你好"}],
    "stream": true
  }'
```

OpenAI SDK：

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:9876/v1", api_key="not-needed")
resp = client.chat.completions.create(
    model="kimi-k3.1-pro",
    messages=[{"role": "user", "content": "用一句话解释量子纠缠"}],
)
print(resp.choices[0].message.content)
```

---

## 模型清单

| 模型名 | 模式 | model_item_key | 上下文 |
|---|---|---|---|
| `doubao-fast` | 对话 | `0` | - |
| `doubao-expert` | 对话 | `3` | - |
| `auto` | 工作 | `9` | 256,000 |
| `doubao-2.1-lite` | 工作 | `seed-lite-7b` | 256,000 |
| `doubao-2.1-pro` | 工作 | `5` | 256,000 |
| `deepseek-v4-flash` | 工作 | `person-deepseek-v4-1-flash-261017` | 300,000 |
| `deepseek-v4-pro` | 工作 | `person-deepseek-v4-pro-ga-260813` | 300,000 |
| `kimi-k3` | 工作 | `person-kimi-k3-261111` | 300,000 |
| `kimi-k3.1-pro` | 工作 | `person-kimi-k3-1-pro-261111` | 300,000 |
| `kimi-k3.1-pro-fast` | 工作 | `person-kimi-k3-1-pro-highspeed-261111` | 300,000 |
| `glm-5.3` | 工作 | `person-glm-5-3-261111` | 300,000 |
| `glm-5.3-flash` | 工作 | `person-glm-5-3-flash-261111` | 300,000 |

别名：`doubao` / `deepseek` → `deepseek-v4-flash`，`fast` → `doubao-fast`，
`expert` → `doubao-expert`，`kimi` → `kimi-k3.1-pro`，`glm` → `glm-5.3`，
`gpt-4o` → `deepseek-v4-flash`。未知模型名回退到 `DOUBAO_DEFAULT_MODEL`。

> 模型清单来自豆包客户端「工作」档位的实测结果。豆包调整模型后，
> 修改 `doubao2api/models.py` 里的 `CATALOG` 即可。

---

## 配置

复制 `.env.example` 为 `.env` 后按需修改，或直接用环境变量。

| 变量 | 默认值 | 说明 |
|---|---|---|
| `DOUBAO_HOST` | `127.0.0.1` | 监听地址 |
| `DOUBAO_PORT` | `9876` | 监听端口 |
| `DOUBAO_API_KEY` | 空 | 非空时要求 `Authorization: Bearer <key>` |
| `DOUBAO_COOKIE` | 空 | 手动指定 cookie，填了就跳过客户端提取 |
| `DOUBAO_USER_DATA_DIR` | 自动探测 | 豆包客户端 User Data 目录 |
| `DOUBAO_DEFAULT_MODEL` | `deepseek-v4-flash` | 未指定 / 未知模型时的兜底 |
| `DOUBAO_MAX_CONCURRENCY` | `1` | 上游并发数（豆包对并发敏感，建议 1） |
| `DOUBAO_MAX_RETRIES` | `2` | 频控错误重试次数 |
| `DOUBAO_TIMEOUT` | `300` | 上游超时（秒） |
| `DOUBAO_COOKIE_REFRESH` | `300` | Cookie 缓存刷新间隔（秒） |
| `DOUBAO_DEVICE_ID` / `DOUBAO_WEB_ID` | 自动生成 | 设备面参数，自动持久化 |

### 登录态从哪来

1. 读取 `%LOCALAPPDATA%\Doubao\User Data\Local State` 里的 `os_crypt.encrypted_key`
2. 用 Windows DPAPI（当前用户）解出 AES-256-GCM 主密钥
3. 以共享读方式打开 `Default\Network\Cookies`，在内存里用 SQLite 查询
4. 解密 `sessionid` / `sid_tt` / `ttwid` 等 cookie，拼成上游请求头

客户端运行时也能读取（用 `FILE_SHARE_READ|WRITE|DELETE` 打开，不落临时文件）。

### 如果自动提取失败

1. 确认豆包客户端已登录（打开客户端能看到头像）
2. 手动导出 cookie 填到 `DOUBAO_COOKIE`，至少包含：
   `sessionid; sessionid_ss; sid_tt; sid_guard; uid_tt; uid_tt_ss; ttwid; passport_csrf_token`

---

## 端点

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 服务信息 |
| GET | `/healthz` | 健康检查（含登录态摘要） |
| GET | `/v1/models` | 模型列表 |
| GET | `/v1/models/{id}` | 单个模型 |
| POST | `/v1/chat/completions` | 对话补全（`stream` 支持） |
| POST | `/v1/completions` | 旧版文本补全 |

### 多轮对话

豆包 `/chat/completion` 只接受单条文本，所以网关默认把 `messages`
压成一段（`系统：… / 用户：… / 助手：… / 用户：<最后一问>`）。

想复用豆包侧会话（保留服务端上下文）可以传会话 id：

```http
POST /v1/chat/completions
x-doubao-conversation-id: 38456991439983362
```

响应头也会返回 `x-doubao-conversation-id`。

---

## 错误映射

| 上游 | 下游 HTTP | 说明 |
|---|---|---|
| `710012000` / `user invalid` | 401 | 登录态失效，重新登录客户端 |
| `710022004` | 503 | 触发风控/滑块验证，不重试 |
| `710022002` | 429 | 频控，自动退避重试 |
| 其它上游错误 | 502 | 原样透传错误信息 |
| 连接失败 | 502 | 网络/代理问题 |

---

## 项目结构

```
doubao2api/
├── run.py                  命令行入口（serve / check / models / cookie）
├── start.bat               Windows 一键启动
├── requirements.txt
├── .env.example
├── tests/
│   ├── smoke_http.py       裸 HTTP 冒烟
│   ├── smoke_extra.py      边界与 reasoning
│   └── sdk_smoke.py        官方 openai SDK 端到端
└── doubao2api/
    ├── config.py           配置
    ├── credentials.py      客户端 Cookie 提取与解密
    ├── models.py           模型目录
    ├── upstream.py         /chat/completion 客户端 + SSE 解析
    ├── openai_api.py       OpenAI 协议翻译
    └── server.py           FastAPI 应用
```

---

## 注意事项

- 仅供个人学习研究，请遵守豆包用户协议，不要用于商业用途或高并发滥用。
- 豆包可能随时调整协议；接口失效时先跑 `python run.py check` 定位。
- 默认并发为 1，串行调用最稳；调大后更容易触发频控。
- 豆包不返回 token 用量，`usage` 字段是按字符粗略估算的。
- `reasoning_content` 只有**标题级文案**（如「正在思考求解鸡兔同笼问题」），
  豆包不下发完整思维链；且只有「工作」档位带深度思考的模型才会出，
  用 `reasoning_effort: high` 更容易触发。

## 致谢

协议细节参考了以下开源项目的实测结论：

- [hj01857655/doubao2api](https://github.com/hj01857655/doubao2api)
- [yyydsz/doubao2api](https://github.com/yyydsz/doubao2api)
- [Hu410/Doubao2api](https://github.com/Hu410/Doubao2api)
