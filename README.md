# newapi-tool-bridge

OpenAI / Anthropic 兼容的 tool-calling 桥接代理。

将不支持原生 tool calling 的上游 API（如 DeepSeek free tier）包装为支持 `tools` / `tool_choice` / `parallel_tool_calls` 的 OpenAI 兼容端点，同时支持 Anthropic Messages API (`/v1/messages`) 的完整转换。

## 功能

- **虚拟 tool calling**：将 OpenAI tools 定义注入 system prompt，解析模型输出的 JSON 为标准 `tool_calls` 响应
- **原生 tool calling 直通**：对支持原生 tool calling 的模型（如 `deepseek-v4-pro`）直接透传，零延迟
- **Anthropic Messages API**：完整支持 `/v1/messages`，包括 `tool_use` / `tool_result` / `thinking` block 转换
- **模型映射**：将外部模型名映射到上游模型名（如 `deepseek-chat` → `deepseek-v4-flash`）
- **SSE 流式**：支持 OpenAI 和 Anthropic 两种流式格式
- **零依赖**：纯 Python 标准库，`http.server` + `urllib`

## 快速开始

### Docker

```bash
docker build -t tool-bridge .
docker run -d \
  -e UPSTREAM_BASE_URL=http://your-upstream:3000 \
  -e UPSTREAM_AUTH_HEADER="Bearer your-key" \
  -e MODEL_MAP_JSON='{"deepseek-chat":"deepseek-v4-flash"}' \
  -p 8080:8080 \
  tool-bridge
```

### Docker Compose

```bash
cp .env.example .env
# 编辑 .env 填入你的配置
docker compose up -d
```

### 直接运行

```bash
UPSTREAM_BASE_URL=http://127.0.0.1:3000 \
UPSTREAM_AUTH_HEADER="Bearer your-key" \
MODEL_MAP_JSON='{"deepseek-chat":"deepseek-v4-flash"}' \
python tool_bridge.py
```

## 环境变量

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `HOST` | `0.0.0.0` | 监听地址 |
| `PORT` | `8080` | 监听端口 |
| `UPSTREAM_BASE_URL` | `http://127.0.0.1:3000` | 上游 API 地址 |
| `UPSTREAM_AUTH_HEADER` | (空) | 上游认证头，如 `Bearer sk-xxx` |
| `UPSTREAM_TIMEOUT_SECONDS` | `240` | 上游请求超时 |
| `UPSTREAM_EXTRA_BODY_JSON` | `{}` | 追加到上游请求的额外字段 |
| `MODEL_MAP_JSON` | `{}` | 模型名映射 |
| `ALLOW_UNMAPPED_MODEL_PASSTHROUGH` | `true` | 未映射模型是否直通 |
| `NATIVE_TOOL_MODELS_JSON` | `[]` | 支持原生 tool calling 的模型列表 |
| `PUBLIC_MODEL_IDS_JSON` | `[]` | `/v1/models` 返回的模型 ID 列表 |
| `TOOL_PROMPT_PREAMBLE` | (内置) | 虚拟 tool calling 的 prompt 前言 |

## 端点

- `GET /v1/models` — 列出可用模型
- `POST /v1/chat/completions` — OpenAI Chat Completions
- `POST /v1/messages` — Anthropic Messages API
- `GET /health` — 健康检查
- 其他路径 — 原样转发到上游

## 虚拟 Tool Calling 原理

对于不支持原生 `tools` 参数的上游模型：

1. 将 `tools` 定义、`tool_choice` 规则注入 system prompt
2. 上游模型以非流式方式生成响应
3. 解析响应中的 JSON `{"tool_calls": [...]}` 或 `{"assistant_response": "..."}`
4. 转换为标准 OpenAI `tool_calls` 格式返回

对于支持原生 tool calling 的模型（`NATIVE_TOOL_MODELS_JSON`），请求直接透传，无额外处理。
