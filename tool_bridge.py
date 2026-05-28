# SPDX-License-Identifier: GPL-3.0-or-later
#
# newapi-tool-bridge: OpenAI/Anthropic tool-calling bridge proxy
# Copyright (C) 2026 42xx42
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# ---
# This project incorporates design concepts from Toolify
# (https://github.com/funnycups/Toolify), licensed under GPL-3.0-or-later.
# Key borrowed concepts: XML trigger signal format, StreamingFunctionCallDetector,
# FC failure classification (no_fc/truncated/syntax_error), parse-retry logic,
# and XML-based function call parsing with ElementTree + regex fallback.

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import string
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib import error, parse, request


class ConfigError(ValueError):
    """Raised when configuration is invalid."""


class UpstreamHTTPError(Exception):
    def __init__(self, status_code: int, body: bytes, headers: dict[str, str]) -> None:
        super().__init__(f"upstream returned {status_code}")
        self.status_code = status_code
        self.body = body
        self.headers = headers


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"invalid boolean value: {value}")


def _parse_int(value: str | None, default: int) -> int:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise ConfigError(f"invalid integer value: {value}") from exc


def _parse_json_object(value: str | None, default: dict[str, Any]) -> dict[str, Any]:
    if value is None or value.strip() == "":
        return dict(default)
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSON object: {value}") from exc
    if not isinstance(parsed, dict):
        raise ConfigError("expected a JSON object")
    return parsed


def _parse_json_string_list(value: str | None, default: list[str]) -> list[str]:
    if value is None or value.strip() == "":
        return list(default)
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSON list: {value}") from exc
    if not isinstance(parsed, list):
        raise ConfigError("expected a JSON array")
    items: list[str] = []
    for item in parsed:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError("JSON string list entries must be non-empty strings")
        items.append(item.strip())
    return items


def _normalize_requested_model_name(value: str) -> str:
    normalized = value.strip()
    # Claude Code can append local context-window hints such as "[1m]".
    # Upstream OpenAI-compatible providers typically do not recognize them.
    while normalized.endswith("[1m]"):
        normalized = normalized[:-4].rstrip()
    return normalized


def _generate_trigger_signal() -> str:
    tag = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(4))
    return f"<Function_{tag}_Start/>"


def _remove_think_blocks(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)


def _find_trigger_signal_outside_think(text: str, trigger_signal: str) -> int:
    pos = 0
    while True:
        idx = text.find(trigger_signal, pos)
        if idx < 0:
            return -1
        depth = 0
        in_tag = False
        valid = True
        for i in range(idx):
            if text[i] == "<":
                if i + 7 <= len(text) and text[i:i+7] == "</think":
                    if depth > 0:
                        depth -= 1
                    in_tag = True
                    continue
                if i + 7 <= len(text) and text[i:i+7] == "<think>":
                    depth += 1
                    continue
                in_tag = True
            elif text[i] == ">" and in_tag:
                in_tag = False
        if depth == 0:
            return idx
        pos = idx + len(trigger_signal)
    return -1


_THINK_OPEN_RE = re.compile(r"<think>", re.IGNORECASE)
_THINK_CLOSE_RE = re.compile(r"</think>", re.IGNORECASE)


class StreamingFunctionCallDetector:
    __slots__ = ("trigger_signal", "buffer", "trigger_detected", "think_depth", "think_open_re", "think_close_re")

    def __init__(self, trigger_signal: str) -> None:
        self.trigger_signal = trigger_signal
        self.buffer = ""
        self.trigger_detected = False
        self.think_depth = 0

    def process_chunk(self, content: str) -> tuple[bool, str]:
        if self.trigger_detected:
            self.buffer += content
            return True, ""
        self.buffer += content
        search_start = max(0, len(self.buffer) - len(content) - len(self.trigger_signal))
        region = self.buffer[search_start:]
        for i, ch in enumerate(region):
            if ch == "<":
                if region[i:i+7].lower() == "<think>":
                    self.think_depth += 1
                elif region[i:i+8].lower() == "</think>":
                    if self.think_depth > 0:
                        self.think_depth -= 1
        if self.think_depth > 0:
            return False, content
        if self.trigger_signal in self.buffer:
            idx = self.buffer.find(self.trigger_signal)
            self.trigger_detected = True
            before = self.buffer[:idx]
            return True, before
        return False, content


@dataclass
class AppConfig:
    host: str = "0.0.0.0"
    port: int = 8080
    upstream_base_url: str = "http://127.0.0.1:3000"
    upstream_timeout_seconds: int = 240
    upstream_auth_header: str | None = None
    upstream_extra_body: dict[str, Any] = field(default_factory=dict)
    model_map: dict[str, str] = field(default_factory=dict)
    allow_unmapped_model_passthrough: bool = True
    native_tool_models: set[str] = field(default_factory=set)
    public_model_ids: list[str] = field(default_factory=list)
    tool_prompt_preamble: str = "You are behind a compatibility bridge for structured tool calling."
    trigger_signal: str = ""
    fc_error_retry: bool = True
    fc_error_retry_max_attempts: int = 3
    max_concurrent_requests: int = 64

    @classmethod
    def from_env(cls) -> "AppConfig":
        config = cls(
            host=os.environ.get("HOST", "0.0.0.0").strip(),
            port=_parse_int(os.environ.get("PORT"), 8080),
            upstream_base_url=os.environ.get("UPSTREAM_BASE_URL", "http://127.0.0.1:3000").rstrip("/"),
            upstream_timeout_seconds=_parse_int(os.environ.get("UPSTREAM_TIMEOUT_SECONDS"), 240),
            upstream_auth_header=(os.environ.get("UPSTREAM_AUTH_HEADER") or "").strip() or None,
            upstream_extra_body=_parse_json_object(os.environ.get("UPSTREAM_EXTRA_BODY_JSON"), {}),
            model_map={
                str(k).strip(): str(v).strip()
                for k, v in _parse_json_object(os.environ.get("MODEL_MAP_JSON"), {}).items()
            },
            allow_unmapped_model_passthrough=_parse_bool(
                os.environ.get("ALLOW_UNMAPPED_MODEL_PASSTHROUGH"),
                True,
            ),
            native_tool_models=set(
                _parse_json_string_list(
                    os.environ.get("NATIVE_TOOL_MODELS_JSON"),
                    [],
                )
            ),
            public_model_ids=_parse_json_string_list(
                os.environ.get("PUBLIC_MODEL_IDS_JSON"),
                [],
            ),
            tool_prompt_preamble=(
                os.environ.get("TOOL_PROMPT_PREAMBLE")
                or "You are behind a compatibility bridge for structured tool calling."
            ).strip(),
            trigger_signal=(
                os.environ.get("TRIGGER_SIGNAL", "").strip()
                or _generate_trigger_signal()
            ),
            fc_error_retry=_parse_bool(os.environ.get("FC_ERROR_RETRY"), True),
            fc_error_retry_max_attempts=_parse_int(os.environ.get("FC_ERROR_RETRY_MAX_ATTEMPTS"), 3),
            max_concurrent_requests=_parse_int(os.environ.get("MAX_CONCURRENT_REQUESTS"), 64),
        )
        if not config.upstream_base_url:
            raise ConfigError("UPSTREAM_BASE_URL must not be empty")
        if config.port < 0 or config.port > 65535:
            raise ConfigError("PORT must be between 0 and 65535")
        return config

    def resolve_upstream_model(self, requested_model: str) -> str:
        requested_model = _normalize_requested_model_name(requested_model)
        if requested_model in self.model_map:
            return self.model_map[requested_model]
        if self.allow_unmapped_model_passthrough:
            return requested_model
        raise ConfigError(f"no upstream mapping found for model={requested_model!r}")

    def should_passthrough_native_tools(self, requested_model: str) -> bool:
        requested_model = _normalize_requested_model_name(requested_model)
        upstream_model = self.resolve_upstream_model(requested_model)
        return (
            requested_model in self.native_tool_models
            or upstream_model in self.native_tool_models
        )

    def list_public_model_ids(self) -> list[str]:
        if self.public_model_ids:
            return list(self.public_model_ids)
        seen: set[str] = set()
        ordered: list[str] = []
        for model_id in self.model_map:
            if model_id not in seen:
                ordered.append(model_id)
                seen.add(model_id)
        for model_id in self.native_tool_models:
            if model_id not in seen:
                ordered.append(model_id)
                seen.add(model_id)
        return ordered


@dataclass(frozen=True)
class ParsedToolCall:
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ParsedAssistantOutput:
    assistant_response: str | None
    tool_calls: list[ParsedToolCall]


