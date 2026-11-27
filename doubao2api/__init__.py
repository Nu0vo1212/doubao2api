"""doubao2api —— 把本机豆包（Doubao）桌面客户端的登录态封装成 OpenAI 兼容接口。

模块划分：
    config       配置（环境变量 / .env）
    credentials  从本机豆包客户端提取并解密登录 Cookie
    models       模型目录与档位映射
    upstream     /chat/completion 上游客户端与 SSE 解析
    openai_api   OpenAI 协议翻译
    server       FastAPI 应用
"""

__version__ = "1.0.0"
