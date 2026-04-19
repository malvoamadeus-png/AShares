# -*- coding: utf-8 -*-
"""OpenAI 兼容接口调研客户端：支持中转站 + Claude/其他模型。"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

def _default_model_name() -> str:
    for key in ("OPENAI_RESEARCH_MODEL", "OPENAI_MODEL_NAME", "GPT_SUMMARY_MODEL"):
        value = os.getenv(key, "").strip()
        if value:
            return value
    return "gpt-5.4"


MODEL_NAME = _default_model_name()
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
        self.model = (model or MODEL_NAME).strip() or MODEL_NAME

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

    def _stream_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 16000,
        tools: list[dict[str, Any]] | None = None,
    ) -> tuple[str, str | None, dict[str, int]]:
        """???? OpenAI ??????? (text, request_id, usage)?"""
        import requests

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if tools:
            payload["tools"] = tools

        resp = None
        candidate_models = self._candidate_models()
        for idx, model_name in enumerate(candidate_models, 1):
            payload["model"] = model_name
            resp = requests.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=payload,
                timeout=API_TIMEOUT,
                stream=True,
            )
            if resp.status_code == 200:
                if self.model != model_name:
                    print(f"[openai-client] fallback model -> {model_name}")
                self.model = model_name
                break

            err_text = (resp.text or "")[:500]
            if idx < len(candidate_models) and self._is_model_unavailable_error(resp.status_code, err_text):
                next_model = candidate_models[idx]
                print(f"[openai-client] model {model_name} unavailable, trying {next_model}")
                continue
            raise RuntimeError(f"API call failed (HTTP {resp.status_code}): {err_text}")

        if resp is None or resp.status_code != 200:
            raise RuntimeError("API call failed: no successful response")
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
    def _is_model_unavailable_error(status_code: int, err_text: str) -> bool:
        if status_code not in {400, 404, 422, 429, 500, 503}:
            return False
        msg = (err_text or "").lower()
        markers = (
            "model_not_found",
            "no available channel for model",
            "model is not found",
            "model does not exist",
            "unsupported model",
            "not supported for",
        )
        return any(marker in msg for marker in markers)

    def _candidate_models(self) -> list[str]:
        values: list[str] = []
        values.append(self.model)
        for key in ("OPENAI_RESEARCH_MODEL", "OPENAI_MODEL_NAME", "GPT_SUMMARY_MODEL"):
            value = os.getenv(key, "").strip()
            if value:
                values.append(value)
        fallback_raw = os.getenv("OPENAI_FALLBACK_MODELS", "gpt-5.4,gpt-4.1")
        values.extend([x.strip() for x in fallback_raw.split(",") if x.strip()])

        deduped: list[str] = []
        for v in values:
            if v and v not in deduped:
                deduped.append(v)
        return deduped or ["gpt-5.4"]

    @staticmethod
    def _gemini_search(user_prompt: str) -> str:
        """Use Gemini + Google Search and return factual snippets."""
        try:
            from google import genai  # type: ignore
            from google.genai import types  # type: ignore
        except ImportError:
            return "(Gemini SDK not installed; skip web search)"

        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            return "(GEMINI_API_KEY missing; skip web search)"

        from datetime import date as _date

        try:
            max_retries = int(os.getenv("GEMINI_SEARCH_MAX_RETRIES", "3").strip() or "3")
        except ValueError:
            max_retries = 3
        max_retries = max(1, min(max_retries, 6))

        try:
            retry_wait_sec = float(os.getenv("GEMINI_SEARCH_RETRY_WAIT_SEC", "2").strip() or "2")
        except ValueError:
            retry_wait_sec = 2.0
        retry_wait_sec = max(0.5, min(retry_wait_sec, 30.0))

        try:
            timeout_ms = int(os.getenv("GEMINI_SEARCH_TIMEOUT_MS", "60000").strip() or "60000")
        except ValueError:
            timeout_ms = 60_000
        timeout_ms = max(10_000, min(timeout_ms, 180_000))

        model_name = os.getenv("GEMINI_SEARCH_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=timeout_ms),
        )

        today_str = _date.today().isoformat()
        search_prompt = f"""Today is {today_str}.