def _serialize_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        rendered: list[str] = []
        for item in content:
            if isinstance(item, str):
                rendered.append(item)
                continue
            if not isinstance(item, dict):
                rendered.append(json.dumps(item, ensure_ascii=False))
                continue
            item_type = item.get("type")
            if item_type in {"text", "input_text", "output_text"} and isinstance(item.get("text"), str):
                rendered.append(item["text"])
                continue
            if item_type == "image_url":
                image_url = item.get("image_url")
                if isinstance(image_url, dict) and isinstance(image_url.get("url"), str):
                    rendered.append(f"[Image URL: {image_url['url']}]")
                    continue
            rendered.append(json.dumps(item, ensure_ascii=False))
        return "\n".join(part for part in rendered if part).strip()
    return json.dumps(content, ensure_ascii=False)


def _normalize_openai_tool_calls(tool_calls: Any) -> list[dict[str, Any]]:
    if not isinstance(tool_calls, list):
        return []
    normalized: list[dict[str, Any]] = []
    for item in tool_calls:
        if not isinstance(item, dict):
            continue
        function_payload = item.get("function")
        name = None
        arguments = None
        if isinstance(function_payload, dict):
            name = function_payload.get("name")
            arguments = function_payload.get("arguments")
        if not isinstance(name, str) or not name.strip():
            name = item.get("name")
            arguments = item.get("arguments")
        if isinstance(name, str) and name.strip():
            normalized.append(
                {
                    "id": item.get("id"),
                    "name": name.strip(),
                    "arguments": arguments,
                }
            )
    return normalized


def _parse_arguments(raw_arguments: Any) -> dict[str, Any]:
    if isinstance(raw_arguments, dict):
        return raw_arguments
    if isinstance(raw_arguments, str):
        stripped = raw_arguments.strip()
        if not stripped:
            return {}
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return {"input": stripped}
        if isinstance(parsed, dict):
            return parsed
        return {"input": parsed}
    if raw_arguments is None:
        return {}
    return {"input": raw_arguments}


def _normalize_messages(messages: Any) -> list[dict[str, str]]:
    if not isinstance(messages, list):
        raise ValueError("messages must be an array")
    tool_name_by_id: dict[str, str] = {}
    normalized: list[dict[str, str]] = []

    for item in messages:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip().lower()
        if role not in {"system", "user", "assistant", "tool"}:
            continue

        if role == "tool":
            tool_call_id = str(item.get("tool_call_id") or "").strip()
            tool_name = str(item.get("name") or "").strip() or tool_name_by_id.get(tool_call_id, "unknown_tool")
            normalized.append(
                {
                    "role": "user",
                    "content": (
                        f"Tool `{tool_name}` returned for tool_call_id `{tool_call_id or 'unknown'}`:\n"
                        f"{_serialize_content(item.get('content'))}"
                    ).strip(),
                }
            )
            continue

        content = _serialize_content(item.get("content"))
        tool_calls = _normalize_openai_tool_calls(item.get("tool_calls"))
        if role == "assistant" and tool_calls:
            summary = []
            for tool_call in tool_calls:
                tool_call_id = tool_call.get("id")
                if isinstance(tool_call_id, str) and tool_call_id:
                    tool_name_by_id[tool_call_id] = tool_call["name"]
                summary.append(
                    {
                        "name": tool_call["name"],
                        "arguments": _parse_arguments(tool_call.get("arguments")),
                    }
                )
            summary_text = "Assistant requested tool calls:\n" + json.dumps(
                summary,
                ensure_ascii=False,
                indent=2,
            )
            content = "\n\n".join(part for part in [content, summary_text] if part).strip()
        if content:
            normalized.append({"role": role, "content": content})

    return normalized


def _anthropic_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        stripped = content.strip()
        return [{"type": "text", "text": stripped}] if stripped else []
    if isinstance(content, list):
        return [item for item in content if isinstance(item, dict)]
    return []


def _serialize_anthropic_block(block: dict[str, Any], include_thinking: bool = False) -> str:
    block_type = str(block.get("type") or "").strip()
    if block_type == "text" and isinstance(block.get("text"), str):
        return block["text"]
    if block_type == "thinking" and include_thinking and isinstance(block.get("thinking"), str):
        return block["thinking"]
    if block_type == "redacted_thinking" and include_thinking and isinstance(block.get("data"), str):
        return f"[Redacted thinking: {block['data']}]"
    if block_type == "image":
        source = block.get("source")
        if isinstance(source, dict):
            media_type = source.get("media_type") or "image"
            source_type = source.get("type") or "source"
            return f"[Image: {media_type} via {source_type}]"
        return "[Image]"
    if block_type == "tool_use":
        name = block.get("name") or "unknown_tool"
        tool_input = block.get("input")
        return f"[Tool use: {name} {json.dumps(tool_input, ensure_ascii=False)}]"
    if block_type == "tool_result":
        tool_use_id = block.get("tool_use_id") or "unknown"
        result_content = _serialize_content(block.get("content"))
        if bool(block.get("is_error")):
            return f"[Tool result error for {tool_use_id}] {result_content}".strip()
        return f"[Tool result for {tool_use_id}] {result_content}".strip()
    return json.dumps(block, ensure_ascii=False)


def _serialize_anthropic_blocks_to_text(content: Any, include_thinking: bool = False) -> str:
    parts = [
        _serialize_anthropic_block(block, include_thinking=include_thinking)
        for block in _anthropic_blocks(content)
    ]
    return "\n".join(part for part in parts if part).strip()


def _normalize_anthropic_system_messages(system: Any) -> list[dict[str, Any]]:
    if system is None:
        return []
    if isinstance(system, str):
        content = system.strip()
        return [{"role": "system", "content": content}] if content else []
    if isinstance(system, list):
        content = _serialize_anthropic_blocks_to_text(system)
        return [{"role": "system", "content": content}] if content else []
    if isinstance(system, dict):
        content = _serialize_anthropic_blocks_to_text([system])
        return [{"role": "system", "content": content}] if content else []
    return []


def _normalize_anthropic_messages(messages: Any) -> list[dict[str, Any]]:
    if not isinstance(messages, list):
        raise ValueError("messages must be an array")

    normalized: list[dict[str, Any]] = []
    tool_name_by_id: dict[str, str] = {}

    def flush_text(role: str, text_parts: list[str], tool_calls: list[dict[str, Any]] | None = None) -> None:
        content = "\n".join(part for part in text_parts if part).strip()
        if role == "assistant":
            if not content and not tool_calls:
                return
            message: dict[str, Any] = {"role": "assistant", "content": content}
            if tool_calls:
                message["tool_calls"] = tool_calls
            normalized.append(message)
            return
        if content:
            normalized.append({"role": role, "content": content})

    for item in messages:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip().lower()
        if role not in {"user", "assistant"}:
            continue

        blocks = _anthropic_blocks(item.get("content"))
        if not blocks and isinstance(item.get("content"), str):
            blocks = [{"type": "text", "text": str(item["content"])}]

        if role == "user":
            text_parts: list[str] = []
            for block in blocks:
                block_type = str(block.get("type") or "").strip()
                if block_type == "tool_result":
                    flush_text("user", text_parts)
                    text_parts = []
                    tool_use_id = str(block.get("tool_use_id") or "").strip()
                    tool_name = tool_name_by_id.get(tool_use_id, str(block.get("name") or "").strip() or "unknown_tool")
                    tool_content = _serialize_content(block.get("content"))
                    if bool(block.get("is_error")):
                        tool_content = f"Tool execution failed:\n{tool_content}".strip()
                    tool_message: dict[str, Any] = {
                        "role": "tool",
                        "tool_call_id": tool_use_id or f"toolu_{uuid.uuid4().hex[:24]}",
                        "name": tool_name,
                        "content": tool_content,
                    }
                    normalized.append(tool_message)
                    continue
                rendered = _serialize_anthropic_block(block)
                if rendered:
                    text_parts.append(rendered)
            flush_text("user", text_parts)
            continue

        assistant_text_parts: list[str] = []
        assistant_tool_calls: list[dict[str, Any]] = []
        for block in blocks:
            block_type = str(block.get("type") or "").strip()
            if block_type in {"thinking", "redacted_thinking"}:
                continue
            if block_type == "tool_use":
                tool_call_id = str(block.get("id") or "").strip() or f"toolu_{uuid.uuid4().hex[:24]}"
                tool_name = str(block.get("name") or "").strip()
                if tool_name:
                    tool_name_by_id[tool_call_id] = tool_name
                assistant_tool_calls.append(
                    {
                        "id": tool_call_id,
                        "type": "function",
                        "function": {
                            "name": tool_name or "unknown_tool",
                            "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False, separators=(",", ":")),
                        },
                    }
                )
                continue
            rendered = _serialize_anthropic_block(block)
            if rendered:
                assistant_text_parts.append(rendered)
        flush_text("assistant", assistant_text_parts, assistant_tool_calls)

    return normalized


