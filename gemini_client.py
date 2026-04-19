# -*- coding: utf-8 -*-
"""Gemini 调研客户端：gemini-3.1-pro-preview + Google Search + 结构化输出。"""

from __future__ import annotations

import json
import os
import re
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MODEL_NAME = "gemini-3.1-pro-preview"
API_TIMEOUT = 300  # 单次 API 调用超时（秒）
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "classification_check": {"type": "string"},
        "today_reason": {"type": "string"},
        "historical_cases": {"type": "string"},
        "sustainability_judgement": {"type": "string"},
        "future_triggers": {"type": "string"},
        "upstream_downstream_rotation": {"type": "string"},
    },
    "required": [
        "classification_check",
        "today_reason",
        "historical_cases",
        "sustainability_judgement",
        "future_triggers",
        "upstream_downstream_rotation",
    ],
    "additionalProperties": False,
}


@dataclass
class GeminiCallResult:
    parsed: dict[str, str]
    raw_text: str
    request_id: str | None
    usage: dict[str, int]


class GeminiSectorResearchClient:
    # thinking_level -> thinkingBudget 映射（SDK 1.31 不支持 thinking_level）
    _THINKING_BUDGET_MAP = {
        "low": 1024,
        "medium": 8192,
        "high": 32768,
    }

    def __init__(
        self,
        api_key: str | None = None,
        model: str = MODEL_NAME,
        thinking_level: str = "high",
        include_thoughts: bool = False,
    ) -> None:
        self._load_env_file()
        self.api_key = api_key or os.getenv("GEMINI_API_KEY")
        if not self.api_key:
            raise ValueError("未找到 Gemini API Key，请设置 GEMINI_API_KEY")
        self.model = model
        self.thinking_budget = self._THINKING_BUDGET_MAP.get(thinking_level, 32768)
        self.include_thoughts = include_thoughts
        self.client = self._create_client()

    @staticmethod
    def _load_env_file() -> None:
        candidates = [Path.cwd() / ".env", Path(__file__).resolve().parent / ".env"]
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
        try:
            from google import genai  # type: ignore
            from google.genai import types as genai_types  # type: ignore
        except ImportError as exc:
            raise ImportError("未安装 Gemini SDK，请执行: pip install google-genai") from exc
        return genai.Client(
            api_key=self.api_key,
            http_options=genai_types.HttpOptions(timeout=API_TIMEOUT * 1000),
        )

    def run_research(
        self,
        user_prompt: str,
        schema: dict[str, Any] | None = None,
    ) -> GeminiCallResult:
        try:
            from google.genai import types  # type: ignore
        except ImportError as exc:
            raise ImportError("Gemini SDK 缺少 types 模块，请升级 google-genai") from exc

        def make_config(
            *,
            use_search: bool = True,
            use_schema: bool = True,
            use_thinking: bool = True,
            include_thoughts: bool = False,
        ) -> Any:
            kwargs: dict[str, Any] = {
                "temperature": 0.2,
            }
            if use_search:
                kwargs["tools"] = [types.Tool(google_search=types.GoogleSearch())]
            if use_schema:
                kwargs["response_mime_type"] = "application/json"
                kwargs["response_json_schema"] = schema or SCHEMA
            if use_thinking:
                kwargs["thinking_config"] = types.ThinkingConfig(
                    thinking_budget=self.thinking_budget,
                    include_thoughts=include_thoughts,
                )
            return types.GenerateContentConfig(**kwargs)

        # 兼容回退：优先完整能力 -> 去掉 thoughts -> 去掉 thinking -> 最终保留搜索+结构化
        attempts = [
            {"use_search": True, "use_schema": True, "use_thinking": True, "include_thoughts": self.include_thoughts},
            {"use_search": True, "use_schema": True, "use_thinking": True, "include_thoughts": False},
            {"use_search": True, "use_schema": True, "use_thinking": False, "include_thoughts": False},
            {"use_search": True, "use_schema": False, "use_thinking": False, "include_thoughts": False},
        ]

        response = None
        errors: list[str] = []
        for attempt in attempts:
            try:
                response = self.client.models.generate_content(
                    model=self.model,
                    contents=user_prompt,
                    config=make_config(**attempt),
                )
                break
            except Exception as exc:
                errors.append(str(exc))
                continue

        if response is None:
            raise RuntimeError(
                "Gemini 调用失败（已尝试 thinking/search/schema 兼容回退）: "
                + " | ".join(errors[-3:])
            )

        text = self._extract_text_from_response(response)
        parsed = self._loads_with_fallback(text)
        usage_obj = getattr(response, "usage_metadata", None)
        usage = {
            "input_tokens": int(getattr(usage_obj, "prompt_token_count", 0) or 0),
            "output_tokens": int(getattr(usage_obj, "candidates_token_count", 0) or 0),
        }
        request_id = getattr(response, "response_id", None)
        return GeminiCallResult(parsed=parsed, raw_text=text, request_id=request_id, usage=usage)

    @staticmethod
    def _extract_text_from_response(response: Any) -> str:
        texts: list[str] = []
        candidates = getattr(response, "candidates", None) or []
        for candidate in candidates:
            content = getattr(candidate, "content", None)
            parts = getattr(content, "parts", None) or []
            for part in parts:
                text = getattr(part, "text", None)
                if isinstance(text, str) and text.strip():
                    texts.append(text)

        if texts:
            return "\n".join(texts)

        # 兼容兜底：个别 SDK 版本可能没有 candidates.parts，回退到 text 属性并抑制非文本 part 警告。
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=r".*non-text parts in the response.*")
            return getattr(response, "text", "") or ""

    @staticmethod
    def _loads_with_fallback(text: str) -> dict[str, Any]:
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass

        fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
        if fence:
            obj = json.loads(fence.group(1))
            if isinstance(obj, dict):
                return obj

        start = text.find("{")
        if start < 0:
            raise ValueError("Gemini 返回不是可解析的 JSON 对象")
        depth = 0
        in_str = False
        escape = False
        end = -1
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
                    end = idx + 1
                    break
        if end < 0:
            raise ValueError("Gemini 返回 JSON 提取失败")
        obj = json.loads(text[start:end])
        if not isinstance(obj, dict):
            raise ValueError("Gemini 返回 JSON 不是对象")
        return obj