Search the latest A-share catalyst facts for the topic below.
Requirements:
- Include publish date for each item in [YYYY-MM-DD]
- Prefer items within the last 3 days
- Include source site and key fact
- Facts only, no subjective judgement

{user_prompt[:2000]}"""

        last_exc: Exception | None = None
        for attempt in range(1, max_retries + 1):
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=search_prompt,
                    config=types.GenerateContentConfig(
                        temperature=0.1,
                        tools=[types.Tool(google_search=types.GoogleSearch())],
                    ),
                )
                texts: list[str] = []
                for candidate in getattr(resp, "candidates", []) or []:
                    for part in getattr(getattr(candidate, "content", None), "parts", []) or []:
                        t = getattr(part, "text", None)
                        if isinstance(t, str) and t.strip():
                            texts.append(t)
                return "\n".join(texts) if texts else "(Gemini search returned empty)"
            except Exception as exc:
                last_exc = exc
                retryable = OpenAISectorResearchClient._is_retryable_gemini_error(exc)
                if attempt >= max_retries or not retryable:
                    break
                time.sleep(retry_wait_sec * attempt)

        if last_exc is None:
            return "(Gemini search failed: unknown error)"
        return (
            f"(Gemini search failed: {type(last_exc).__name__}: {last_exc}; "
            f"model={model_name}; attempts={max_retries})"
        )

    @staticmethod
    def _is_retryable_gemini_error(exc: Exception) -> bool:
        status_code = getattr(exc, "status_code", None)
        response = getattr(exc, "response", None)
        if status_code is None and response is not None:
            status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int) and status_code in {408, 409, 425, 429, 500, 502, 503, 504}:
            return True

        msg = str(exc).lower()
        retryable_markers = (
            "timeout",
            "timed out",
            "deadline exceeded",
            "temporarily unavailable",
            "service unavailable",
            "rate limit",
            "connection reset",
            "connection aborted",
            "network",
            "dns",
        )
        return any(marker in msg for marker in retryable_markers)

    def run_research(
        self,
        user_prompt: str,
        schema: dict[str, Any] | None = None,
    ) -> OpenAICallResult:
        # ── 阶段 1：Gemini Google Search 获取实时信息 ──
        search_text = self._gemini_search(user_prompt)

        # ── 阶段 2：Claude 基于搜索结果生成结构化 JSON ──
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
            raise RuntimeError("API stream returned empty output")

        try:
            parsed = self._loads_with_fallback(analysis_text)
        except Exception:
            repair_messages = analysis_messages + [
                {"role": "assistant", "content": analysis_text[:12000]},
                {
                    "role": "user",
                    "content": (
                        "The previous response was not valid JSON.\n"
                        "Return ONLY one JSON object (no markdown/code fences/explanations) "
                        "with exactly these keys:\n"
                        "classification_check, today_reason, historical_cases, "
                        "sustainability_judgement, future_triggers, upstream_downstream_rotation."
                    ),
                },
            ]
            repaired_text, repaired_rid, repaired_usage = self._stream_chat(
                repair_messages, max_tokens=8000
            )
            if not repaired_text:
                raise RuntimeError("API stream returned empty output")
            parsed = self._loads_with_fallback(repaired_text)
            analysis_text = repaired_text
            analysis_rid = ",".join([x for x in [analysis_rid, repaired_rid] if x]) or None
            analysis_usage = {
                "input_tokens": int(analysis_usage.get("input_tokens", 0))
                + int(repaired_usage.get("input_tokens", 0)),
                "output_tokens": int(analysis_usage.get("output_tokens", 0))
                + int(repaired_usage.get("output_tokens", 0)),
            }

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