def _normalize_anthropic_tools(tools: Any) -> list[dict[str, Any]]:
    if not isinstance(tools, list):
        return []
    normalized: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name") or "").strip()
        if not name:
            continue
        normalized.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": tool.get("description") or "",
                    "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
                },
            }
        )
    return normalized


def _normalize_anthropic_tool_choice(tool_choice: Any) -> Any:
    if tool_choice is None:
        return "auto"
    if isinstance(tool_choice, str):
        normalized = tool_choice.strip().lower()
        if normalized in {"auto", "none"}:
            return normalized
        if normalized in {"any", "required"}:
            return "required"
        return "auto"
    if isinstance(tool_choice, dict):
        choice_type = str(tool_choice.get("type") or "").strip().lower()
        if choice_type in {"auto", "none"}:
            return choice_type
        if choice_type in {"any", "required"}:
            return "required"
        if choice_type == "tool":
            name = str(tool_choice.get("name") or "").strip()
            if name:
                return {"type": "function", "function": {"name": name}}
    return "auto"


def _build_openai_payload_from_anthropic(payload: dict[str, Any]) -> dict[str, Any]:
    requested_model = str(payload.get("model") or "").strip()
    if not requested_model:
        raise ValueError("model is required")

    openai_payload: dict[str, Any] = {}
    for key, value in payload.items():
        if key in {"messages", "system", "tools", "tool_choice", "stream", "thinking"}:
            continue
        if key == "stop_sequences":
            openai_payload["stop"] = value
            continue
        openai_payload[key] = value

    openai_payload["model"] = requested_model
    openai_payload["messages"] = _normalize_anthropic_system_messages(payload.get("system")) + _normalize_anthropic_messages(payload.get("messages"))
    openai_payload["stream"] = bool(payload.get("stream"))

    tools = _normalize_anthropic_tools(payload.get("tools"))
    if tools:
        openai_payload["tools"] = tools
        openai_payload["tool_choice"] = _normalize_anthropic_tool_choice(payload.get("tool_choice"))
        openai_payload["parallel_tool_calls"] = True

    return openai_payload


def _anthropic_stop_reason_from_openai(finish_reason: str | None, content_blocks: list[dict[str, Any]]) -> str | None:
    if any(block.get("type") == "tool_use" for block in content_blocks):
        return "tool_use"
    if finish_reason in {None, ""}:
        return None
    if finish_reason == "stop":
        return "end_turn"
    if finish_reason == "tool_calls":
        return "tool_use"
    if finish_reason == "length":
        return "max_tokens"
    if finish_reason == "content_filter":
        return "end_turn"
    return finish_reason


def _build_thinking_signature(text: str) -> str:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return base64.b64encode(digest).decode("ascii")


def _anthropic_usage_from_openai(usage: Any) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {"input_tokens": 0, "output_tokens": 0}
    input_tokens = int(usage.get("prompt_tokens") or 0)
    output_tokens = int(usage.get("completion_tokens") or 0)
    result = {"input_tokens": input_tokens, "output_tokens": output_tokens}
    if isinstance(usage.get("cache_creation_input_tokens"), int):
        result["cache_creation_input_tokens"] = usage["cache_creation_input_tokens"]
    if isinstance(usage.get("cache_read_input_tokens"), int):
        result["cache_read_input_tokens"] = usage["cache_read_input_tokens"]
    return result


def _anthropic_message_from_openai_response(
    upstream_response: dict[str, Any],
    requested_model: str,
    had_tools: bool = False,
    trigger_signal: str = "",
) -> dict[str, Any]:
    choices = upstream_response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("upstream returned no choices")
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise ValueError("upstream returned invalid message")

    content_blocks: list[dict[str, Any]] = []
    reasoning_content = message.get("reasoning_content")
    if isinstance(reasoning_content, str) and reasoning_content.strip():
        content_blocks.append(
            {
                "type": "thinking",
                "thinking": reasoning_content,
                "signature": _build_thinking_signature(reasoning_content),
            }
        )

    native_tool_calls = _normalize_openai_tool_calls(message.get("tool_calls"))
    raw_content = _serialize_content(message.get("content"))

    parsed_output: ParsedAssistantOutput | None = None
    if had_tools and not native_tool_calls:
        if trigger_signal:
            parsed_output = _parse_function_calls_xml(raw_content, trigger_signal)
        if parsed_output is None:
            parsed_output = _parse_virtual_tool_output(raw_content) if had_tools and not native_tool_calls else None

    tool_calls_to_emit = native_tool_calls
    if parsed_output and parsed_output.tool_calls:
        tool_calls_to_emit = [
            {
                "id": f"call_{uuid.uuid4().hex[:24]}",
                "name": tool_call.name,
                "arguments": tool_call.arguments,
            }
            for tool_call in parsed_output.tool_calls
        ]

    for tool_call in tool_calls_to_emit:
        content_blocks.append(
            {
                "type": "tool_use",
                "id": str(tool_call.get("id") or f"toolu_{uuid.uuid4().hex[:24]}"),
                "name": tool_call["name"],
                "input": (
                    tool_call["arguments"]
                    if isinstance(tool_call.get("arguments"), dict)
                    else _parse_arguments(tool_call.get("arguments"))
                ),
            }
        )

    if parsed_output is not None:
        rendered_content = parsed_output.assistant_response or ""
    else:
        rendered_content = raw_content
    if rendered_content:
        content_blocks.append({"type": "text", "text": rendered_content})

    finish_reason = choice.get("finish_reason")
    stop_reason = _anthropic_stop_reason_from_openai(str(finish_reason) if finish_reason is not None else None, content_blocks)

    response_id = str(upstream_response.get("id") or f"msg_{uuid.uuid4().hex}")
    if not response_id.startswith("msg_"):
        response_id = f"msg_{response_id.replace('-', '')}"

    return {
        "id": response_id,
        "type": "message",
        "role": "assistant",
        "content": content_blocks,
        "model": requested_model,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": _anthropic_usage_from_openai(upstream_response.get("usage")),
    }


def _has_tool_history(messages: Any) -> bool:
    if not isinstance(messages, list):
        return False
    for item in messages:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip().lower()
        if role == "tool":
            return True
        if role == "assistant" and _normalize_openai_tool_calls(item.get("tool_calls")):
            return True
    return False


def _build_tool_instruction(
    tools: list[dict[str, Any]],
    tool_choice: Any,
    parallel_tool_calls: bool,
    preamble: str,
    trigger_signal: str,
) -> str:
    tool_defs: list[dict[str, Any]] = []
    for tool in tools:
        function_payload = tool.get("function")
        if not isinstance(function_payload, dict):
            continue
        tool_defs.append(
            {
                "name": function_payload.get("name"),
                "description": function_payload.get("description") or "",
                "parameters": function_payload.get("parameters") or {"type": "object", "properties": {}},
            }
        )

    instructions = [
        preamble,
        "Available tools:",
        json.dumps(tool_defs, ensure_ascii=False, indent=2),
        "",
        "When you need to call tools, you MUST output in this EXACT format:",
        f"1. First output the trigger signal: {trigger_signal}",
        "2. Then output the function calls in XML:",
        "<function_calls>",
        "<function_call>",
        "<tool>tool_name</tool>",
        '<args_json>{"key": "value"}</args_json>',
        "</function_call>",
        "</function_calls>",
        "",
        "When you can answer directly without tools, just respond normally — do NOT output the trigger signal or XML.",
        "",
        "Rules:",
        "- The trigger signal MUST appear before any XML function calls.",
        "- The args_json value MUST be valid JSON.",
        "- Never invent tool names.",
        "- You may call multiple tools by adding more <function_call> blocks.",
    ]
    if tool_choice == "required":
        instructions.append("- You MUST call at least one tool.")
    elif isinstance(tool_choice, dict):
        function_payload = tool_choice.get("function")
        if isinstance(function_payload, dict) and isinstance(function_payload.get("name"), str):
            instructions.append(f"- You MUST call the tool `{function_payload['name']}`.")
    elif tool_choice == "none":
        instructions.append("- You must not call any tool.")
    if not parallel_tool_calls:
        instructions.append("- Return at most one tool call.")
    return "\n".join(instructions)


def _extract_code_block(text: str) -> str | None:
    match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    return match.group(1).strip() if match else None


