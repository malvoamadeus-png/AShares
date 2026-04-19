from __future__ import annotations

import json
import os
import time
from datetime import datetime
from typing import Any

from .settings import DEFAULT_GPT_MODEL
from .time_utils import CN_TZ


def _extract_text_from_gemini_response(response: Any) -> str:
    text = getattr(response, "text", None)
    if isinstance(text, str) and text.strip():
        return text.strip()
    for candidate in getattr(response, "candidates", None) or []:
        content = getattr(candidate, "content", None)
        for part in getattr(content, "parts", None) or []:
            value = getattr(part, "text", None)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _resolve_gpt_runtime(model_hint: str | None = None) -> tuple[str, str, str]:
    model_name = (
        (model_hint or "").strip()
        or os.getenv("GPT_SUMMARY_MODEL", "").strip()
        or os.getenv("OPENAI_GPT_MODEL", "").strip()
        or DEFAULT_GPT_MODEL
    )
    api_key = (
        os.getenv("GPT_API_KEY", "").strip()
        or os.getenv("OPENAI_GPT_API_KEY", "").strip()
    )
    base_url = (
        os.getenv("GPT_BASE_URL", "").strip()
        or os.getenv("OPENAI_GPT_BASE_URL", "").strip()
        or "https://api.openai.com/v1"
    ).rstrip("/")
    return model_name, api_key, base_url


def _openai_chat_stream(
    messages: list[dict[str, Any]],
    *,
    model: str = DEFAULT_GPT_MODEL,
    temperature: float = 0.2,
    max_tokens: int = 8000,
    reasoning_effort: str | None = None,
) -> tuple[str, str | None, dict[str, int]]:
    import requests

    model_name, api_key, base_url = _resolve_gpt_runtime(model)
    if not api_key:
        raise ValueError("缺少 GPT_API_KEY（或 OPENAI_GPT_API_KEY）环境变量")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "model": model_name,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": True,
    }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort

    def _post(data: dict[str, Any]) -> Any:
        return requests.post(
            f"{base_url}/chat/completions",
            headers=headers,
            json=data,
            timeout=600,
            stream=True,
        )

    resp = _post(payload)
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
        if isinstance(u, dict):
            usage["input_tokens"] = int(u.get("prompt_tokens", 0) or 0)
            usage["output_tokens"] = int(u.get("completion_tokens", 0) or 0)
        choices = chunk.get("choices", [])
        if choices:
            delta = choices[0].get("delta", {})
            content = delta.get("content")
            if content:
                chunks.append(str(content))
    return "".join(chunks), request_id, usage


def run_gpt(
    prompt_text: str,
    *,
    system: str = "",
    temperature: float = 0.2,
    max_tokens: int = 8000,
    max_retries: int = 3,
    reasoning_effort: str | None = None,
    model: str = DEFAULT_GPT_MODEL,
) -> str:
    messages: list[dict[str, Any]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt_text})

    last_exc: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            text, _, _ = _openai_chat_stream(
                messages,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                reasoning_effort=reasoning_effort,
            )
            if text.strip():
                return text.strip()
            raise RuntimeError("模型返回为空")
        except Exception as exc:
            last_exc = exc
            if attempt < max_retries:
                wait = 4 * attempt
                print(f"  GPT 调用失败 (第{attempt}次)，{wait}s 后重试: {exc}")
                time.sleep(wait)
                continue
            raise
    raise last_exc  # type: ignore[misc]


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


def run_gemini_search(query: str) -> str:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return "(未配置 GEMINI_API_KEY，跳过联网搜索)"
    try:
        from google import genai  # type: ignore
        from google.genai import types  # type: ignore
    except ImportError:
        return "(Gemini SDK 未安装，跳过联网搜索)"

    today_str = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    search_prompt = (
        f"今天是 {today_str}。\n"
        f"请搜索以下 A 股相关事件的最新信息。\n"
        "要求：\n"
        "- 每条结果标注精确发布日期 [YYYY-MM-DD]\n"
        "- 优先返回最近 3 天内新闻\n"
        "- 给出来源网站名称与关键事实\n"
        "- 只做事实罗列，不做主观研判\n\n"
        f"{query[:3500]}"
    )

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
    last_exc: Exception | None = None

    for attempt in range(1, max_retries + 1):
        try:
            client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(timeout=timeout_ms),
            )
            resp = client.models.generate_content(
                model=model_name,
                contents=search_prompt,
                config=types.GenerateContentConfig(
                    temperature=0.1,
                    tools=[types.Tool(google_search=types.GoogleSearch())],
                ),
            )
            text = _extract_text_from_gemini_response(resp)
            if attempt > 1:
                print(f"  Gemini 联网搜索在第 {attempt} 次尝试成功。")
            return text if text else "(Gemini 搜索无结果)"
        except Exception as exc:
            last_exc = exc
            retryable = _is_retryable_gemini_error(exc)
            print(
                f"  Gemini 联网搜索失败 (第{attempt}/{max_retries}次, 可重试={retryable}): "
                f"{type(exc).__name__}: {exc}"
            )
            if attempt >= max_retries or not retryable:
                if not retryable and attempt < max_retries:
                    print("  Gemini 错误判定为不可重试，提前停止重试。")
                break
            wait_sec = retry_wait_sec * attempt
            print(f"  Gemini 将在 {wait_sec:.1f}s 后重试...")
            time.sleep(wait_sec)

    if last_exc is None:
        return "(Gemini 搜索失败: 未知错误)"
    return (
        f"(Gemini 搜索失败: {type(last_exc).__name__}: {last_exc}; "
        f"model={model_name}; attempts={max_retries})"
    )
