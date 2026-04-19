# -*- coding: utf-8 -*-
"""OpenAI 兼容接口客户端：支持中转站 + 可配置模型。"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MODEL_NAME = "gpt-5.2"
API_TIMEOUT = 300


@dataclass
class OpenAICallResult:
    parsed: dict[str, str]
    raw_text: str
    request_id: str | None
    usage: dict[str, int]


class OpenAISectorResearchClient:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str = MODEL_NAME,
    ) -> None:
        self._load_env_file()
        self.api_key = api_key or os.getenv("OPENAI_API_KEY")
        if not self.api_key:
            raise ValueError("未找到 API Key，请设置 OPENAI_API_KEY")
        self.base_url = base_url or os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
        self.model = model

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
                    if not key:
                        continue
                    # Prefer local .env values for critical provider configs,
                    # so long-running shells with stale env vars don't keep using bad tokens.
                    if key in {"OPENAI_API_KEY", "OPENAI_BASE_URL", "GEMINI_API_KEY"}:
                        os.environ[key] = value
                    elif key not in os.environ:
                        os.environ[key] = value
                break
            except OSError:
                continue

    def _stream_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 16000,
        tools: list[dict[str, Any]] | None = None,
        reasoning_effort: str | None = None,
    ) -> tuple[str, str | None, dict[str, int]]:
        """流式调用中转站，返回 (text, request_id, usage)。"""
        import requests

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if tools:
            payload["tools"] = tools
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort

        def _post(data: dict[str, Any]) -> Any:
            return requests.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=data,
                timeout=API_TIMEOUT,
                stream=True,
            )

        resp = _post(payload)
        # Some OpenAI-compatible proxies do not support reasoning_effort yet.
        if resp.status_code != 200 and reasoning_effort:
            body = (resp.text or "").lower()
            if resp.status_code in (400, 422) and "reasoning_effort" in body:
                payload.pop("reasoning_effort", None)
                resp = _post(payload)
        if resp.status_code != 200:
            raise RuntimeError(f"API 调用失败 (HTTP {resp.status_code}): {resp.text[:500]}")
        resp.encoding = "utf-8"

        chunks: list[str] = []
        request_id: str | None = None
        usage = {"input_tokens": 0, "output_tokens": 0}
        for line in resp.iter_lines(decode_unicode=True):
            if not line or not line.startswith("data: "):
                continue
            data_str = line[6:]
            if data_str.strip() == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            if not request_id:
                request_id = chunk.get("id")
            u = chunk.get("usage")
            if u and isinstance(u, dict):
                usage["input_tokens"] = u.get("prompt_tokens", 0)
                usage["output_tokens"] = u.get("completion_tokens", 0)
            choices = chunk.get("choices", [])
            if choices:
                delta = choices[0].get("delta", {})
                content = delta.get("content")
                if content:
                    chunks.append(content)

        return "".join(chunks), request_id, usage

    @staticmethod
    def _gemini_search(user_prompt: str) -> str:
        """用 Gemini + Google Search 获取实时搜索结果摘要。"""
        try:
            from google import genai  # type: ignore
            from google.genai import types  # type: ignore
        except ImportError:
            return "(Gemini SDK 未安装，跳过联网搜索)"

        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            return "(未配置 GEMINI_API_KEY，跳过联网搜索)"

        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=60_000),
        )
        from datetime import date as _date

        today_str = _date.today().isoformat()
        search_prompt = (
            f"今天是 {today_str}。"
            f"请搜索以下A股板块相关的最新新闻、政策、事件。\n"
            f"要求：\n"
            f"- 每条结果必须标注精确发布日期，格式 [YYYY-MM-DD]，从搜索结果的发布时间中提取\n"
            f"- 优先返回最近 3 天内的新闻\n"
            f"- 包含来源网站名称和关键内容摘要\n"
            f"- 不需要分析，只需要搜索结果的事实罗列\n\n"
            f"{user_prompt[:2000]}"
        )
        try:
            resp = client.models.generate_content(
                model="gemini-2.5-flash-preview-04-17",
                contents=search_prompt,
                config=types.GenerateContentConfig(
                    temperature=0.1,
                    tools=[types.Tool(google_search=types.GoogleSearch())],
                ),
            )
            # 提取文本
            texts: list[str] = []
            for candidate in getattr(resp, "candidates", []) or []:
                for part in getattr(getattr(candidate, "content", None), "parts", []) or []:
                    t = getattr(part, "text", None)
                    if isinstance(t, str) and t.strip():
                        texts.append(t)
            return "\n".join(texts) if texts else "(Gemini 搜索无结果)"
        except Exception as exc:
            return f"(Gemini 搜索失败: {exc})"

    def run_research(
        self,
        user_prompt: str,
        schema: dict[str, Any] | None = None,
    ) -> OpenAICallResult:
        # ── 阶段 1：Gemini Google Search 获取实时信息 ──
        search_text = self._gemini_search(user_prompt)

        # ── 阶段 2：LLM 基于搜索结果生成结构化 JSON ──
        from datetime import date as _date

        today_str = _date.today().isoformat()
        analysis_messages = [
            {
                "role": "system",
                "content": (
                    f"你是A股板块研究员。当前日期是 {today_str}。"
                    "下面提供了通过 Google 联网搜索获取的实时信息和用户的原始分析请求。"
                    "请基于搜索结果和你的知识，严格输出 JSON 对象（不要输出代码块或其他格式）。"
                    "搜索结果中的日期标注是可信的，请直接引用，不要降级为'日期不精确'。"
                    "JSON 必须包含以下 6 个字符串字段，缺一不可："
                    "classification_check, today_reason, historical_cases, "
                    "sustainability_judgement, future_triggers, upstream_downstream_rotation。"
                ),
            },
            {
                "role": "user",
                "content": f"## Google 联网搜索结果\n\n{search_text}\n\n## 原始分析请求\n\n{user_prompt}",
            },
        ]

        analysis_text, analysis_rid, analysis_usage = self._stream_chat(
            analysis_messages, max_tokens=16000,
        )

        if not analysis_text:
            raise RuntimeError("API 流式返回为空")

        parsed = self._loads_with_fallback(analysis_text)

        return OpenAICallResult(
            parsed=parsed,
            raw_text=analysis_text,
            request_id=analysis_rid,
            usage=analysis_usage,
        )

    @staticmethod
    def _fix_unescaped_quotes(text: str) -> str:
        """修复 JSON 字符串值中未转义的双引号。

        遍历 JSON 文本，在字符串值内部遇到看起来不是字段边界的 `"` 时，
        将其替换为 `\"`。
        """
        result: list[str] = []
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == '"':
                # 找到字符串开头的引号，先输出它
                result.append(ch)
                i += 1
                # 读取字符串内容直到找到真正的结束引号
                while i < n:
                    c = text[i]
                    if c == '\\':
                        # 已转义的字符，原样保留
                        result.append(c)
                        i += 1
                        if i < n:
                            result.append(text[i])
                            i += 1
                        continue
                    if c == '"':
                        # 判断这个引号是否是字符串的真正结束
                        # 往后看：跳过空白后应该是 , : } ] 或文件结尾
                        j = i + 1
                        while j < n and text[j] in ' \t\r\n':
                            j += 1
                        if j >= n or text[j] in ',:}]':
                            # 真正的结束引号
                            result.append(c)
                            i += 1
                            break
                        else:
                            # 值内部的未转义引号，转义它
                            result.append('\\"')
                            i += 1
                            continue
                    if c == '\n':
                        # JSON 字符串中不允许裸换行，转义
                        result.append('\\n')
                        i += 1
                        continue
                    result.append(c)
                    i += 1
            else:
                result.append(ch)
                i += 1
        return ''.join(result)

    @staticmethod
    def _fix_invalid_escapes(text: str) -> str:
        """修复 JSON 中非法的反斜杠转义序列（如 \\x -> \\\\x）。"""
        valid_escapes = set('"\\bfnrtu/')
        result: list[str] = []
        i = 0
        n = len(text)
        in_str = False
        while i < n:
            ch = text[i]
            if not in_str:
                if ch == '"':
                    in_str = True
                result.append(ch)
                i += 1
            else:
                if ch == '\\':
                    if i + 1 < n:
                        nxt = text[i + 1]
                        if nxt in valid_escapes:
                            result.append(ch)
                            result.append(nxt)
                            i += 2
                        else:
                            # 非法转义 -> 双反斜杠
                            result.append('\\\\')
                            i += 1
                    else:
                        result.append('\\\\')
                        i += 1
                elif ch == '"':
                    in_str = False
                    result.append(ch)
                    i += 1
                else:
                    result.append(ch)
                    i += 1
        return ''.join(result)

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
            try:
                obj = json.loads(fence.group(1))
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass

        start = text.find("{")
        if start < 0:
            raise ValueError("返回内容不是可解析的 JSON 对象")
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
            raise ValueError("返回 JSON 提取失败")

        raw = text[start:end]
        # 先尝试直接解析
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        # 修复未转义引号和非法转义序列后重试
        fixed = OpenAISectorResearchClient._fix_unescaped_quotes(raw)
        fixed = OpenAISectorResearchClient._fix_invalid_escapes(fixed)
        obj = json.loads(fixed)
        if not isinstance(obj, dict):
            raise ValueError("返回 JSON 不是对象")
        return obj
