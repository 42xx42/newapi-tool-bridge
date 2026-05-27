# newapi-tool-bridge

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](https://www.gnu.org/licenses/gpl-3.0) [![Community](https://img.shields.io/badge/Community-Linux.do-orange.svg)](https://linux.do)

OpenAI / Anthropic 兼容的 tool-calling 桥接代理。

将不支持原生 tool calling 的上游 API 包装为支持 `tools` / `tool_choice` / `parallel_tool_calls` 的 OpenAI 兼容端点，同时支持 Anthropic Messages API (`/v1/messages`) 的完整转换。

## 功能

- **虚拟 tool calling**：XML 触发信号 + 流式实时检测，将模型输出解析为标准 `tool_calls`
- **实时流式**：流式请求不再强制 `stream=false`，触发信号可在流中即时检测
- **解析失败重试**：自动分类截断/语法错误并重试，提高 tool calling 成功率
- **原生 tool calling 直通**：对支持原生 tool calling 的模型直接透传
- **Anthropic Messages API**：完整支持 `/v1/messages`，含 `tool_use` / `tool_result` / `thinking` block
- **reasoning_content 保留**：OpenAI 路径保留 `reasoning_content`，Anthropic 路径转为 `thinking` block
- **基本 Schema 校验**：校验 tool name 和 required 参数
- **零依赖**：纯 Python 标准库，单文件 ~2200 行

## 致谢

本项目借鉴了 [Toolify](https://github.com/funnycups/Toolify) 的核心设计理念，包括：
- XML 触发信号格式 (`<Function_xxxx_Start/>`)
- 流式触发信号检测 (`StreamingFunctionCallDetector`)
- FC 失败三分类 (`no_fc` / `truncated` / `syntax_error`)
- 解析失败自动重试逻辑
- XML 函数调用解析 (ElementTree + regex fallback)

Toolify 同样采用 GPL-3.0-or-later 许可证。

感谢 [Linux.do](https://linux.do) 社区对项目的支持与贡献。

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
| `FC_ERROR_RETRY` | `true` | 解析失败时是否自动重试 |
| `FC_ERROR_RETRY_MAX_ATTEMPTS` | `3` | 最大重试次数 |

## 端点

- `GET /v1/models` — 列出可用模型
- `POST /v1/chat/completions` — OpenAI Chat Completions（流式/非流式）
- `POST /v1/messages` — Anthropic Messages API（流式/非流式）
- `GET /health` — 健康检查
- 其他路径 — 原样转发到上游

## 虚拟 Tool Calling 原理

对于不支持原生 `tools` 参数的上游模型：

1. 将 `tools` 定义注入 system prompt，指示模型使用 XML 触发信号格式
2. 模型输出随机触发信号 `<Function_xxxx_Start/>` + `<function_calls>` XML 块
3. 流式路径：`StreamingFunctionCallDetector` 逐 chunk 检测触发信号，think 块内不误判
4. 非流式路径：响应完成后解析 XML，失败则 fallback 到旧 JSON 解析器
5. 解析失败时按分类（截断→续写，语法错误→重写）自动重试
6. 转换为标准 OpenAI `tool_calls` 格式返回

## 许可证

[GNU General Public License v3.0 or later](https://www.gnu.org/licenses/gpl-3.0)
