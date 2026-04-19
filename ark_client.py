# -*- coding: utf-8 -*-
"""火山方舟 SDK 封装：doubao-seed-2-0-pro-260215 + 联网搜索 + 结构化输出。"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


MODEL_NAME = "doubao-seed-2-0-pro-260215"
SCHEMA_NAME = "sector_research_result"
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "today_reason": {"type": "string"},
        "historical_cases": {"type": "string"},
        "sustainability_judgement": {"type": "string"},
        "future_triggers": {"type": "string"},
        "upstream_downstream_rotation": {"type": "string"},
    },
    "required": [
        "today_reason",
        "historical_cases",
        "sustainability_judgement",
        "future_triggers",
        "upstream_downstream_rotation",
    ],
    "additionalProperties": False,
}


@dataclass
class ArkCallResult:
    parsed: dict[str, str]
    raw_text: str
    request_id: str | None
    usage: dict[str, int]


class ArkSectorResearchClient:
    """面向板块调研的方舟客户端。"""

    def __init__(
        self,
        api_key: str | None = None,
        model: str = MODEL_NAME,
        base_url: str | None = None,
    ) -> None:
        self._load_env_file()
        self.api_key = api_key or os.getenv("ARK_API_KEY") or os.getenv("VOLCENGINE_API_KEY")
        if not self.api_key:
            raise ValueError("未找到方舟 API Key，请设置 ARK_API_KEY 或 VOLCENGINE_API_KEY")

        self.model = model
        self.base_url = base_url or os.getenv("ARK_BASE_URL")
        self.client = self._create_client()

    @staticmethod
    def _load_env_file() -> None:
        """
        自动加载 .env（不覆盖已有环境变量）。
        优先顺序：当前工作目录 -> 本文件所在目录。
        """
        candidates = [
            Path.cwd() / ".env",
            Path(__file__).resolve().parent / ".env",
        ]
        for env_path in candidates:
            if not env_path.exists():
                continue
            try:
                for raw in env_path.read_text(encoding="utf-8").splitlines():
                    line = raw.strip().lstrip("\ufeff")
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, value = line.split("=", 1)
                    key = key.strip()
                    value = value.strip().strip("'\"")
                    if key and key not in os.environ:
                        os.environ[key] = value
                break
            except OSError:
                continue

    def _create_client(self) -> Any:
        """创建方舟 SDK 客户端（延迟导入，便于错误提示）。"""
        try:
            from volcenginesdkarkruntime import Ark  # type: ignore
        except ImportError as exc:
            raise ImportError(
                "未安装火山方舟 SDK，请先执行: pip install volcengine-python-sdk[ark]"
            ) from exc

        kwargs: dict[str, Any] = {"api_key": self.api_key}
        if self.base_url:
            kwargs["base_url"] = self.base_url
        return Ark(**kwargs)

    def run_research(self, user_prompt: str) -> ArkCallResult:
        """执行单次调研请求，返回结构化结果和元数据。"""
        base_kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "你是A股板块研究员。必须给出客观、可验证、来源可信的分析，"
                        "并严格输出 JSON 对象，且必须包含以下5个字符串字段："
                        "today_reason, historical_cases, sustainability_judgement, "
                        "future_triggers, upstream_downstream_rotation。"
                    ),
                },
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2,
        }

        format_attempts: list[dict[str, Any]] = [
            {
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": SCHEMA_NAME,
                        "schema": SCHEMA,
                        "strict": True,
                    },
                }
            },
            {"response_format": {"type": "json_object"}},
            {},
        ]

        # 不同 SDK / 网关版本对联网搜索字段存在差异，按常见写法依次尝试。
        tool_attempts: list[dict[str, Any]] = [
            {"tools": [{"type": "web_search"}]},
            {"tools": [{"type": "web_search", "web_search": {}}]},
            {"extra_body": {"tools": [{"type": "web_search"}]}},
            {"extra_body": {"tools": [{"type": "web_search", "web_search": {}}]}},
            {},  # 最后兜底：不带搜索参数，避免任务直接失败
        ]

        response = None
        last_error: Exception | None = None
        for fmt in format_attempts:
            for tool in tool_attempts:
                try:
                    kwargs = dict(base_kwargs)
                    kwargs.update(fmt)
                    kwargs.update(tool)
                    response = self.client.chat.completions.create(**kwargs)
                    break
                except Exception as exc:
                    last_error = exc
                    continue
            if response is not None:
                break
        if response is None:
            raise RuntimeError(f"方舟模型调用失败（已尝试多种联网搜索参数）: {last_error}") from last_error

        message = response.choices[0].message
        text, parsed_from_tool = self._extract_message_text_and_tool_args(message)
        if parsed_from_tool is not None:
            parsed = parsed_from_tool
        else:
            parsed = self._loads_with_fallback(text)
        request_id = getattr(response, "id", None)

        usage_obj = getattr(response, "usage", None)
        usage = {
            "input_tokens": int(getattr(usage_obj, "prompt_tokens", 0) or 0),
            "output_tokens": int(getattr(usage_obj, "completion_tokens", 0) or 0),
        }
        return ArkCallResult(parsed=parsed, raw_text=text, request_id=request_id, usage=usage)

    @staticmethod
    def _extract_message_text_and_tool_args(message: Any) -> tuple[str, dict[str, Any] | None]:
        """兼容 content 文本与 tool_calls.arguments 两种返回。"""
        # 先尝试 tool_calls（部分模型会将 JSON 放在 function.arguments）
        tool_calls = getattr(message, "tool_calls", None)
        if tool_calls:
            for call in tool_calls:
                fn = getattr(call, "function", None)
                arguments = getattr(fn, "arguments", None)
                if isinstance(arguments, str):
                    try:
                        data = json.loads(arguments)
                        if isinstance(data, dict):
                            return arguments, data
                    except Exception:
                        pass

        content = getattr(message, "content", "")
        if isinstance(content, str):
            return content, None
        if isinstance(content, list):
            text_parts: list[str] = []
            for block in content:
                if isinstance(block, dict) and "text" in block:
                    text_parts.append(str(block.get("text", "")))
                else:
                    text_parts.append(str(block))
            return "".join(text_parts), None
        return json.dumps(content, ensure_ascii=False), None

    @staticmethod
    def _loads_with_fallback(text: str) -> dict[str, Any]:
        """优先直接解析 JSON；若前后混有文本，则提取首个 JSON 对象。"""
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                return data
        except Exception:
            pass

        # 先提取 markdown 代码块中的 json
        fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
        if fence:
            data = json.loads(fence.group(1))
            if isinstance(data, dict):
                return data

        obj_str = ArkSectorResearchClient._extract_first_json_object(text)
        if not obj_str:
            raise ValueError("模型返回不是可解析的 JSON 对象")
        data = json.loads(obj_str)
        if not isinstance(data, dict):
            raise ValueError("模型返回 JSON 不是对象")
        return data

    @staticmethod
    def _extract_first_json_object(text: str) -> str | None:
        """从混合文本里提取第一个括号平衡的 JSON 对象字符串。"""
        start = text.find("{")
        if start < 0:
            return None
        depth = 0
        in_str = False
        escape = False
        for idx in range(start, len(text)):
            ch = text[idx]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start : idx + 1]
        return None