def _extract_first_json_object(text: str) -> str | None:
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def _parse_virtual_tool_output(text: str) -> ParsedAssistantOutput | None:
    candidates: list[str] = []
    stripped = text.strip()
    if stripped:
        candidates.append(stripped)
    code_block = _extract_code_block(stripped)
    if code_block and code_block not in candidates:
        candidates.append(code_block)
    first_object = _extract_first_json_object(stripped)
    if first_object and first_object not in candidates:
        candidates.append(first_object)

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue

        raw_tool_calls = parsed.get("tool_calls")
        if raw_tool_calls is None and "name" in parsed:
            raw_tool_calls = [parsed]

        tool_calls: list[ParsedToolCall] = []
        if isinstance(raw_tool_calls, list):
            for raw_tool_call in raw_tool_calls:
                if not isinstance(raw_tool_call, dict):
                    continue
                name = raw_tool_call.get("name")
                if not isinstance(name, str) or not name.strip():
                    function_payload = raw_tool_call.get("function")
                    if isinstance(function_payload, dict):
                        name = function_payload.get("name")
                if not isinstance(name, str) or not name.strip():
                    continue
                arguments = _parse_arguments(
                    raw_tool_call.get("arguments")
                    if "arguments" in raw_tool_call
                    else (
                        raw_tool_call.get("function", {}).get("arguments")
                        if isinstance(raw_tool_call.get("function"), dict)
                        else raw_tool_call.get("args")
                    )
                )
                tool_calls.append(ParsedToolCall(name=name.strip(), arguments=arguments))

        assistant_response = parsed.get("assistant_response")
        if assistant_response is None:
            assistant_response = parsed.get("content") or parsed.get("response") or parsed.get("answer")
        if assistant_response is not None and not isinstance(assistant_response, str):
            assistant_response = json.dumps(assistant_response, ensure_ascii=False)

        if tool_calls or isinstance(assistant_response, str):
            return ParsedAssistantOutput(
                assistant_response=assistant_response.strip() if isinstance(assistant_response, str) and assistant_response.strip() else None,
                tool_calls=tool_calls,
            )
    return None


def _parse_function_calls_xml(text: str, trigger_signal: str) -> ParsedAssistantOutput | None:
    cleaned = _remove_think_blocks(text)
    trigger_idx = _find_trigger_signal_outside_think(cleaned, trigger_signal)
    if trigger_idx < 0:
        return None
    before_trigger = cleaned[:trigger_idx].strip()
    after_trigger = cleaned[trigger_idx + len(trigger_signal):].strip()

    fc_block_match = re.search(r"<function_calls>(.*)</function_calls>", after_trigger, re.DOTALL)
    if not fc_block_match:
        fc_block_match = re.search(r"<function_calls>(.*)", after_trigger, re.DOTALL)
        if not fc_block_match:
            return None

    fc_content = fc_block_match.group(1)
    tool_calls: list[ParsedToolCall] = []

    try:
        wrapped = f"<function_calls>{fc_content}</function_calls>"
        root = ET.fromstring(wrapped)
        for call_elem in root.iter("function_call"):
            tool_elem = call_elem.find("tool")
            args_elem = call_elem.find("args_json")
            if tool_elem is None or tool_elem.text is None:
                continue
            name = tool_elem.text.strip()
            if not name:
                continue
            args_text = args_elem.text.strip() if args_elem is not None and args_elem.text else "{}"
            args_text = re.sub(r"^<!\[CDATA\[(.*)\]\]>$", r"\1", args_text, flags=re.DOTALL)
            try:
                arguments = json.loads(args_text)
            except json.JSONDecodeError:
                arguments = {"input": args_text}
            if not isinstance(arguments, dict):
                arguments = {"input": arguments}
            tool_calls.append(ParsedToolCall(name=name, arguments=arguments))
    except ET.ParseError:
        for m in re.finditer(r"<tool>\s*(.*?)\s*</tool>\s*<args_json>\s*(.*?)\s*</args_json>", fc_content, re.DOTALL):
            name = m.group(1).strip()
            args_text = re.sub(r"^<!\[CDATA\[(.*)\]\]>$", r"\1", m.group(2).strip(), flags=re.DOTALL)
            try:
                arguments = json.loads(args_text)
            except json.JSONDecodeError:
                arguments = {"input": args_text}
            if not isinstance(arguments, dict):
                arguments = {"input": arguments}
            tool_calls.append(ParsedToolCall(name=name, arguments=arguments))

    if not tool_calls:
        return None

    assistant_response = before_trigger or None
    return ParsedAssistantOutput(assistant_response=assistant_response, tool_calls=tool_calls)


