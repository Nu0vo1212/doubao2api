<div align="center">
  <img src="doubao2api/static/logo.png" alt="doubao2api" width="120">
  <h1>doubao2api</h1>
  <p><b>把本机已登录的<em>豆包桌面客户端</em>封装成 OpenAI 兼容 API</b></p>
</div>

<p align="center">
  <img src="https://img.shields.io/badge/version-0.0.1-blue" alt="Version">
  <img src="https://img.shields.io/badge/protocol-OpenAI%20compatible-orange" alt="Protocol">
  <img src="https://img.shields.io/badge/platform-Windows%20%7C%20Python%203.10%2B-lightgrey" alt="Platform">
  <img src="https://img.shields.io/badge/panel-acrylic%20UI-ff8fab" alt="Panel">
</p>

---

doubao2api 把**已经登录的豆包（Doubao）Windows 客户端**变成一个本地 OpenAI 网关。
它不逆向签名、不抓包、不注入进程：直接读取客户端自己保存的登录 Cookie，
调用客户端使用的 `/chat/completion` 接口，再把 SSE 事件流翻译成 OpenAI 协议。

```
OpenAI SDK / Cherry Studio / LobeChat / Dify …
                │  POST /v1/chat/completions
                ▼
        doubao2api  ──  读取并解密本机客户端 Cookie
                │  POST www.doubao.com/chat/completion
                ▼
        豆包（对话模式 快速/专家，工作模式 12 个模型）
```

单进程、纯 Python，**不需要 Go / Node 工具链，不需要浏览器自动化**。
一个账号一个进程，默认串行调用；上游频控自动退避，登录态失效明确返回 401。

> **控制面板**：启动后打开 <http://127.0.0.1:9876/> —— 内置亚克力风格的网页面板，
> 可查看登录态、模型目录、一键复制接入代码，并直接在浏览器里做流式对话测试。
> 面板是单页应用，静态资源只有 `index.html` 和一个 logo，无构建步骤。

## 为什么做这个

说白了一句话：**豆包自带的 harness 一般，不如 DeepSeek 那套，但模型本身不差，所以把模型"摘"出来，用顺手的 harness 去跑。**

- 豆包桌面客户端把会话编排、工具调用、上下文管理、代码执行这一整套 harness 全包在自己壳里：
  不能换客户端、不能接 IDE、不能自定义 system prompt、更不能拿第三方 agent 框架驱动它。
- 同样是国产模型，DeepSeek 那边的 harness（配合 Cline / Claude Code / Cherry Studio 这类前端）用起来明显更顺：
  提示词能自己写、工具链能自己配、上下文能自己控。
- 于是干脆把豆包**降级成一个标准模型接口**：Cookie 复用客户端已经登录好的，协议翻译成 OpenAI，
  剩下的 harness 换成你喜欢的那个。

这样做带来的实际好处：

| 以前 | 现在 |
|---|---|
| 只能在豆包客户端里聊 | 任意 OpenAI 兼容客户端 / SDK / IDE 插件都能用 |
| 系统提示词、温度、上下文全由客户端决定 | system prompt、多轮历史由调用方完全掌控 |
| 换个账号要重新登录客户端 | 多账号池，按积分自动选号、失败自动换号 |
| 用一次就得开一次客户端窗口 | 本地 HTTP 服务，脚本、批处理、CI 都能调 |

它不是"更聪明的豆包"，而是**把豆包接到更好的 harness 上**：模型还是那个模型，方向盘换你手里的。

## 快速开始

### 环境要求

- Windows（Cookie 解密依赖 DPAPI，仅当前 Windows 用户可用）
- Python 3.10+
- 已安装并**登录**过豆包桌面客户端

### 安装与启动

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python run.py
```

也可以直接双击 `start.bat`（会自动建 venv、装依赖、起服务）。

默认监听 `http://127.0.0.1:9876`：

| 入口 | 说明 |
|---|---|
| <http://127.0.0.1:9876/> | 控制面板 |
| <http://127.0.0.1:9876/v1> | OpenAI 兼容 Base URL |
| <http://127.0.0.1:9876/healthz> | 健康检查（含登录态摘要） |

### 自检

```powershell
python run.py cookie     # 登录态是否读到（脱敏输出）
python run.py models     # 打印模型清单
python run.py check      # 逐个模型真实请求一遍
```

`check` 全绿说明整条链路通了：

```
✅ doubao-fast              可以
✅ deepseek-v4-flash        可以
...
通过 12/12
```

### 调用