def _validate_tool_args_basic(args: dict[str, Any], parameters: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    required = parameters.get("required")
    if isinstance(required, list):
        for field_name in required:
            if field_name not in args:
                errors.append(f"missing required parameter: {field_name}")
    props = parameters.get("properties")
    if isinstance(props, dict):
        for key, value in args.items():
            schema = props.get(key)
            if not isinstance(schema, dict):
                continue
            expected_type = schema.get("type")
            if not isinstance(expected_type, str):
                continue
            type_map = {"string": str, "number": (int, float), "integer": int, "boolean": bool, "array": list, "object": dict}
            expected = type_map.get(expected_type)
            if expected and not isinstance(value, expected):
                errors.append(f"parameter {key} expected type {expected_type}, got {type(value).__name__}")
    return errors


def _validate_parsed_tools(tool_calls: list[ParsedToolCall], tools: list[dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    tool_schemas: dict[str, dict[str, Any]] = {}
    for tool in tools:
        func = tool.get("function")
        if isinstance(func, dict) and isinstance(func.get("name"), str):
            tool_schemas[func["name"]] = func.get("parameters") or {"type": "object", "properties": {}}
    for tc in tool_calls:
        if tc.name not in tool_schemas:
            errors.append(f"unknown tool: {tc.name}")
            continue
        param_errors = _validate_tool_args_basic(tc.arguments, tool_schemas[tc.name])
        errors.extend(param_errors)
    return errors


def _classify_fc_failure(text: str, trigger_signal: str) -> str:
    cleaned = _remove_think_blocks(text)
    trigger_idx = _find_trigger_signal_outside_think(cleaned, trigger_signal)
    if trigger_idx < 0:
        return "no_fc"
    after = cleaned[trigger_idx + len(trigger_signal):].strip()
    if "<function_calls>" in after and "</function_calls>" not in after:
        return "truncated"
    return "syntax_error"


def _diagnose_fc_parse_error(text: str, trigger_signal: str) -> str:
    failure_type = _classify_fc_failure(text, trigger_signal)
    if failure_type == "no_fc":
        return "No function call trigger signal found in model output."
    if failure_type == "truncated":
        return "Function call XML was truncated — opening tag found but no closing tag."
    return "Function call XML has syntax errors — structure is malformed."


def _get_fc_error_retry_prompt(error_diagnosis: str, original_output: str, trigger_signal: str) -> str:
    return (
        f"Your previous function call output had a syntax error:\n"
        f"{error_diagnosis}\n\n"
        f"Your previous output was:\n{original_output}\n\n"
        f"Please try again. Output the function call using the exact format:\n"
        f"{trigger_signal}\n"
        f"<function_calls>\n"
        f"<function_call>\n"
        f"<tool>tool_name</tool>\n"
        f"<args_json>{{\"key\": \"value\"}}</args_json>\n"
        f"</function_call>\n"
        f"</function_calls>\n\n"
        f"Ensure valid XML structure and valid JSON in args_json."
    )


def _get_fc_continuation_prompt(original_output: str) -> str:
    return (
        f"Your previous function call output was truncated. Continue from where you left off:\n\n"
        f"{original_output}\n\n"
        f"Continue outputting the function call XML, starting from the point where it was cut off."
    )


class BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self) -> None:
        super().server_bind()
        self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        config: AppConfig,
    ) -> None:
        super().__init__(server_address, request_handler_class)
        self.bridge_config = config
        self._concurrency_sem = threading.Semaphore(config.max_concurrent_requests)


class ToolBridgeHandler(BaseHTTPRequestHandler):
    server_version = "newapi-tool-bridge/0.1.0"
    protocol_version = "HTTP/1.1"

    @property
    def config(self) -> AppConfig:
        return self.server.bridge_config  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        print("%s - - [%s] %s" % (self.address_string(), self.log_date_time_string(), fmt % args))

    def _request_path(self) -> str:
        return parse.urlsplit(self.path).path

    def _read_body_bytes(self) -> bytes:
        content_length = int(self.headers.get("Content-Length", "0"))
        return self.rfile.read(content_length) if content_length > 0 else b""

    def _read_json_body(self) -> dict[str, Any]:
        raw = self._read_body_bytes() or b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid JSON request body") from exc
        if not isinstance(payload, dict):
            raise ValueError("request body must be a JSON object")
        return payload

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-API-Key, anthropic-version, anthropic-beta")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _models_payload(self) -> dict[str, Any]:
        created_at = int(time.time())
        return {
            "object": "list",
            "data": [
                {
                    "id": model_id,
                    "object": "model",
                    "created": created_at,
                    "owned_by": "newapi-tool-bridge",
                }
                for model_id in self.config.list_public_model_ids()
            ],
        }

    def _copy_upstream_response(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        self.send_response(status)
        self.send_header("Content-Type", headers.get("Content-Type", "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", headers.get("Cache-Control", "no-store"))
        self.send_header("Connection", "close")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _start_sse_response(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-API-Key, anthropic-version, anthropic-beta")
        self.end_headers()

    def _write_sse_event(self, payload: str) -> None:
        if self.command == "HEAD":
            return
        self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _write_named_sse_event(self, event_name: str, payload: dict[str, Any]) -> None:
        if self.command == "HEAD":
            return
        serialized = json.dumps(payload, ensure_ascii=False)
        self.wfile.write(f"event: {event_name}\n".encode("utf-8"))
        self.wfile.write(f"data: {serialized}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _build_upstream_headers(self, body: bytes | None = None) -> dict[str, str]:
        headers = {"Content-Type": self.headers.get("Content-Type", "application/json")}
        if body is not None:
            headers["Content-Length"] = str(len(body))
        if self.config.upstream_auth_header:
            headers["Authorization"] = self.config.upstream_auth_header
        elif self.headers.get("Authorization"):
            headers["Authorization"] = self.headers["Authorization"]
        elif self.headers.get("X-API-Key"):
            api_key = self.headers["X-API-Key"].strip()
            if api_key:
                headers["Authorization"] = api_key if api_key.lower().startswith("bearer ") else f"Bearer {api_key}"
        if self.headers.get("Accept"):
            headers["Accept"] = self.headers["Accept"]
        return headers

    def _open_upstream_http_connection(self) -> http.client.HTTPConnection:
        parsed = parse.urlsplit(self.config.upstream_base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port
        if parsed.scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=self.config.upstream_timeout_seconds)
        return http.client.HTTPConnection(host, port, timeout=self.config.upstream_timeout_seconds)

    def _stream_virtual_tool_call(
        self,
        payload: dict[str, Any],
        requested_model: str,
        trigger_signal: str,
        tools: list[dict[str, Any]],
        original_messages: list[dict[str, Any]],
    ) -> None:
        upstream_payload = dict(payload)
        upstream_model = self.config.resolve_upstream_model(requested_model)
        upstream_payload["model"] = upstream_model
        upstream_payload["stream"] = True
        upstream_payload.pop("tools", None)
        upstream_payload.pop("tool_choice", None)
        upstream_payload.pop("parallel_tool_calls", None)
        upstream_payload.pop("stream_options", None)
        upstream_payload.pop("functions", None)
        upstream_payload.pop("function_call", None)

        upstream_body = json.dumps(upstream_payload, ensure_ascii=False).encode("utf-8")
        headers = self._build_upstream_headers(upstream_body)
        conn = self._open_upstream_http_connection()
        try:
            conn.request("POST", "/v1/chat/completions", body=upstream_body, headers=headers)
            resp = conn.getresponse()
        except Exception as exc:
            conn.close()
            raise UpstreamHTTPError(502, str(exc).encode("utf-8"), {}) from exc

        if resp.status != HTTPStatus.OK:
            body_bytes = resp.read()
            conn.close()
            raise UpstreamHTTPError(resp.status, body_bytes, dict(resp.getheaders()))

        self._start_sse_response()
        base_chunk = {
            "id": f"chatcmpl-{uuid.uuid4().hex}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": requested_model,
        }
        role_sent = False

        detector = StreamingFunctionCallDetector(trigger_signal)
        accumulated_content = ""
        reasoning_buffer = ""

        def _emit_role() -> None:
            nonlocal role_sent
            if not role_sent:
                self._write_sse_event(json.dumps({**base_chunk, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}, ensure_ascii=False))
                role_sent = True

        def _emit_text_delta(text: str) -> None:
            _emit_role()
            self._write_sse_event(json.dumps({**base_chunk, "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}, ensure_ascii=False))

        def _emit_reasoning_delta(text: str) -> None:
            _emit_role()
            self._write_sse_event(json.dumps({**base_chunk, "choices": [{"index": 0, "delta": {"reasoning_content": text}, "finish_reason": None}]}, ensure_ascii=False))

        try:
            buffer = ""
            while True:
                chunk = resp.read(4096)
                if not chunk:
                    break
                buffer += chunk.decode("utf-8", errors="replace")
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    line = line.strip()
                    if not line or not line.startswith("data: "):
                        continue
                    data_str = line[6:]
                    if data_str.strip() == "[DONE]":
                        continue
                    try:
                        sse_data = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    choices = sse_data.get("choices")
                    if not isinstance(choices, list) or not choices:
                        continue
                    delta = choices[0].get("delta")
                    if not isinstance(delta, dict):
                        continue
                    reasoning_delta = delta.get("reasoning_content")
                    if isinstance(reasoning_delta, str) and reasoning_delta:
                        reasoning_buffer += reasoning_delta
                        _emit_reasoning_delta(reasoning_delta)
                    content_delta = delta.get("content")
                    if isinstance(content_delta, str) and content_delta:
                        detected, text_to_yield = detector.process_chunk(content_delta)
                        if detected:
                            if text_to_yield:
                                _emit_text_delta(text_to_yield)
                            accumulated_content += content_delta
                        else:
                            _emit_text_delta(text_to_yield)
                            accumulated_content += content_delta
        finally:
            conn.close()

        full_content = accumulated_content
        if detector.trigger_detected:
            full_content = detector.buffer
        else:
            self._write_sse_event(json.dumps({**base_chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}, ensure_ascii=False))
            self._write_sse_event("[DONE]")
            return

        parsed_output = _parse_function_calls_xml(full_content, trigger_signal)
        if parsed_output is None:
            parsed_output = _parse_virtual_tool_output(full_content)
        if parsed_output is None and self.config.fc_error_retry:
            upstream_model_for_retry = self.config.resolve_upstream_model(requested_model)
            parsed_output = self._attempt_fc_parse_with_retry(
                full_content, trigger_signal, tools, original_messages, upstream_model_for_retry,
            )
        if parsed_output and parsed_output.tool_calls:
            validation_errors = _validate_parsed_tools(parsed_output.tool_calls, tools)
            if validation_errors and self.config.fc_error_retry:
                upstream_model_for_retry = self.config.resolve_upstream_model(requested_model)
                parsed_output = self._attempt_fc_parse_with_retry(
                    full_content, trigger_signal, tools, original_messages, upstream_model_for_retry,
                )
        if parsed_output and parsed_output.tool_calls:
            self._write_sse_event(
                json.dumps(
                    {
                        **base_chunk,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": idx,
                                            "id": f"call_{uuid.uuid4().hex[:24]}",
                                            "type": "function",
                                            "function": {
                                                "name": tc.name,
                                                "arguments": json.dumps(tc.arguments, ensure_ascii=False, separators=(",", ":")),
                                            },
                                        }
                                        for idx, tc in enumerate(parsed_output.tool_calls)
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
            )
            if parsed_output.assistant_response:
                self._write_sse_event(json.dumps({**base_chunk, "choices": [{"index": 0, "delta": {"content": parsed_output.assistant_response}, "finish_reason": None}]}, ensure_ascii=False))
            self._write_sse_event(json.dumps({**base_chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}, ensure_ascii=False))
        else:
            text = parsed_output.assistant_response if parsed_output and parsed_output.assistant_response else full_content
            if text:
                _emit_text_delta(text)
            self._write_sse_event(json.dumps({**base_chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}, ensure_ascii=False))
        self._write_sse_event("[DONE]")

    def _emit_anthropic_text_delta(self, index: int, text: str) -> None:
        self._write_named_sse_event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": index,
                "delta": {"type": "text_delta", "text": text},
            },
        )

    def _emit_anthropic_thinking_delta(self, index: int, text: str) -> None:
        self._write_named_sse_event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": index,
                "delta": {"type": "thinking_delta", "thinking": text},
            },
        )

    def _emit_anthropic_signature_delta(self, index: int, signature: str) -> None:
        self._write_named_sse_event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": index,
                "delta": {"type": "signature_delta", "signature": signature},
            },
        )

    def _emit_anthropic_tool_use_block(self, index: int, tool_call_id: str, name: str, arguments: dict[str, Any]) -> None:
        self._write_named_sse_event(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": index,
                "content_block": {
                    "type": "tool_use",
                    "id": tool_call_id,
                    "name": name,
                    "input": {},
                },
            },
        )
        tool_input = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
        if tool_input:
            self._write_named_sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "input_json_delta", "partial_json": tool_input},
                },
            )
        self._write_named_sse_event("content_block_stop", {"type": "content_block_stop", "index": index})

    def _stream_virtual_tool_call_anthropic(
        self,
        payload: dict[str, Any],
        requested_model: str,
        trigger_signal: str,
        tools: list[dict[str, Any]],
        original_messages: list[dict[str, Any]],
    ) -> None:
        upstream_payload = dict(payload)
        upstream_model = self.config.resolve_upstream_model(requested_model)
        upstream_payload["model"] = upstream_model
        upstream_payload["stream"] = True
        upstream_payload.pop("tools", None)
        upstream_payload.pop("tool_choice", None)
        upstream_payload.pop("parallel_tool_calls", None)
        upstream_payload.pop("stream_options", None)
        upstream_payload.pop("functions", None)
        upstream_payload.pop("function_call", None)

        upstream_body = json.dumps(upstream_payload, ensure_ascii=False).encode("utf-8")
        headers = self._build_upstream_headers(upstream_body)
        conn = self._open_upstream_http_connection()
        try:
            conn.request("POST", "/v1/chat/completions", body=upstream_body, headers=headers)
            resp = conn.getresponse()
        except Exception as exc:
            conn.close()
            raise UpstreamHTTPError(502, str(exc).encode("utf-8"), {}) from exc

        if resp.status != HTTPStatus.OK:
            body_bytes = resp.read()
            conn.close()
            raise UpstreamHTTPError(resp.status, body_bytes, dict(resp.getheaders()))

        self._start_sse_response()
        msg_id = f"msg_{uuid.uuid4().hex[:24]}"
        self._write_named_sse_event(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": msg_id,
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": requested_model,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            },
        )

        detector = StreamingFunctionCallDetector(trigger_signal)
        accumulated_content = ""
        block_index = 0
        thinking_started = False
        text_started = False
        reasoning_buffer = ""

        def _start_thinking_block(text: str) -> None:
            nonlocal block_index, thinking_started
            if thinking_started:
                self._emit_anthropic_thinking_delta(block_index, text)
                return
            self._write_named_sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": block_index,
                    "content_block": {"type": "thinking", "thinking": "", "signature": ""},
                },
            )
            self._emit_anthropic_thinking_delta(block_index, text)
            thinking_started = True

        def _end_thinking_block() -> None:
            nonlocal block_index, thinking_started
            if thinking_started:
                sig = _build_thinking_signature(reasoning_buffer)
                self._emit_anthropic_signature_delta(block_index, sig)
                self._write_named_sse_event("content_block_stop", {"type": "content_block_stop", "index": block_index})
                block_index += 1
                thinking_started = False

        def _start_text_block(text: str) -> None:
            nonlocal block_index, text_started
            _end_thinking_block()
            if text_started:
                self._emit_anthropic_text_delta(block_index, text)
                return
            self._write_named_sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": block_index,
                    "content_block": {"type": "text", "text": ""},
                },
            )
            self._emit_anthropic_text_delta(block_index, text)
            text_started = True

        try:
            buffer = ""
            while True:
                chunk = resp.read(4096)
                if not chunk:
                    break
                buffer += chunk.decode("utf-8", errors="replace")
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    line = line.strip()
                    if not line or not line.startswith("data: "):
                        continue
                    data_str = line[6:]
                    if data_str.strip() == "[DONE]":
                        continue
                    try:
                        sse_data = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    choices = sse_data.get("choices")
                    if not isinstance(choices, list) or not choices:
                        continue
                    delta = choices[0].get("delta")
                    if not isinstance(delta, dict):
                        continue
                    reasoning_delta = delta.get("reasoning_content")
                    if isinstance(reasoning_delta, str) and reasoning_delta:
                        reasoning_buffer += reasoning_delta
                        _start_thinking_block(reasoning_delta)
                    content_delta = delta.get("content")
                    if isinstance(content_delta, str) and content_delta:
                        detected, text_to_yield = detector.process_chunk(content_delta)
                        if detected:
                            if text_to_yield:
                                _start_text_block(text_to_yield)
                            accumulated_content += content_delta
                        else:
                            _start_text_block(text_to_yield)
                            accumulated_content += content_delta
        finally:
            conn.close()

        full_content = accumulated_content
        if detector.trigger_detected:
            full_content = detector.buffer
            _end_thinking_block()
            if text_started:
                self._write_named_sse_event("content_block_stop", {"type": "content_block_stop", "index": block_index})
                block_index += 1
                text_started = False
        else:
            _end_thinking_block()
            if text_started:
                self._write_named_sse_event("content_block_stop", {"type": "content_block_stop", "index": block_index})
                block_index += 1
                text_started = False
            self._write_named_sse_event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 0},
                },
            )
            self._write_named_sse_event("message_stop", {"type": "message_stop"})
            return

        parsed_output = _parse_function_calls_xml(full_content, trigger_signal)
        if parsed_output is None:
            parsed_output = _parse_virtual_tool_output(full_content)
        if parsed_output is None and self.config.fc_error_retry:
            upstream_model_for_retry = self.config.resolve_upstream_model(requested_model)
            parsed_output = self._attempt_fc_parse_with_retry(
                full_content, trigger_signal, tools, original_messages, upstream_model_for_retry,
            )

        if parsed_output and parsed_output.tool_calls:
            for tc in parsed_output.tool_calls:
                tool_call_id = f"toolu_{uuid.uuid4().hex[:24]}"
                self._emit_anthropic_tool_use_block(block_index, tool_call_id, tc.name, tc.arguments)
                block_index += 1
            if parsed_output.assistant_response:
                self._write_named_sse_event(
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": block_index,
                        "content_block": {"type": "text", "text": ""},
                    },
                )
                self._emit_anthropic_text_delta(block_index, parsed_output.assistant_response)
                self._write_named_sse_event("content_block_stop", {"type": "content_block_stop", "index": block_index})
                block_index += 1
            stop_reason = "tool_use"
        else:
            text = parsed_output.assistant_response if parsed_output and parsed_output.assistant_response else full_content
            if text:
                self._write_named_sse_event(
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": block_index,
                        "content_block": {"type": "text", "text": ""},
                    },
                )
                self._emit_anthropic_text_delta(block_index, text)
                self._write_named_sse_event("content_block_stop", {"type": "content_block_stop", "index": block_index})
                block_index += 1
            stop_reason = "end_turn"

        self._write_named_sse_event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": 0},
            },
        )
        self._write_named_sse_event("message_stop", {"type": "message_stop"})

    def _proxy_upstream_raw(self, method: str, path: str, body: bytes | None = None) -> tuple[int, bytes, dict[str, str]]:
        req = request.Request(
            f"{self.config.upstream_base_url}{path}",
            data=body,
            headers=self._build_upstream_headers(body),
            method=method,
        )
        try:
            with request.urlopen(req, timeout=self.config.upstream_timeout_seconds) as upstream_resp:
                return upstream_resp.status, upstream_resp.read(), dict(upstream_resp.headers.items())
        except error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers.items())

    def _call_upstream_chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = request.Request(
            f"{self.config.upstream_base_url}/v1/chat/completions",
            data=body,
            headers=self._build_upstream_headers(body),
            method="POST",
        )
        try:
            with request.urlopen(req, timeout=self.config.upstream_timeout_seconds) as upstream_resp:
                response_body = upstream_resp.read()
        except error.HTTPError as exc:
            raise UpstreamHTTPError(exc.code, exc.read(), dict(exc.headers.items())) from exc
        parsed = json.loads(response_body.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("upstream returned invalid JSON")
        return parsed

    def _call_upstream_chat_for_requested_model(self, payload: dict[str, Any], requested_model: str) -> dict[str, Any]:
        upstream_model = self.config.resolve_upstream_model(requested_model)
        upstream_payload = dict(payload)
        upstream_payload["model"] = upstream_model
        parsed = self._call_upstream_chat(upstream_payload)
        if requested_model != upstream_model:
            parsed["model"] = requested_model
        return parsed

    def _proxy_native_tool_request(self, payload: dict[str, Any], requested_model: str) -> None:
        upstream_model = self.config.resolve_upstream_model(requested_model)
        upstream_payload = dict(payload)
        upstream_payload["model"] = upstream_model
        body = json.dumps(upstream_payload, ensure_ascii=False).encode("utf-8")
        status, response_body, headers = self._proxy_upstream_raw("POST", self.path, body)
        if status != HTTPStatus.OK or bool(payload.get("stream")):
            self._copy_upstream_response(status, response_body, headers)
            return
        try:
            parsed = json.loads(response_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._copy_upstream_response(status, response_body, headers)
            return
        if isinstance(parsed, dict) and requested_model != upstream_model:
            parsed["model"] = requested_model
            self._send_json(status, parsed)
            return
        self._copy_upstream_response(status, response_body, headers)

    def _build_transformed_payload(self, payload: dict[str, Any]) -> tuple[dict[str, Any], str, bool, str]:
        requested_model = str(payload.get("model") or "").strip()
        if not requested_model:
            raise ValueError("model is required")
        upstream_model = self.config.resolve_upstream_model(requested_model)
        normalized_messages = _normalize_messages(payload.get("messages"))
        tools = payload.get("tools") if isinstance(payload.get("tools"), list) else []
        tool_choice = payload.get("tool_choice", "auto")
        parallel_tool_calls = bool(payload.get("parallel_tool_calls", True))
        stream = bool(payload.get("stream"))
        trigger_signal = self.config.trigger_signal

        upstream_payload = dict(payload)
        upstream_payload["model"] = upstream_model
        upstream_payload["stream"] = False
        upstream_payload["messages"] = normalized_messages
        upstream_payload.pop("tools", None)
        upstream_payload.pop("tool_choice", None)
        upstream_payload.pop("parallel_tool_calls", None)
        upstream_payload.pop("stream_options", None)
        upstream_payload.pop("functions", None)
        upstream_payload.pop("function_call", None)
        if tools:
            upstream_payload["messages"] = normalized_messages + [
                {
                    "role": "system",
                    "content": _build_tool_instruction(
                        tools,
                        tool_choice,
                        parallel_tool_calls,
                        self.config.tool_prompt_preamble,
                        trigger_signal,
                    ),
                }
            ]
        upstream_payload.update(self.config.upstream_extra_body)
        return upstream_payload, requested_model, stream, trigger_signal

    def _attempt_fc_parse_with_retry(
        self,
        text: str,
        trigger_signal: str,
        tools: list[dict[str, Any]],
        original_messages: list[dict[str, Any]],
        upstream_model: str,
    ) -> ParsedAssistantOutput | None:
        if not self.config.fc_error_retry:
            return None
        for attempt in range(self.config.fc_error_retry_max_attempts):
            failure_type = _classify_fc_failure(text, trigger_signal)
            if failure_type == "no_fc":
                return None
            diagnosis = _diagnose_fc_parse_error(text, trigger_signal)
            self.log_message("FC parse retry attempt %d: %s", attempt + 1, diagnosis)
            if failure_type == "truncated":
                retry_prompt = _get_fc_continuation_prompt(text)
            else:
                retry_prompt = _get_fc_error_retry_prompt(diagnosis, text, trigger_signal)
            retry_messages = original_messages + [
                {"role": "assistant", "content": text},
                {"role": "user", "content": retry_prompt},
            ]
            retry_payload: dict[str, Any] = {
                "model": upstream_model,
                "messages": retry_messages,
                "stream": False,
            }
            retry_payload.update(self.config.upstream_extra_body)
            try:
                retry_response = self._call_upstream_chat(retry_payload)
            except (UpstreamHTTPError, ValueError):
                continue
            choices = retry_response.get("choices")
            if not isinstance(choices, list) or not choices:
                continue
            message = choices[0].get("message")
            if not isinstance(message, dict):
                continue
            retry_text = _serialize_content(message.get("content"))
            parsed = _parse_function_calls_xml(retry_text, trigger_signal)
            if parsed and parsed.tool_calls:
                validation_errors = _validate_parsed_tools(parsed.tool_calls, tools)
                if not validation_errors:
                    return parsed
                self.log_message("FC retry validation errors: %s", "; ".join(validation_errors))
            text = retry_text
        return None

    def _response_payload(self, upstream_response: dict[str, Any], requested_model: str, had_tools: bool, trigger_signal: str = "", tools: list[dict[str, Any]] | None = None, original_messages: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        choices = upstream_response.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("upstream returned no choices")
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise ValueError("upstream returned invalid message")
        raw_content = _serialize_content(message.get("content"))
        reasoning_content = message.get("reasoning_content")

        parsed_output: ParsedAssistantOutput | None = None
        if had_tools and trigger_signal:
            parsed_output = _parse_function_calls_xml(raw_content, trigger_signal)
            if parsed_output is None:
                parsed_output = _parse_virtual_tool_output(raw_content)
            if parsed_output is None and tools is not None and original_messages is not None:
                upstream_model = str(upstream_response.get("model") or "")
                parsed_output = self._attempt_fc_parse_with_retry(
                    raw_content, trigger_signal, tools, original_messages, upstream_model,
                )
        elif had_tools:
            parsed_output = _parse_virtual_tool_output(raw_content)

        response_message: dict[str, Any]
        finish_reason = "stop"
        if parsed_output and parsed_output.tool_calls:
            finish_reason = "tool_calls"
            response_message = {
                "role": "assistant",
                "content": parsed_output.assistant_response,
                "tool_calls": [
                    {
                        "id": f"call_{uuid.uuid4().hex[:24]}",
                        "type": "function",
                        "function": {
                            "name": tool_call.name,
                            "arguments": json.dumps(tool_call.arguments, ensure_ascii=False, separators=(",", ":")),
                        },
                    }
                    for tool_call in parsed_output.tool_calls
                ],
            }
        else:
            response_message = {
                "role": "assistant",
                "content": parsed_output.assistant_response if parsed_output and parsed_output.assistant_response is not None else raw_content,
            }
            if isinstance(reasoning_content, str) and reasoning_content.strip():
                response_message["reasoning_content"] = reasoning_content

        payload = {
            "id": str(upstream_response.get("id") or f"chatcmpl-{uuid.uuid4().hex}"),
            "object": "chat.completion",
            "created": int(upstream_response.get("created") or time.time()),
            "model": requested_model,
            "choices": [{"index": 0, "message": response_message, "finish_reason": finish_reason}],
        }
        if isinstance(upstream_response.get("usage"), dict):
            payload["usage"] = upstream_response["usage"]
        return payload

    def _send_streamed_completion(self, payload: dict[str, Any]) -> None:
        self._start_sse_response()
        choice = payload["choices"][0]
        message = choice["message"]
        base = {
            "id": payload["id"],
            "object": "chat.completion.chunk",
            "created": payload["created"],
            "model": payload["model"],
        }
        self._write_sse_event(json.dumps({**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}, ensure_ascii=False))
        if isinstance(message.get("content"), str) and message["content"]:
            self._write_sse_event(json.dumps({**base, "choices": [{"index": 0, "delta": {"content": message["content"]}, "finish_reason": None}]}, ensure_ascii=False))
        if isinstance(message.get("tool_calls"), list) and message["tool_calls"]:
            self._write_sse_event(
                json.dumps(
                    {
                        **base,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": index,
                                            "id": tool_call["id"],
                                            "type": "function",
                                            "function": tool_call["function"],
                                        }
                                        for index, tool_call in enumerate(message["tool_calls"])
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
            )
        self._write_sse_event(json.dumps({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": choice["finish_reason"]}]}, ensure_ascii=False))
        self._write_sse_event("[DONE]")

    def _send_streamed_anthropic_message(self, payload: dict[str, Any]) -> None:
        self._start_sse_response()
        content_blocks = payload.get("content") if isinstance(payload.get("content"), list) else []
        self._write_named_sse_event(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": payload["id"],
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": payload["model"],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {
                        "input_tokens": payload.get("usage", {}).get("input_tokens", 0),
                        "output_tokens": 0,
                    },
                },
            },
        )

        for index, block in enumerate(content_blocks):
            block_type = str(block.get("type") or "").strip()
            if block_type == "thinking":
                self._write_named_sse_event(
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": index,
                        "content_block": {
                            "type": "thinking",
                            "thinking": "",
                            "signature": "",
                        },
                    },
                )
                if isinstance(block.get("thinking"), str) and block["thinking"]:
                    self._write_named_sse_event(
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": index,
                            "delta": {
                                "type": "thinking_delta",
                                "thinking": block["thinking"],
                            },
                        },
                    )
                if isinstance(block.get("signature"), str) and block["signature"]:
                    self._write_named_sse_event(
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": index,
                            "delta": {
                                "type": "signature_delta",
                                "signature": block["signature"],
                            },
                        },
                    )
                self._write_named_sse_event("content_block_stop", {"type": "content_block_stop", "index": index})
                continue

            if block_type == "tool_use":
                self._write_named_sse_event(
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": index,
                        "content_block": {
                            "type": "tool_use",
                            "id": block.get("id"),
                            "name": block.get("name"),
                            "input": {},
                        },
                    },
                )
                tool_input = json.dumps(block.get("input") or {}, ensure_ascii=False, separators=(",", ":"))
                if tool_input:
                    self._write_named_sse_event(
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": index,
                            "delta": {
                                "type": "input_json_delta",
                                "partial_json": tool_input,
                            },
                        },
                    )
                self._write_named_sse_event("content_block_stop", {"type": "content_block_stop", "index": index})
                continue

            self._write_named_sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {"type": "text", "text": ""},
                },
            )
            text = str(block.get("text") or "")
            if text:
                self._write_named_sse_event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {
                            "type": "text_delta",
                            "text": text,
                        },
                    },
                )
            self._write_named_sse_event("content_block_stop", {"type": "content_block_stop", "index": index})

        self._write_named_sse_event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {
                    "stop_reason": payload.get("stop_reason"),
                    "stop_sequence": payload.get("stop_sequence"),
                },
                "usage": {
                    "output_tokens": payload.get("usage", {}).get("output_tokens", 0),
                },
            },
        )
        self._write_named_sse_event("message_stop", {"type": "message_stop"})

    def _send_anthropic_error(self, status: int, message: str, error_type: str = "invalid_request_error") -> None:
        self._send_json(
            status,
            {
                "type": "error",
                "error": {
                    "type": error_type,
                    "message": message,
                },
            },
        )

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-API-Key, anthropic-version, anthropic-beta")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
        self.end_headers()

    def do_GET(self) -> None:
        if not self.server._concurrency_sem.acquire(blocking=False):
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": {"message": "too many concurrent requests", "type": "server_busy"}})
            return
        try:
            if self._request_path() == "/health":
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if self._request_path() == "/v1/models" and self.config.list_public_model_ids():
                self._send_json(HTTPStatus.OK, self._models_payload())
                return
            status, body, headers = self._proxy_upstream_raw("GET", self.path)
            self._copy_upstream_response(status, body, headers)
        finally:
            self.server._concurrency_sem.release()

    def do_HEAD(self) -> None:
        if not self.server._concurrency_sem.acquire(blocking=False):
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": {"message": "too many concurrent requests", "type": "server_busy"}})
            return
        try:
            if self._request_path() == "/health":
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if self._request_path() == "/v1/models" and self.config.list_public_model_ids():
                self._send_json(HTTPStatus.OK, self._models_payload())
                return
            status, body, headers = self._proxy_upstream_raw("HEAD", self.path)
            self._copy_upstream_response(status, body, headers)
        finally:
            self.server._concurrency_sem.release()

    def do_POST(self) -> None:
        if not self.server._concurrency_sem.acquire(blocking=False):
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": {"message": "too many concurrent requests", "type": "server_busy"}})
            return
        try:
            request_path = self._request_path()

            if request_path == "/v1/messages":
                payload = self._read_json_body()
                openai_payload = _build_openai_payload_from_anthropic(payload)
                requested_model = str(openai_payload.get("model") or "").strip()
                if not requested_model:
                    raise ValueError("model is required")
                stream_requested = bool(payload.get("stream"))
                upstream_openai_payload = dict(openai_payload)
                upstream_openai_payload["stream"] = False

                has_tools = isinstance(openai_payload.get("tools"), list) and bool(openai_payload["tools"])
                has_tool_history = _has_tool_history(openai_payload.get("messages"))
                if (has_tools or has_tool_history) and self.config.should_passthrough_native_tools(requested_model):
                    upstream_response = self._call_upstream_chat_for_requested_model(upstream_openai_payload, requested_model)
                elif not has_tools and not has_tool_history:
                    upstream_response = self._call_upstream_chat_for_requested_model(upstream_openai_payload, requested_model)
                else:
                    upstream_payload, _, _, trigger_signal = self._build_transformed_payload(upstream_openai_payload)
                    if stream_requested and (has_tools or has_tool_history):
                        tools = openai_payload.get("tools") if isinstance(openai_payload.get("tools"), list) else []
                        self._stream_virtual_tool_call_anthropic(
                            upstream_openai_payload, requested_model, trigger_signal, tools,
                            upstream_payload.get("messages", []),
                        )
                        return
                    upstream_response = self._call_upstream_chat(upstream_payload)
                    if requested_model != str(upstream_response.get("model") or "").strip():
                        upstream_response["model"] = requested_model

                trigger_signal_for_anthropic = ""
                if (has_tools or has_tool_history) and not self.config.should_passthrough_native_tools(requested_model):
                    trigger_signal_for_anthropic = self.config.trigger_signal
                anthropic_payload = _anthropic_message_from_openai_response(
                    upstream_response,
                    requested_model,
                    had_tools=(has_tools or has_tool_history),
                    trigger_signal=trigger_signal_for_anthropic,
                )
                if stream_requested:
                    self._send_streamed_anthropic_message(anthropic_payload)
                    return
                self._send_json(HTTPStatus.OK, anthropic_payload)
                return

            if request_path != "/v1/chat/completions":
                body = self._read_body_bytes()
                status, response_body, headers = self._proxy_upstream_raw("POST", self.path, body)
                self._copy_upstream_response(status, response_body, headers)
                return

            payload = self._read_json_body()
            requested_model = str(payload.get("model") or "").strip()
            if not requested_model:
                raise ValueError("model is required")
            has_tools = isinstance(payload.get("tools"), list) and bool(payload["tools"])
            if (has_tools or _has_tool_history(payload.get("messages"))) and self.config.should_passthrough_native_tools(requested_model):
                self._proxy_native_tool_request(payload, requested_model)
                return
            if not has_tools and not _has_tool_history(payload.get("messages")):
                if self.config.resolve_upstream_model(requested_model) != requested_model:
                    self._proxy_native_tool_request(payload, requested_model)
                    return
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                status, response_body, headers = self._proxy_upstream_raw("POST", self.path, body)
                self._copy_upstream_response(status, response_body, headers)
                return

            upstream_payload, requested_model, stream, trigger_signal = self._build_transformed_payload(payload)
            tools = payload.get("tools") if isinstance(payload.get("tools"), list) else []
            if stream and has_tools:
                self._stream_virtual_tool_call(
                    payload, requested_model, trigger_signal, tools,
                    upstream_payload.get("messages", []),
                )
                return
            upstream_response = self._call_upstream_chat(upstream_payload)
            response_payload = self._response_payload(
                upstream_response, requested_model, has_tools,
                trigger_signal=trigger_signal if has_tools else "",
                tools=tools if has_tools else None,
                original_messages=upstream_payload.get("messages") if has_tools else None,
            )
            if stream:
                self._send_streamed_completion(response_payload)
                return
            self._send_json(HTTPStatus.OK, response_payload)
        except ConfigError as exc:
            if self._request_path() == "/v1/messages":
                self._send_anthropic_error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": {"message": str(exc), "type": "invalid_request_error"}})
        except ValueError as exc:
            if self._request_path() == "/v1/messages":
                self._send_anthropic_error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": {"message": str(exc), "type": "invalid_request_error"}})
        except UpstreamHTTPError as exc:
            if self._request_path() == "/v1/messages":
                message = f"upstream returned {exc.status_code}"
                try:
                    parsed_error = json.loads(exc.body.decode("utf-8"))
                    if isinstance(parsed_error, dict):
                        error_payload = parsed_error.get("error")
                        if isinstance(error_payload, dict) and isinstance(error_payload.get("message"), str):
                            message = error_payload["message"]
                except (UnicodeDecodeError, json.JSONDecodeError):
                    pass
                self._send_anthropic_error(exc.status_code, message, "api_error")
                return
            self._copy_upstream_response(exc.status_code, exc.body, exc.headers)
        except Exception as exc:
            if self._request_path() == "/v1/messages":
                self._send_anthropic_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc), "api_error")
                return
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": {"message": str(exc), "type": "server_error"}})
        finally:
            self.server._concurrency_sem.release()


def create_server(config: AppConfig) -> ThreadingHTTPServer:
    return BridgeHTTPServer((config.host, config.port), ToolBridgeHandler, config)


def serve(config: AppConfig) -> None:
    server = create_server(config)
    print(
        f"newapi-tool-bridge listening on http://{server.server_address[0]}:{server.server_address[1]}"
    )
    server.serve_forever()


if __name__ == "__main__":
    serve(AppConfig.from_env())