```bash
curl http://127.0.0.1:9876/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "deepseek-v4-flash",
    "messages": [{"role": "user", "content": "你好"}],
    "stream": true
  }'
```

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:9876/v1", api_key="not-needed")
resp = client.chat.completions.create(
    model="kimi-k3.1-pro",
    messages=[{"role": "user", "content": "用一句话解释量子纠缠"}],
)
print(resp.choices[0].message.content)
```

## 控制面板

面板与网关同源，不需要额外端口，也不需要单独部署。

| 页面 | 内容 |
|---|---|
| **概览** | 登录态（来源 / sessionid 脱敏 / 缺失字段 / 缓存年龄）、模型数、上游并发、版本与运行时长、快速接入片段、模型速览 |
| **账号** | 多账号池：增删改、行内改积分、换 Cookie、刷新积分、恢复状态、切换路由策略，并显示下一个会被选中的账号 |
| **对话** | 选模型、思考强度（low / medium / high）、流式开关，实时显示 `reasoning_content` 折叠块、耗时、首字延迟、token 估算与会话 ID，可中途停止 |
| **模型** | `/v1/models` 全量表格（模式、`model_item_key`、上下文窗口），一键复制 ID 或跳到对话 |
| **接入** | Base URL、端点清单、curl / Python SDK / 第三方客户端配置说明，均可一键复制 |
| **设置** | 面板侧 API Key（仅存 localStorage）、主题（浅色 / 深色 / 跟随系统）、服务端只读配置 |

面板使用的只读接口是 `GET /api/overview`（登录态摘要 + 服务配置 + 模型目录，**不含明文 Cookie**）。
鉴权是强制的：面板在回环地址会自动向 `GET /api/panel-key` 取一次密钥（该接口只对本机回环开放），
你不需要手动粘贴；服务监听在非回环地址时，请在「设置」里手动填入 API Key。

动效遵循「少而准」：页面切换 8px 上浮淡入、卡片子元素 30–150ms 错峰出现、数字滚动、
流式输出尾部闪烁光标、状态点脉冲、主题切换只过渡颜色；系统开启「减少动效」时全部降级为静态。

## 特性

### 协议与模型

| 能力 | 说明 |
|---|---|
| OpenAI 子集 | `/v1/models`、`/v1/chat/completions`（流式 + 非流式）、`/v1/completions` |
| 模型目录 | 12 个：对话模式 快速/专家，工作模式 豆包 2.1 / DeepSeek V4 / Kimi K3 / GLM 5.3 |
| 别名回退 | `gpt-4o`、`deepseek`、`kimi`、`glm` 等常见叫法自动映射，未知模型回退默认模型 |
| 多轮对话 | 自动把 `messages` 压成一段 prompt；也可传 `x-doubao-conversation-id` 复用服务端会话 |
| 思考过程 | 豆包 thinking_block 映射为 `reasoning_content`（仅标题级文案，见「已知限制」） |
| usage | 上游不返回用量，按字符粗略估算，保证 SDK 侧字段不为空 |

### 凭证与稳定性

| 能力 | 说明 |
|---|---|
| 自动提取 | 读 `Local State` 的 `os_crypt.encrypted_key` → DPAPI → AES-256-GCM 解 `Cookies` |
| 不落临时文件 | 以共享读打开 SQLite 原始字节，用 `Connection.deserialize` 在内存查询 |
| 缓存与降级 | Cookie 缓存 300 秒（可配）；刷新失败时继续使用上一次成功的登录态 |
| 手动兜底 | 设 `DOUBAO_COOKIE` 可直接跳过客户端提取 |
| 频控重试 | `710022002` 自动指数退避重试；`710012000` 直接 401；风控滑块 `710022004` 不重试 |
| 并发控制 | 默认串行（豆包对并发敏感），可调 `DOUBAO_MAX_CONCURRENCY` |
| 多账号池 | 存多个账号，按积分从高到低自动选号；失效 / 积分耗尽自动摘出并换号重试 |

### 多账号池

配置了账号后，每次请求都会**按积分从高到低**挑一个账号；积分未知的排后面，同分时最久未用的优先。
账号为空时自动退回本机客户端登录态，行为与单账号版本一致。

- 账号存在 `.doubao2api-accounts.json`（含 Cookie，已 gitignore，不会入库）
- 面板「账号」页可增删改、行内改积分、换 Cookie、「导入本机账号」把当前登录态存成一个账号
- 换号时机会：**正文还没开始吐**之前遇到 `auth`（失效）/ `risk`（风控）/ `rate`（频控）错误会自动换下一个号；
  已经吐出正文就只报错不换号，避免下游收到半截内容
- 失败记账：`auth` 错误把账号标成「已失效」，「积分 / 额度 / 余额 / quota」类报错把积分归零并标记「积分耗尽」，
  两者都会退出轮换；修好后在面板点「恢复」（或重新填积分）即可重新参与
- 路由策略：`credits`（默认，积分优先）/ `round_robin`（轮询），面板右上角随时切换

积分怎么来：豆包没有公开文档，这里用的是积分面板背后的接口
`POST /commerce/benefit_supply/credit/get_credit_num_optional_tasks`（取 `data.credit_info.total_credit_num`），
带上设备面参数就能拿到真实余额：

- 面板「账号」页每行点「刷新积分」查单个，或点「刷新全部积分」一次查完；打开账号页时也会自动补查（1 小时内缓存）
- 概览页「登录态」卡片底部会显示账号池已知积分合计
- 也可以手填积分（手填后 1 小时内不会被自动刷新覆盖）
- 接口若变更，用 `DOUBAO_CREDITS_ENDPOINT` / `DOUBAO_CREDITS_PATH` 覆盖，不影响调用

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
`gpt-4o` → `deepseek-v4-flash`。也可以直接传 `model_item_key`。
豆包调整模型后，改 `doubao2api/models.py` 的 `CATALOG` 即可。

## 配置

复制 `.env.example` 为 `.env` 后按需修改，或直接用环境变量。

| 变量 | 默认值 | 说明 |
|---|---|---|
| `DOUBAO_HOST` | `127.0.0.1` | 监听地址 |
| `DOUBAO_PORT` | `9876` | 监听端口（面板同端口） |
| `DOUBAO_API_KEY` | 自动生成 | **鉴权强制开启**；下游必须带 `Authorization: Bearer <key>`。留空则生成 `sk-doubao-…` 并持久化，`python run.py key` 可查看 |
| `DOUBAO_COOKIE` | 空 | 手动指定 cookie，填了就跳过客户端提取 |
| `DOUBAO_USER_DATA_DIR` | 自动探测 | 豆包客户端 User Data 目录 |
| `DOUBAO_DEFAULT_MODEL` | `deepseek-v4-flash` | 未指定 / 未知模型时的兜底 |
| `DOUBAO_MAX_CONCURRENCY` | `1` | 上游并发数，建议保持 1 |
| `DOUBAO_MAX_RETRIES` | `2` | 频控错误重试次数 |
| `DOUBAO_TIMEOUT` | `300` | 上游超时（秒） |
| `DOUBAO_COOKIE_REFRESH` | `300` | Cookie 缓存刷新间隔（秒） |
| `DOUBAO_DEVICE_ID` / `DOUBAO_WEB_ID` | 自动生成 | 设备面参数，自动持久化到 `.doubao2api-state.json` |
| `DOUBAO_ACCOUNT_STRATEGY` | `credits` | 多账号路由策略：`credits` 积分优先 / `round_robin` 轮询 |
| `DOUBAO_CREDITS_ENDPOINT` | 空（内置） | 积分查询端点，留空就用豆包积分面板同款接口；可填相对路径或完整 URL |
| `DOUBAO_CREDITS_PATH` | `data.credit_info.total_credit_num` | 从积分响应里取值的 JSON 路径 |
| `DOUBAO_LOG_LEVEL` | `info` | 日志级别 |

### 鉴权（强制，不可关闭）

所有 `/v1/*` 与 `/api/overview` 都要求 `Authorization: Bearer <API Key>`，缺省一律 401。
密钥来源优先级：

1. 环境变量 / `.env` 里的 `DOUBAO_API_KEY`
2. `.doubao2api-state.json` 里已持久化的 `api_key`
3. 都没有 → 启动时生成 `sk-doubao-<32 hex>` 并写回状态文件

```powershell
python run.py key     # 打印当前密钥
```

```bash
curl http://127.0.0.1:9876/v1/models \
  -H "Authorization: Bearer $(python run.py key)"
```

### 登录态从哪来

1. 读 `<User Data>/Local State` 里的 `os_crypt.encrypted_key`
2. 用 Windows DPAPI（当前用户）解出 AES-256-GCM 主密钥
3. 以共享读方式打开 `Default/Network/Cookies`，在内存里用 SQLite 查询
4. 解密 `sessionid` / `sid_tt` / `ttwid` 等 cookie，拼成上游请求头

### 如果自动提取失败

1. 确认豆包客户端已登录（打开客户端能看到头像）
2. **豆包客户端运行时会独占 `Cookies` 文件**：此时自动提取会失败并给出提示。
   关掉客户端后点面板「刷新状态」或重启服务即可；服务已缓存的登录态不受影响。
3. 仍然不行就手动导出 cookie 填到 `DOUBAO_COOKIE`，至少包含：
   `sessionid; sessionid_ss; sid_tt; sid_guard; uid_tt; uid_tt_ss; ttwid; passport_csrf_token`

## 端点

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/` | 否 | 控制面板（HTML） |
| GET | `/info` | 否 | 服务信息（JSON） |
| GET | `/healthz` | 否 | 健康检查（含登录态摘要） |
| GET | `/api/panel-key` | 否（仅回环） | 面板自举取密钥 |
| GET | `/api/overview` | 是 | 面板只读快照 |
| GET | `/api/accounts` | 是 | 账号池快照（积分 / 状态 / 使用次数 / 下一个选中的账号） |
| POST | `/api/accounts` | 是 | 新增账号（`name` / `cookie` / `credits` / `note`） |
| POST | `/api/accounts/import-client` | 是 | 把本机客户端登录态存成一个账号 |
| PUT | `/api/accounts/settings` | 是 | 切换路由策略（`strategy`） |
| PATCH | `/api/accounts/{id}` | 是 | 改名称 / Cookie / 积分 / 备注 / 状态 |
| DELETE | `/api/accounts/{id}` | 是 | 删除账号 |
| POST | `/api/accounts/{id}/refresh` | 是 | 探测积分（需配 `DOUBAO_CREDITS_ENDPOINT`） |
| GET | `/v1/models` | 是 | 模型列表 |
| GET | `/v1/models/{id}` | 是 | 单个模型 |
| POST | `/v1/chat/completions` | 是 | 对话补全（`stream` 支持） |
| POST | `/v1/completions` | 是 | 旧版文本补全 |

### 多轮对话

豆包 `/chat/completion` 只接受单条文本，所以网关默认把 `messages`
压成一段（`系统：… / 用户：… / 助手：… / 用户：<最后一问>`）。
想复用豆包侧会话（保留服务端上下文）可以传会话 id：

```http
POST /v1/chat/completions
x-doubao-conversation-id: 38456991439983362
```

响应头与响应体里都会带回 `x-doubao-conversation-id` / `doubao_conversation_id`。

## 错误映射

| 上游 | 下游 HTTP | 说明 |
|---|---|---|
| `710012000` / `user invalid` | 401 | 登录态失效，重新登录客户端 |
| `710022004` | 503 | 触发风控 / 滑块验证，不重试 |
| `710022002` | 429 | 频控，自动退避重试 |
| 其它上游错误 | 502 | 原样透传错误信息 |
| 连接失败 | 502 | 网络 / 代理问题 |

## 测试

服务跑起来后，三个脚本覆盖不同层次：

```powershell
python tests\smoke_http.py    # 裸 HTTP：模型列表 / 非流式 / 流式
python tests\smoke_extra.py   # 多轮 / 未知模型回退 / 空 messages / reasoning / 旧版 completions
python tests\sdk_smoke.py     # 官方 openai SDK（需 pip install openai）
```

`sdk_smoke.py` 覆盖：`models.list()`、非流式、流式 + `stream_options.include_usage`、
流式 `reasoning_content`、多轮对话、别名与未知模型回退，全部通过时退出码为 0。

## 项目结构

```
doubao2api/
├── run.py                    命令行入口（serve / check / models / cookie）
├── start.bat                 Windows 一键启动
├── requirements.txt
├── .env.example
├── tests/
│   ├── smoke_http.py         裸 HTTP 冒烟
│   ├── smoke_extra.py        边界与 reasoning
│   └── sdk_smoke.py          官方 openai SDK 端到端
└── doubao2api/
    ├── config.py             配置（环境变量 / .env / config.json）
    ├── credentials.py        客户端 Cookie 提取与解密
    ├── accounts.py           多账号池（积分路由 / 失败标记 / 积分探测）
    ├── models.py             模型目录与档位映射
    ├── upstream.py           /chat/completion 客户端 + SSE 解析
    ├── openai_api.py         OpenAI 协议翻译
    ├── server.py             FastAPI 应用（面板 + API）
    └── static/
        ├── index.html        控制面板（单文件，无构建）
        └── logo.png          面板与 README 图标
```

## 已知限制

- **`reasoning_content` 只有标题级文案**（如「正在思考求解鸡兔同笼问题」），
  豆包不下发完整思维链；只有部分工作档位模型会出，`reasoning_effort: high` 更容易触发，
  GLM 系列实测不下发 thinking_block。
- **`usage` 是估算值**：CJK 每字 1 token，其余每 4 字符 1 token，不能当计费依据。
- **豆包客户端运行时会独占 Cookies 文件**，冷启动（服务先起、客户端已运行）会提取失败；
  关闭客户端后重启服务即可，之后靠缓存维持。
- 图片输入只做占位（`[图片]`），豆包多模态上传协议未实现。
- 豆包随时可能调整协议；接口失效时先跑 `python run.py check` 定位。

## 注意事项

- 仅供个人学习研究，请遵守豆包用户协议，不要用于商业用途或高并发滥用。
- 登录态等价于账号权限：`DOUBAO_COOKIE`、`.env`、`.doubao2api-state.json` 都不要提交到仓库。
