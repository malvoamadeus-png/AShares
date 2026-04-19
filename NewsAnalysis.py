# -*- coding: utf-8 -*-
"""Jin10 新闻采集 + 事件预判 + 日终复盘 + 智慧沉淀（统一脚本）。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import sys
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import httpx


BASE_URL = "https://www.jin10.com/flash_newest.js"
ENV_PATHS = [Path.cwd() / ".env", Path(__file__).resolve().parent / ".env"]
CN_TZ = timezone(timedelta(hours=8))

DEFAULT_GPT_MODEL = "gpt-5.4"

# 窗口定义（北京时间）
TRIGGER_WINDOWS = [
    {"key": "pre_market_08", "label": "盘前狙击", "start_hour": 0, "end_hour": 8},
    {"key": "midday_12", "label": "午间复盘", "start_hour": 8, "end_hour": 12},
    {"key": "post_market_17", "label": "盘后沉淀", "start_hour": 12, "end_hour": 17},
    {"key": "evening_21", "label": "夜盘前瞻", "start_hour": 17, "end_hour": 21},
    {"key": "midnight_24", "label": "深夜哨兵", "start_hour": 21, "end_hour": 24},
]

# 交易日 T 收盘后需要复盘的窗口映射
REVIEW_WINDOWS = [
    {"key": "post_market_17", "base_offset_days": -1, "start_hour": 12, "end_hour": 17},
    {"key": "evening_21", "base_offset_days": -1, "start_hour": 17, "end_hour": 21},
    {"key": "midnight_24", "base_offset_days": -1, "start_hour": 21, "end_hour": 24},
    {"key": "pre_market_08", "base_offset_days": 0, "start_hour": 0, "end_hour": 8},
    {"key": "midday_12", "base_offset_days": 0, "start_hour": 8, "end_hour": 12},
]

BLACKLIST_KEYWORDS = [
    "比特币",
    "以太坊",
    "API原油库存",
    "非农",
    "日元",
    "欧洲央行",
    "英镑",
    "瑞郎",
]


def _load_env() -> None:
    for env_path in ENV_PATHS:
        if not env_path.exists():
            continue
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip().lstrip("\ufeff")
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip("'\"")
            if not key:
                continue
            # 关键配置优先使用本地 .env，避免 shell 残留旧值
            if key in {
                "OPENAI_API_KEY",
                "OPENAI_BASE_URL",
                "OPENAI_GPT_API_KEY",
                "OPENAI_GPT_BASE_URL",
                "OPENAI_GPT_MODEL",
                "GEMINI_API_KEY",
                "SUPABASE_URL",
                "SUPABASE_SERVICE_ROLE_KEY",
                "EM_API_KEY",
                "GPT_API_KEY",
                "GPT_BASE_URL",
                "GPT_SUMMARY_MODEL",
                "GPT_REASONING_EFFORT",
                "GEMINI_SEARCH_MODEL",
                "GEMINI_SEARCH_MAX_RETRIES",
                "GEMINI_SEARCH_RETRY_WAIT_SEC",
                "GEMINI_SEARCH_TIMEOUT_MS",
            }:
                os.environ[key] = value
            elif key not in os.environ:
                os.environ[key] = value
        break


def _fmt_dt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _parse_date(raw: str) -> date:
    return datetime.strptime(raw, "%Y-%m-%d").date()


def _iter_days(start_date: date, end_date: date) -> Iterable[date]:
    cur = start_date
    while cur <= end_date:
        yield cur
        cur += timedelta(days=1)


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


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


def _extract_first_json_segment(text: str, open_char: str, close_char: str) -> str:
    start = text.find(open_char)
    if start < 0:
        return ""
    depth = 0
    in_str = False
    escaped = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_str:
            if escaped:
                escaped = False
                continue
            if ch == "\\":
                escaped = True
                continue
            if ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
            continue
        if ch == open_char:
            depth += 1
        elif ch == close_char:
            depth -= 1
            if depth == 0:
                return text[start : idx + 1]
    return ""


def _parse_json_array(text: str) -> list[dict[str, Any]]:
    text = text.strip()
    if not text:
        return []
    try:
        obj = json.loads(text)
        if isinstance(obj, list):
            return [x for x in obj if isinstance(x, dict)]
        if isinstance(obj, dict) and isinstance(obj.get("events"), list):
            return [x for x in obj["events"] if isinstance(x, dict)]
    except Exception:
        pass

    fence = re.search(r"```(?:json)?\s*(\[[\s\S]*?\])\s*```", text, re.IGNORECASE)
    if fence:
        try:
            obj = json.loads(fence.group(1))
            if isinstance(obj, list):
                return [x for x in obj if isinstance(x, dict)]
        except Exception:
            pass

    segment = _extract_first_json_segment(text, "[", "]")
    if segment:
        try:
            obj = json.loads(segment)
            if isinstance(obj, list):
                return [x for x in obj if isinstance(x, dict)]
        except Exception:
            pass
    return []


def _parse_json_object(text: str) -> dict[str, Any]:
    text = text.strip()
    if not text:
        return {}
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    fence = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", text, re.IGNORECASE)
    if fence:
        try:
            obj = json.loads(fence.group(1))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass

    segment = _extract_first_json_segment(text, "{", "}")
    if segment:
        try:
            obj = json.loads(segment)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {}


def _extract_stock_names(text: str) -> list[str]:
    names: list[str] = []
    for m in re.finditer(r"([\u4e00-\u9fa5A-Za-z]{2,10})\s*[（(](\d{6})[)）]", text):
        names.append(m.group(1))
    return names


def _normalize_stock_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        values = [str(x).strip() for x in raw if str(x).strip()]
    elif isinstance(raw, str):
        values = [x.strip() for x in re.split(r"[，,、;；\s]+", raw) if x.strip()]
    else:
        values = []
    dedup: list[str] = []
    seen: set[str] = set()
    for val in values:
        name = val.split("|", 1)[0].strip()
        if not name or name in seen:
            continue
        seen.add(name)
        dedup.append(name)
    return dedup


def _normalize_event_items(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for raw in events:
        title = str(raw.get("title", "")).strip()
        direction = str(raw.get("direction", "")).strip()
        predicted_sector = str(raw.get("predicted_sector", "")).strip() or direction
        stocks = _normalize_stock_list(raw.get("predicted_stocks"))
        event_type = str(raw.get("event_type", "")).strip() or "狙击名单"
        if not title:
            continue
        normalized.append(
            {
                "title": title,
                "direction": direction,
                "predicted_sector": predicted_sector,
                "predicted_stocks": stocks,
                "event_type": event_type,
            }
        )
    return normalized


def _build_url_with_random() -> str:
    nonce = random.randint(100_000, 999_999)
    return f"{BASE_URL}?{urlencode({'r': nonce})}"


def _fetch_latest_raw(timeout_sec: int = 20) -> str:
    url = _build_url_with_random()
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "application/javascript,text/javascript,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://www.jin10.com/",
        "Connection": "close",
    }
    req = Request(url=url, headers=headers, method="GET")
    with urlopen(req, timeout=timeout_sec) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _parse_newest_js(js_text: str) -> list[dict[str, Any]]:
    match = re.search(r"var\s+newest\s*=\s*(\[.*\])\s*;?\s*$", js_text, flags=re.DOTALL)
    if not match:
        raise ValueError("未匹配到 newest 数组")
    payload = json.loads(match.group(1))
    if not isinstance(payload, list):
        raise ValueError("newest 不是数组")
    return [item for item in payload if isinstance(item, dict)]


def _to_rows(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    placeholder_titles = {"(无标题)", "无标题", "(untitled)", "untitled", "(???)", "???"}
    rows: list[dict[str, Any]] = []
    now_iso = datetime.now(timezone.utc).isoformat()
    for item in items:
        item_id = str(item.get("id", "")).strip()
        if not item_id:
            continue
        data = item.get("data") if isinstance(item.get("data"), dict) else {}
        title = re.sub(r"<[^>]+>", "", str(data.get("title") or "")).strip()
        content = re.sub(r"<[^>]+>", "", str(data.get("content") or "")).strip()
        if not title:
            title = content[:120] if content else ""
        title = re.sub(r"\s+", " ", title).strip()
        if not title:
            continue
        if title in placeholder_titles or title.lower() in placeholder_titles:
            continue
        if re.fullmatch(r"[-—_./,，。:：;；!！?？()\[\]（）【】\s]+", title):
            continue

        news_time = str(item.get("time") or "").strip() or None
        try:
            importance = int(item.get("important") or 0)
        except (TypeError, ValueError):
            importance = 0

        rows.append(
            {
                "news_id": item_id,
                "news_time": news_time,
                "title": title,
                "importance": importance,
                "created_at": now_iso,
            }
        )
    return rows


def _get_supabase_client() -> Any:
    supabase_url = os.getenv("SUPABASE_URL")
    service_role_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
    if not supabase_url or not service_role_key:
        raise ValueError("缺少 Supabase 环境变量：SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY")
    try:
        from supabase import create_client  # type: ignore
    except ImportError as exc:
        raise ImportError("未安装 Supabase SDK，请执行: pip install supabase") from exc
    return create_client(supabase_url, service_role_key)


def _upsert_news_rows(client: Any, rows: list[dict[str, Any]]) -> dict[str, int]:
    if not rows:
        return {"submitted": 0, "inserted": 0, "updated": 0}

    dedup: dict[str, dict[str, Any]] = {}
    for row in rows:
        nid = str(row.get("news_id", "")).strip()
        if nid:
            dedup[nid] = row
    all_rows = list(dedup.values())

    # 仅保留重要快讯（importance >= 1）入库 jin10_news。
    rows: list[dict[str, Any]] = []
    for row in all_rows:
        try:
            importance = int(row.get("importance", 0) or 0)
        except (TypeError, ValueError):
            importance = 0
        if importance >= 1:
            rows.append(row)

    if not rows:
        return {"submitted": 0, "inserted": 0, "updated": 0}

    ids = [str(row.get("news_id", "")).strip() for row in rows if str(row.get("news_id", "")).strip()]

    existing_ids: set[str] = set()
    if ids:
        exists_resp = client.table("jin10_news").select("news_id").in_("news_id", ids).execute()
        existing_rows = getattr(exists_resp, "data", None) or []
        existing_ids = {
            str(item.get("news_id", "")).strip()
            for item in existing_rows
            if item.get("news_id")
        }
    try:
        client.table("jin10_news").upsert(rows, on_conflict="news_id").execute()
    except Exception as exc:
        msg = str(exc)
        if "PGRST205" in msg or "public.jin10_news" in msg:
            raise RuntimeError(
                "Supabase 表 jin10_news 不存在，请先执行项目根目录下的 jin10_news_schema.sql"
            ) from exc
        raise

    submitted = len(rows)
    updated = len([x for x in ids if x in existing_ids])
    inserted = max(0, submitted - updated)
    return {"submitted": submitted, "inserted": inserted, "updated": updated}


def _compute_window_times(window: dict[str, Any], base_day: datetime) -> tuple[datetime, datetime]:
    base = base_day.replace(hour=0, minute=0, second=0, microsecond=0)
    start_hour = int(window["start_hour"])
    end_hour = int(window["end_hour"])
    period_start = base + timedelta(hours=start_hour)
    if end_hour == 24:
        period_end = base + timedelta(days=1)
    else:
        period_end = base + timedelta(hours=end_hour)
    return period_start, period_end


def _resolve_windows_to_run(
    client: Any,
    now_cn: datetime,
    force: bool = False,
) -> list[tuple[dict[str, Any], datetime, datetime]]:
    result: list[tuple[dict[str, Any], datetime, datetime]] = []
    today = now_cn.replace(hour=0, minute=0, second=0, microsecond=0)

    for win in TRIGGER_WINDOWS:
        if win["key"] == "midnight_24" and now_cn.hour < 8:
            base_day = today - timedelta(days=1)
        else:
            base_day = today
        period_start, period_end = _compute_window_times(win, base_day)
        if now_cn < period_end:
            continue
        if force:
            result.append((win, period_start, period_end))
            continue

        exists = (
            client.table("jin10_news_brief")
            .select("id")
            .eq("brief_type", win["key"])
            .eq("period_start", _fmt_dt(period_start))
            .limit(1)
            .execute()
        )
        if getattr(exists, "data", None):
            continue
        result.append((win, period_start, period_end))
    return result


def _iter_day_windows(day: date) -> list[tuple[dict[str, Any], datetime, datetime]]:
    base = datetime(day.year, day.month, day.day, tzinfo=CN_TZ).replace(tzinfo=None)
    windows: list[tuple[dict[str, Any], datetime, datetime]] = []
    for win in TRIGGER_WINDOWS:
        start = base.replace(hour=win["start_hour"], minute=0, second=0, microsecond=0)
        if win["end_hour"] == 24:
            end = base.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        else:
            end = base.replace(hour=win["end_hour"], minute=0, second=0, microsecond=0)
        windows.append((win, start, end))
    return windows


def _resolve_gpt_runtime(model_hint: str | None = None) -> tuple[str, str, str]:
    """统一解析 GPT 模型与专用通道配置（仅 GPT 专用 key/base_url）。"""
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


def _gpt_generate(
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


def _gemini_search_only(query: str) -> str:
    """Gemini + Google Search，仅返回事实搜索结果。"""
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


def _filter_blacklist(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if not any(kw in str(r.get("title", "")) for kw in BLACKLIST_KEYWORDS)]


def _fetch_active_wisdom(client: Any) -> str:
    try:
        resp = (
            client.table("jin10_wisdom")
            .select("category,rule_text,evidence_chain,confidence,hit_count,miss_count,wisdom_type")
            .eq("status", "active")
            .gte("confidence", 0.3)
            .order("confidence", desc=True)
            .limit(30)
            .execute()
        )
        rows = getattr(resp, "data", None) or []
    except Exception:
        try:
            resp = (
                client.table("jin10_wisdom")
                .select("category,rule_text,confidence,hit_count,miss_count")
                .eq("status", "active")
                .gte("confidence", 0.3)
                .order("confidence", desc=True)
                .limit(30)
                .execute()
            )
            rows = getattr(resp, "data", None) or []
        except Exception as exc:
            print(f"  读取智慧规则失败: {exc}")
            return ""

    if not rows:
        return ""

    case_lines: list[str] = []
    rule_lines: list[str] = []
    for row in rows:
        wtype = row.get("wisdom_type", "rule")
        conf = float(row.get("confidence", 0.5) or 0.5)
        hits = int(row.get("hit_count", 0) or 0)
        misses = int(row.get("miss_count", 0) or 0)
        text = str(row.get("rule_text", "")).strip()
        if not text:
            continue
        if wtype == "case":
            case_lines.append(f"- {text}")
        else:
            rule_lines.append(f"- [{conf:.0%}命中, {hits}中/{misses}错] {text}")

    output = "## 历史复盘智慧\n"
    if case_lines:
        output += "### 近期案例\n" + "\n".join(case_lines[:12]) + "\n\n"
    if rule_lines:
        output += "### 归纳规则\n" + "\n".join(rule_lines[:12]) + "\n\n"
    return output


def _check_market_context(client: Any, events: list[dict[str, Any]]) -> str:
    if not events:
        return ""
    now_cn = datetime.now(CN_TZ)
    since_7d = (now_cn - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    since_30d = (now_cn - timedelta(days=30)).strftime("%Y-%m-%d")

    event_repeat: dict[str, int] = {}
    try:
        resp = (
            client.table("jin10_news_brief")
            .select("phase2_events")
            .gte("period_start", since_7d)
            .execute()
        )
        for brief in getattr(resp, "data", None) or []:
            raw = brief.get("phase2_events")
            try:
                past_events = json.loads(raw) if isinstance(raw, str) else raw
            except Exception:
                continue
            if not isinstance(past_events, list):
                continue
            for pe in past_events:
                if not isinstance(pe, dict):
                    continue
                past_title = str(pe.get("title", "")).strip()
                if not past_title:
                    continue
                for ev in events:
                    key = str(ev.get("title", "")).strip()
                    if not key:
                        continue
                    ev_words = set(re.findall(r"[\u4e00-\u9fa5]{2,4}", key + str(ev.get("direction", ""))))
                    past_words = set(re.findall(r"[\u4e00-\u9fa5]{2,4}", past_title))
                    if len(ev_words & past_words) >= 2:
                        event_repeat[key] = event_repeat.get(key, 0) + 1
    except Exception as exc:
        print(f"  查询历史事件失败: {exc}")

    event_scores: dict[str, list[int]] = {}
    try:
        resp = (
            client.table("jin10_review")
            .select("event_title,overall_score")
            .gte("review_date", since_30d)
            .execute()
        )
        for row in getattr(resp, "data", None) or []:
            title = str(row.get("event_title", "")).strip()
            score = int(row.get("overall_score", 0) or 0)
            if not title:
                continue
            rv_words = set(re.findall(r"[\u4e00-\u9fa5]{2,4}", title))
            for ev in events:
                key = str(ev.get("title", "")).strip()
                if not key:
                    continue
                ev_words = set(re.findall(r"[\u4e00-\u9fa5]{2,4}", key + str(ev.get("direction", ""))))
                if len(ev_words & rv_words) >= 2:
                    event_scores.setdefault(key, []).append(score)
    except Exception as exc:
        print(f"  查询历史得分失败: {exc}")

    lines: list[str] = []
    for ev in events:
        title = str(ev.get("title", "")).strip()
        if not title:
            continue
        parts: list[str] = []
        if event_repeat.get(title, 0) > 0:
            parts.append(f"近7天同类事件出现 {event_repeat[title]} 次")
        if event_scores.get(title):
            scores = event_scores[title]
            avg = sum(scores) / len(scores)
            parts.append(f"历史预测平均得分 {avg:.0f}/100（{len(scores)}次）")
        if parts:
            lines.append(f"- {title}：{'；'.join(parts)}")

    if not lines:
        return ""
    return "## 市场上下文（系统自动）\n" + "\n".join(lines)


_PHASE2_SYSTEM = (
    "你是A股事件驱动研究员。只保留能直接影响A股个股或高辨识度细分概念的事件。"
    "拒绝泛宏观噪声，宁缺毋滥。"
)

_PHASE3_SYSTEM = (
    "你是A股短线事件交易研究员。请输出可执行、可验证的事件研判简报。"
    "不要空话，不要泛泛而谈，不构成投资建议。"
)

_VERIFY_SYSTEM = (
    "你是A股事件复盘分析师。请严格、客观地做三层验证并打分，"
    "输出必须是结构化 JSON。"
)

_WISDOM_SYSTEM = (
    "你是量化策略研究员。擅长把事件复盘提炼成可复用规则，"
    "规则必须可验证、可执行。"
)


def _build_phase2_prompt(
    *,
    window_label: str,
    period_start: datetime,
    period_end: datetime,
    lines: list[str],
    wisdom_text: str = "",
) -> str:
    prompt = (
        f"请从以下快讯中筛选有效 A 股催化事件。\n"
        f"窗口：{window_label}，{_fmt_dt(period_start)} ~ {_fmt_dt(period_end)}（北京时间）\n\n"
        "筛选规则：\n"
        "1) 删除纯宏观、外汇、加密货币、与A股产业链弱相关新闻\n"
        "2) 事件可多条，也可以为0条\n"
        "3) 事件必须能映射到具体细分方向，且最好有代表个股\n\n"
    )
    if wisdom_text:
        prompt += wisdom_text + "\n"
    prompt += (
        "快讯列表：\n"
        + "\n".join(lines)
        + "\n\n"
        "输出 JSON 数组，每个元素包含：\n"
        "- title: 事件标题\n"
        "- direction: 方向说明\n"
        "- predicted_sector: 细分方向\n"
        "- predicted_stocks: 1-3个代表个股简称数组（可为空）\n"
        "- event_type: 狙击名单 或 避雷名单\n"
        "只输出 JSON。"
    )
    return prompt


def _build_phase3_prompt(
    events: list[dict[str, Any]],
    *,
    search_results: str,
    context_text: str,
    wisdom_text: str,
) -> str:
    event_lines = "\n".join(
        f"- {ev.get('title')}（方向：{ev.get('direction')}）"
        for ev in events
    )
    prompt = (
        "请根据事件清单、联网搜索事实、历史上下文，输出结构化研判简报。\n"
        "要求：\n"
        "1) 分成【狙击名单】【避雷名单】【无效剔除区】三段\n"
        "2) 每个有效事件至少给触发事实、逻辑链、代表标的\n"
        "3) 代表标的按“股票简称(6位代码)”格式（如无法确认代码可省略代码）\n"
        "4) 每个事件最后附加一行标签：<!-- STOCKS:[\"股票名|代码\",...] -->\n\n"
    )
    if search_results:
        prompt += "## Gemini Google Search 结果\n" + search_results + "\n\n"
    if context_text:
        prompt += context_text + "\n\n"
    if wisdom_text:
        prompt += wisdom_text + "\n\n"
    prompt += "## 初筛事件\n" + event_lines
    return prompt


def _build_verify_prompt(
    *,
    review_date: str,
    events: list[dict[str, Any]],
    concept_boards: list[dict[str, Any]],
    stock_data: dict[str, dict[str, Any]],
) -> str:
    return (
        f"以下是 {review_date} 的事件预测与当日市场数据，请逐条三层验证。\n\n"
        f"## 事件\n{json.dumps(events, ensure_ascii=False, indent=2)}\n\n"
        f"## 当日概念板块涨幅TOP30\n{json.dumps(concept_boards[:30], ensure_ascii=False, indent=2)}\n\n"
        f"## 相关个股实际表现\n{json.dumps(stock_data, ensure_ascii=False, indent=2)}\n\n"
        "输出 JSON 数组，每个对象字段：\n"
        "{"
        '"event_title":"...",'
        '"layer1_result":"hit/miss/partial",'
        '"layer1_reason":"...",'
        '"layer2_predicted_sector":"...",'
        '"layer2_actual_sectors":"...",'
        '"layer2_result":"hit/miss/partial",'
        '"layer2_reason":"...",'
        '"layer3_predicted_stocks":["A","B"],'
        '"layer3_result":"hit/miss/partial",'
        '"layer3_reason":"...",'
        '"overall_score":0-100'
        "}\n"
        "只输出 JSON。"
    )


def _build_wisdom_prompt(case_entries: list[dict[str, Any]], existing_rules: list[dict[str, Any]]) -> str:
    return (
        "请根据案例卡片归纳可复用规则，并更新已有规则统计。\n\n"
        f"## 案例卡片\n{json.dumps(case_entries, ensure_ascii=False, indent=2)}\n\n"
        f"## 已有规则\n{json.dumps(existing_rules, ensure_ascii=False, indent=2)}\n\n"
        "输出 JSON：\n"
        "{"
        '"new_rules":[{"category":"event_judge/sector_map/stock_pick","rule_text":"...","evidence_refs":["事件A","事件B"],"derived_from":"..."}],'
        '"updates":[{"id":123,"hit_delta":1,"miss_delta":0}],'
        '"deprecate":[456]'
        "}\n"
        "如果没有新规则，new_rules 返回空数组。只输出 JSON。"
    )


def _run_ai_pipeline(
    *,
    client: Any,
    window: dict[str, Any],
    period_start: datetime,
    period_end: datetime,
    news_rows: list[dict[str, Any]],
) -> tuple[str, str, str]:
    model_name, gpt_api_key, _ = _resolve_gpt_runtime(os.getenv("GPT_SUMMARY_MODEL", DEFAULT_GPT_MODEL))
    if not news_rows:
        return "本时段无可用快讯。", "none", "[]"

    lines = []
    for row in news_rows[:180]:
        t = str(row.get("news_time") or "").strip() or "-"
        title = str(row.get("title") or "").strip() or "(无标题)"
        lines.append(f"- [{t}] {title}")

    if not gpt_api_key:
        raise ValueError("缺少 GPT_API_KEY（或 OPENAI_GPT_API_KEY），不会回落到 OPENAI_API_KEY")

    wisdom_text = _fetch_active_wisdom(client)
    phase2_prompt = _build_phase2_prompt(
        window_label=window["label"],
        period_start=period_start,
        period_end=period_end,
        lines=lines,
        wisdom_text=wisdom_text,
    )
    try:
        phase2_text = _gpt_generate(
            phase2_prompt,
            system=_PHASE2_SYSTEM,
            temperature=0.2,
            max_tokens=8000,
            reasoning_effort=os.getenv("GPT_REASONING_EFFORT", "medium"),
            model=model_name,
        )
        events = _normalize_event_items(_parse_json_array(phase2_text))
    except Exception as exc:
        print(f"  Phase 2 (GPT-5.4) 调用失败: {exc}")
        events = []

    phase2_json = json.dumps(events, ensure_ascii=False)
    if not events:
        return "本时段无有效A股催化事件。", model_name, phase2_json

    context_text = _check_market_context(client, events)
    search_query = "\n".join(f"- {e['title']}（{e['direction']}）" for e in events[:30])
    print("  Phase 3a: Gemini 联网搜索...")
    search_results = _gemini_search_only(search_query)

    phase3_prompt = _build_phase3_prompt(
        events,
        search_results=search_results,
        context_text=context_text,
        wisdom_text=wisdom_text,
    )
    try:
        print("  Phase 3b: GPT-5.4 深度研判...")
        summary = _gpt_generate(
            phase3_prompt,
            system=_PHASE3_SYSTEM,
            temperature=0.25,
            max_tokens=12000,
            reasoning_effort=os.getenv("GPT_REASONING_EFFORT", "medium"),
            model=model_name,
        )
    except Exception as exc:
        print(f"  Phase 3b (GPT-5.4) 调用失败: {exc}")
        summary = ""

    if not summary:
        fallback = "\n".join(f"- {e['title']} -> {e['direction']}" for e in events)
        summary = f"Phase 3 降级：\n{fallback}"

    return summary, model_name, phase2_json

def _generate_window_brief(
    client: Any,
    *,
    window: dict[str, Any],
    period_start: datetime,
    period_end: datetime,
    force: bool = False,
) -> bool:
    if not force:
        exists = (
            client.table("jin10_news_brief")
            .select("id")
            .eq("brief_type", window["key"])
            .eq("period_start", _fmt_dt(period_start))
            .limit(1)
            .execute()
        )
        if getattr(exists, "data", None):
            return False

    news_resp = (
        client.table("jin10_news")
        .select("news_time,title,importance")
        .gte("news_time", _fmt_dt(period_start))
        .lt("news_time", _fmt_dt(period_end))
        .order("news_time", desc=True)
        .limit(1200)
        .execute()
    )
    news_rows = getattr(news_resp, "data", None) or []
    filtered = _filter_blacklist(news_rows)

    summary, model_name, phase2_json = _run_ai_pipeline(
        client=client,
        window=window,
        period_start=period_start,
        period_end=period_end,
        news_rows=filtered,
    )
    payload = {
        "brief_type": window["key"],
        "period_start": _fmt_dt(period_start),
        "period_end": _fmt_dt(period_end),
        "importance": 0,
        "news_count": len(filtered),
        "summary": summary,
        "model_name": model_name,
        "phase2_events": phase2_json,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        client.table("jin10_news_brief").upsert(
            payload,
            on_conflict="brief_type,period_start",
        ).execute()
    except Exception as exc:
        msg = str(exc)
        if "public.jin10_news_brief" in msg or "PGRST205" in msg:
            raise RuntimeError(
                "Supabase 表 jin10_news_brief 不存在，请执行项目根目录下的 jin10_news_schema.sql"
            ) from exc
        raise

    print(
        f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 已生成简报 "
        f"{window['label']}({window['key']}) "
        f"{_fmt_dt(period_start)}~{_fmt_dt(period_end)} "
        f"原始{len(news_rows)}条 -> 过滤后{len(filtered)}条"
    )
    return True


def _run_brief_jobs(client: Any, *, now_cn: datetime | None = None, force: bool = False) -> int:
    now_cn = now_cn or datetime.now(CN_TZ)
    windows = _resolve_windows_to_run(client, now_cn, force=force)
    generated = 0
    for win, period_start, period_end in windows:
        try:
            if _generate_window_brief(
                client,
                window=win,
                period_start=period_start,
                period_end=period_end,
                force=force,
            ):
                generated += 1
        except Exception as exc:
            print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 窗口 {win['key']} 生成失败: {exc}")
    return generated


def _run_brief_jobs_for_day(client: Any, target_day: date, *, force: bool = False) -> int:
    generated = 0
    for win, period_start, period_end in _iter_day_windows(target_day):
        try:
            if _generate_window_brief(
                client,
                window=win,
                period_start=period_start,
                period_end=period_end,
                force=force,
            ):
                generated += 1
        except Exception as exc:
            print(
                f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] "
                f"{target_day} 窗口 {win['key']} 生成失败: {exc}"
            )
    return generated


def run_collect_once(*, force_briefs: bool = False) -> int:
    js_text = _fetch_latest_raw()
    items = _parse_newest_js(js_text)
    rows = _to_rows(items)
    client = _get_supabase_client()
    sync_stats = _upsert_news_rows(client, rows)
    brief_count = _run_brief_jobs(client, force=force_briefs)
    print(
        f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 抓取 {len(items)} 条，"
        f"提交 {sync_stats['submitted']} 条（新增 {sync_stats['inserted']} / 更新 {sync_stats['updated']}），"
        f"新生成简报 {brief_count} 个窗口"
    )
    return sync_stats["submitted"]


def run_collect_loop(interval_sec: int) -> None:
    while True:
        try:
            run_collect_once()
        except (HTTPError, URLError, TimeoutError, ValueError, RuntimeError) as exc:
            print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 本轮抓取失败: {exc}")
        except Exception as exc:
            print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 未知错误: {type(exc).__name__}: {exc}")
        time.sleep(max(10, interval_sec))


_EM_MCP_URL = "https://ai-saas.eastmoney.com/proxy/b/mcp/tool/selectSecurity"


async def _em_select_security(query: str, select_type: str) -> dict[str, Any]:
    em_key = os.getenv("EM_API_KEY", "")
    if not em_key:
        raise ValueError("缺少 EM_API_KEY 环境变量")
    payload = {
        "query": query,
        "selectType": select_type,
        "toolContext": {"callId": str(uuid.uuid4()), "userInfo": {"userId": em_key}},
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            _EM_MCP_URL,
            json=payload,
            headers={"Content-Type": "application/json", "em_api_key": em_key},
        )
        resp.raise_for_status()
        return resp.json().get("data", {})


def _parse_partial_results_table(text: str) -> list[dict[str, str]]:
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    if not lines:
        return []

    def _split_cells(line: str) -> list[str]:
        return [x.strip() for x in line.split("|") if x.strip()]

    header = _split_cells(lines[0])
    if not header:
        return []
    start_idx = 2 if len(lines) > 1 and re.match(r"^[\s|\-:]+$", lines[1]) else 1

    rows: list[dict[str, str]] = []
    for i in range(start_idx, len(lines)):
        cells = _split_cells(lines[i])
        if len(cells) < len(header):
            cells.extend([""] * (len(header) - len(cells)))
        rows.append(dict(zip(header, cells[: len(header)])))
    return rows


def _em_parse_rows(raw: dict[str, Any]) -> list[dict[str, str]]:
    all_results = raw.get("allResults") if isinstance(raw, dict) else {}
    result_node = all_results.get("result") if isinstance(all_results, dict) else {}
    if not isinstance(result_node, dict):
        result_node = {}

    data_list = result_node.get("dataList", [])
    columns = result_node.get("columns", [])
    if not isinstance(data_list, list) or not data_list:
        partial = raw.get("partialResults", "") if isinstance(raw, dict) else ""
        if isinstance(partial, str) and partial.strip():
            return _parse_partial_results_table(partial)
        return []

    col_map: dict[str, str] = {}
    col_order: list[str] = []
    for col in columns if isinstance(columns, list) else []:
        if not isinstance(col, dict):
            continue
        en = str(col.get("field") or col.get("name") or col.get("key") or "").strip()
        cn = str(col.get("displayName") or col.get("title") or col.get("label") or "").strip()
        if col.get("dateMsg"):
            cn = f"{cn} {col['dateMsg']}".strip()
        if en:
            col_map[en] = cn or en
            col_order.append(en)

    rows: list[dict[str, str]] = []
    for item in data_list:
        if not isinstance(item, dict):
            continue
        row: dict[str, str] = {}
        for en_key in col_order:
            if en_key not in item:
                continue
            cn_name = col_map.get(en_key, en_key)
            row[cn_name] = "" if item[en_key] is None else str(item[en_key])
        rows.append(row)
    return rows


def _csv_get(row: dict[str, str], *prefixes: str) -> str:
    for prefix in prefixes:
        for key, value in row.items():
            if key.startswith(prefix):
                return str(value) if value else ""
    return ""


def _fetch_stock_daily(stock_names: list[str]) -> dict[str, dict[str, Any]]:
    if not stock_names:
        return {}
    try:
        raw = asyncio.get_event_loop().run_until_complete(_em_select_security("全部A股", "A股"))
    except RuntimeError:
        raw = asyncio.run(_em_select_security("全部A股", "A股"))

    rows = _em_parse_rows(raw)
    if not rows:
        print("  EM API 返回无股票数据")

    name_set = {x.strip() for x in stock_names if x.strip()}
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        row_name = _csv_get(row, "名称", "股票名称")
        if not row_name:
            continue
        matched = [target for target in name_set if target in row_name or row_name in target]
        for target in matched:
            if target in result:
                continue
            pct_str = _csv_get(row, "涨跌幅").replace("%", "").strip()
            result[target] = {
                "code": _csv_get(row, "代码", "股票代码"),
                "change_pct": _safe_float(pct_str),
                "close": _safe_float(_csv_get(row, "最新价")),
                "volume": _safe_float(_csv_get(row, "成交量")),
                "turnover_rate": _safe_float(_csv_get(row, "换手率").replace("%", "").strip()),
            }
    for name in stock_names:
        if name not in result:
            result[name] = {"code": "NOT_FOUND", "change_pct": None}
    print(f"  EM API：匹配到 {len([k for k in result if result[k].get('code') != 'NOT_FOUND'])}/{len(name_set)} 只个股")
    return result


def _fetch_concept_boards() -> list[dict[str, Any]]:
    try:
        raw = asyncio.get_event_loop().run_until_complete(
            _em_select_security("今天涨幅最大的概念板块", "板块")
        )
    except RuntimeError:
        raw = asyncio.run(_em_select_security("今天涨幅最大的概念板块", "板块"))

    rows = _em_parse_rows(raw)
    if not rows:
        print("  EM API 概念板块返回空")
        return []

    boards: list[dict[str, Any]] = []
    for row in rows:
        name = _csv_get(row, "板块名称", "名称")
        pct_str = _csv_get(row, "涨跌幅").replace("%", "").strip()
        if name:
            boards.append({"name": name, "change_pct": _safe_float(pct_str)})
    print(f"  EM API：获取 {len(boards)} 个概念板块")
    return boards[:50]

def _is_trade_date(d: date) -> bool:
    return d.weekday() < 5


def _parse_brief_events(summary: str, phase2_events_raw: str | None) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if phase2_events_raw:
        try:
            raw = json.loads(phase2_events_raw)
            if isinstance(raw, list):
                events = _normalize_event_items([x for x in raw if isinstance(x, dict)])
        except Exception:
            events = []
    if events:
        return events

    # 兜底：从 summary 文本里尽量提取
    lines = [ln.strip() for ln in summary.splitlines() if ln.strip()]
    cur: dict[str, Any] | None = None
    fallback: list[dict[str, Any]] = []
    for line in lines:
        if "触发事件" in line:
            if cur and cur.get("title"):
                fallback.append(cur)
            title = re.sub(r".*触发事件[:：]\s*", "", line).strip(" *")
            cur = {
                "title": title,
                "direction": "",
                "predicted_sector": "",
                "predicted_stocks": [],
                "event_type": "狙击名单",
            }
            continue
        if cur is None:
            continue
        if "逻辑" in line or "风险源" in line:
            cur["direction"] = re.sub(r".*(逻辑|风险源)[:：]\s*", "", line).strip(" *")
            if not cur["predicted_sector"]:
                cur["predicted_sector"] = cur["direction"]
        stocks = _extract_stock_names(line)
        if stocks:
            cur["predicted_stocks"] = _normalize_stock_list(cur.get("predicted_stocks", []) + stocks)
        tag = re.search(r'<!--\s*STOCKS:\s*(\[.*?\])\s*-->', line)
        if tag:
            try:
                data = json.loads(tag.group(1))
                cur["predicted_stocks"] = _normalize_stock_list(data)
            except Exception:
                pass
    if cur and cur.get("title"):
        fallback.append(cur)
    return _normalize_event_items(fallback)


def _verify_events(
    events: list[dict[str, Any]],
    stock_data: dict[str, dict[str, Any]],
    concept_boards: list[dict[str, Any]],
    review_date: str,
) -> list[dict[str, Any]]:
    if not events:
        return []
    prompt = _build_verify_prompt(
        review_date=review_date,
        events=events,
        concept_boards=concept_boards,
        stock_data=stock_data,
    )
    try:
        text = _gpt_generate(
            prompt,
            system=_VERIFY_SYSTEM,
            temperature=0.2,
            max_tokens=12000,
            reasoning_effort=os.getenv("GPT_REASONING_EFFORT", "medium"),
            model=os.getenv("GPT_SUMMARY_MODEL", DEFAULT_GPT_MODEL),
        )
        return _parse_json_array(text)
    except Exception as exc:
        print(f"  Phase R1 验证调用失败 (GPT-5.4): {exc}")
        return []


def _save_case_entries(
    client: Any,
    all_events: list[dict[str, Any]],
    verify_map: dict[str, dict[str, Any]],
    review_date: date,
) -> int:
    now_iso = datetime.now(timezone.utc).isoformat()
    written = 0
    for ev in all_events:
        title = str(ev.get("title", "")).strip()
        if not title:
            continue
        vr = verify_map.get(title, {})
        if not vr:
            continue
        score = int(vr.get("overall_score", 0) or 0)
        is_hit = score >= 60
        predicted_stocks = _normalize_stock_list(ev.get("predicted_stocks"))
        outcome_str = (
            f"L1:{vr.get('layer1_result', '?')}/"
            f"L2:{vr.get('layer2_result', '?')}/"
            f"L3:{vr.get('layer3_result', '?')}"
        )
        stocks_str = ",".join(predicted_stocks[:3]) if predicted_stocks else "无个股"
        rule_text = (
            f"{title} -> 预测:{ev.get('predicted_sector', '?')} "
            f"-> 标的:{stocks_str} -> {outcome_str} -> 得分:{score}"
        )
        evidence = {
            "event": title,
            "prediction": ev.get("predicted_sector", "") or ev.get("direction", ""),
            "logic": vr.get("layer2_reason", "") or vr.get("layer1_reason", ""),
            "predicted_stocks": predicted_stocks,
            "outcome": {
                "layer1": vr.get("layer1_result", "pending"),
                "layer2": vr.get("layer2_result", "pending"),
                "layer3": vr.get("layer3_result", "pending"),
                "layer3_detail": vr.get("layer3_reason", ""),
            },
            "result": "hit" if is_hit else "miss",
            "score": score,
            "date": review_date.isoformat(),
        }
        payload = {
            "category": "event_judge",
            "wisdom_type": "case",
            "rule_text": rule_text,
            "evidence_chain": json.dumps([evidence], ensure_ascii=False),
            "source_events": json.dumps([title], ensure_ascii=False),
            "derived_from": f"{review_date.isoformat()} review",
            "hit_count": 1 if is_hit else 0,
            "miss_count": 0 if is_hit else 1,
            "confidence": 1.0 if is_hit else 0.0,
            "status": "active",
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        try:
            client.table("jin10_wisdom").insert(payload).execute()
            written += 1
        except Exception as exc:
            if "duplicate" not in str(exc).lower():
                print(f"  写入案例卡片失败 [{title[:30]}]: {exc}")
    return written


def _update_wisdom(client: Any, review_date: date) -> None:
    since = (review_date - timedelta(days=30)).isoformat()
    try:
        cases_resp = (
            client.table("jin10_wisdom")
            .select("id,rule_text,evidence_chain,source_events,hit_count,miss_count")
            .eq("wisdom_type", "case")
            .eq("status", "active")
            .gte("created_at", since)
            .order("created_at", desc=True)
            .limit(100)
            .execute()
        )
        case_entries = getattr(cases_resp, "data", None) or []
    except Exception as exc:
        print(f"  读取案例卡片失败: {exc}")
        return
    if len(case_entries) < 3:
        print(f"  案例卡片不足3条（当前{len(case_entries)}条），跳过规则归纳")
        return

    try:
        rules_resp = (
            client.table("jin10_wisdom")
            .select("*")
            .eq("wisdom_type", "rule")
            .eq("status", "active")
            .order("confidence", desc=True)
            .limit(50)
            .execute()
        )
        existing_rules = getattr(rules_resp, "data", None) or []
    except Exception as exc:
        print(f"  读取既有规则失败: {exc}")
        existing_rules = []

    prompt = _build_wisdom_prompt(case_entries, existing_rules)
    try:
        text = _gpt_generate(
            prompt,
            system=_WISDOM_SYSTEM,
            temperature=0.25,
            max_tokens=9000,
            reasoning_effort=os.getenv("GPT_REASONING_EFFORT", "medium"),
            model=os.getenv("GPT_SUMMARY_MODEL", DEFAULT_GPT_MODEL),
        )
        result = _parse_json_object(text)
    except Exception as exc:
        print(f"  Phase R2 智慧归纳失败 (GPT-5.4): {exc}")
        return

    now_iso = datetime.now(timezone.utc).isoformat()
    new_rules = result.get("new_rules", [])
    updates = result.get("updates", [])
    deprecate_ids = result.get("deprecate", [])

    for rule in new_rules if isinstance(new_rules, list) else []:
        if not isinstance(rule, dict) or not str(rule.get("rule_text", "")).strip():
            continue
        refs = rule.get("evidence_refs", [])
        payload = {
            "category": rule.get("category", "event_judge"),
            "wisdom_type": "rule",
            "rule_text": str(rule["rule_text"]).strip(),
            "derived_from": rule.get("derived_from", f"归纳自{len(refs) if isinstance(refs, list) else 0}个案例"),
            "source_events": json.dumps(refs if isinstance(refs, list) else [], ensure_ascii=False),
            "hit_count": 0,
            "miss_count": 0,
            "confidence": 0.5,
            "status": "active",
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        try:
            client.table("jin10_wisdom").insert(payload).execute()
        except Exception as exc:
            print(f"  写入新规则失败: {exc}")

    for upd in updates if isinstance(updates, list) else []:
        if not isinstance(upd, dict) or "id" not in upd:
            continue
        rule_id = upd["id"]
        hit_delta = int(upd.get("hit_delta", 0) or 0)
        miss_delta = int(upd.get("miss_delta", 0) or 0)
        orig = next((item for item in existing_rules if item.get("id") == rule_id), None)
        if not orig:
            continue
        new_hit = int(orig.get("hit_count", 0) or 0) + hit_delta
        new_miss = int(orig.get("miss_count", 0) or 0) + miss_delta
        total = new_hit + new_miss
        new_conf = new_hit / total if total > 0 else 0.5
        try:
            client.table("jin10_wisdom").update(
                {
                    "hit_count": new_hit,
                    "miss_count": new_miss,
                    "confidence": round(new_conf, 3),
                    "updated_at": now_iso,
                }
            ).eq("id", rule_id).execute()
        except Exception as exc:
            print(f"  更新规则 {rule_id} 失败: {exc}")

    for dep_id in deprecate_ids if isinstance(deprecate_ids, list) else []:
        try:
            client.table("jin10_wisdom").update(
                {"status": "deprecated", "updated_at": now_iso}
            ).eq("id", dep_id).execute()
        except Exception as exc:
            print(f"  标记规则 {dep_id} deprecated 失败: {exc}")

    print(
        f"  智慧更新完成：新增{len(new_rules) if isinstance(new_rules, list) else 0}条，"
        f"更新{len(updates) if isinstance(updates, list) else 0}条，"
        f"废弃{len(deprecate_ids) if isinstance(deprecate_ids, list) else 0}条"
    )


def _compute_review_periods(trade_date: date) -> list[tuple[str, datetime, datetime]]:
    periods: list[tuple[str, datetime, datetime]] = []
    base = datetime(trade_date.year, trade_date.month, trade_date.day, tzinfo=CN_TZ)
    for win in REVIEW_WINDOWS:
        b = base + timedelta(days=win["base_offset_days"])
        start = b.replace(hour=win["start_hour"], minute=0, second=0, microsecond=0)
        if win["end_hour"] == 24:
            end = b.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        else:
            end = b.replace(hour=win["end_hour"], minute=0, second=0, microsecond=0)
        periods.append((win["key"], start.replace(tzinfo=None), end.replace(tzinfo=None)))
    return periods


def review_one_day(trade_date: date, *, force: bool = False) -> None:
    print(f"\n{'=' * 60}")
    print(f"开始复盘交易日: {trade_date.isoformat()}")
    print(f"{'=' * 60}")

    client = _get_supabase_client()
    periods = _compute_review_periods(trade_date)

    all_events: list[dict[str, Any]] = []
    for brief_type, period_start, _period_end in periods:
        if not force:
            exists = (
                client.table("jin10_review")
                .select("id")
                .eq("review_date", trade_date.isoformat())
                .eq("brief_type", brief_type)
                .eq("period_start", _fmt_dt(period_start))
                .limit(1)
                .execute()
            )
            if getattr(exists, "data", None):
                print(f"  [{brief_type}] 已复盘，跳过")
                continue

        brief_resp = (
            client.table("jin10_news_brief")
            .select("summary,phase2_events,brief_type,period_start")
            .eq("brief_type", brief_type)
            .eq("period_start", _fmt_dt(period_start))
            .limit(1)
            .execute()
        )
        briefs = getattr(brief_resp, "data", None) or []
        if not briefs:
            print(f"  [{brief_type}] 无简报记录")
            continue

        brief = briefs[0]
        summary = str(brief.get("summary", ""))
        phase2_raw = brief.get("phase2_events")
        events = _parse_brief_events(summary, phase2_raw)
        if not events:
            print(f"  [{brief_type}] 简报中未提取到事件")
            continue
        for ev in events:
            ev["_brief_type"] = brief_type
            ev["_period_start"] = _fmt_dt(period_start)
        all_events.extend(events)

    if not all_events:
        print("  本日无待复盘事件")
        return
    print(f"  共提取 {len(all_events)} 条事件")

    all_stock_names: list[str] = []
    for ev in all_events:
        all_stock_names.extend(_normalize_stock_list(ev.get("predicted_stocks")))
    all_stock_names = list(dict.fromkeys([x for x in all_stock_names if x]))

    print(f"  拉取 {len(all_stock_names)} 只个股行情...")
    stock_data = _fetch_stock_daily(all_stock_names) if all_stock_names else {}
    print("  拉取概念板块涨幅...")
    concept_boards = _fetch_concept_boards()

    print("  Phase R1：GPT-5.4 三层验证...")
    verify_results = _verify_events(
        events=all_events,
        stock_data=stock_data,
        concept_boards=concept_boards,
        review_date=trade_date.isoformat(),
    )
    verify_map: dict[str, dict[str, Any]] = {}
    for row in verify_results:
        if isinstance(row, dict):
            key = str(row.get("event_title", "")).strip()
            if key:
                verify_map[key] = row

    now_iso = datetime.now(timezone.utc).isoformat()
    written = 0
    for ev in all_events:
        title = str(ev.get("title", "")).strip()
        if not title:
            continue
        vr = verify_map.get(title, {})
        stocks_perf = {
            sname: stock_data[sname]
            for sname in _normalize_stock_list(ev.get("predicted_stocks"))
            if sname in stock_data
        }
        payload = {
            "review_date": trade_date.isoformat(),
            "brief_type": ev["_brief_type"],
            "period_start": ev["_period_start"],
            "event_title": title,
            "predicted_direction": ev.get("direction", ""),
            "layer1_result": vr.get("layer1_result", "pending"),
            "layer1_reason": vr.get("layer1_reason", ""),
            "layer2_predicted_sector": ev.get("predicted_sector", ""),
            "layer2_actual_sectors": vr.get("layer2_actual_sectors", ""),
            "layer2_result": vr.get("layer2_result", "pending"),
            "layer2_reason": vr.get("layer2_reason", ""),
            "layer3_predicted_stocks": json.dumps(
                _normalize_stock_list(ev.get("predicted_stocks")), ensure_ascii=False
            ),
            "layer3_actual_performance": json.dumps(stocks_perf, ensure_ascii=False),
            "layer3_result": vr.get("layer3_result", "pending"),
            "layer3_reason": vr.get("layer3_reason", ""),
            "overall_score": int(vr.get("overall_score", 0) or 0),
            "created_at": now_iso,
        }
        try:
            client.table("jin10_review").upsert(
                payload,
                on_conflict="review_date,brief_type,period_start,event_title",
            ).execute()
            written += 1
        except Exception as exc:
            print(f"  写入复盘记录失败 [{title[:30]}]: {exc}")
    print(f"  已写入 {written} 条复盘记录")

    print("  生成案例卡片...")
    case_count = _save_case_entries(client, all_events, verify_map, trade_date)
    print(f"  已写入 {case_count} 条案例卡片")

    print("  Phase R2：GPT-5.4 智慧归纳...")
    _update_wisdom(client, trade_date)
    print(f"复盘完成: {trade_date.isoformat()}")


def run_review_loop(*, force: bool = False) -> None:
    print("复盘循环启动：每天北京时间 17:00-17:10 自动触发")
    triggered_today: str | None = None
    while True:
        now_cn = datetime.now(CN_TZ)
        today_str = now_cn.strftime("%Y-%m-%d")
        if now_cn.hour == 17 and now_cn.minute < 10 and triggered_today != today_str:
            today = now_cn.date()
            if _is_trade_date(today):
                try:
                    review_one_day(today, force=force)
                except Exception as exc:
                    print(f"[{_fmt_dt(now_cn)}] 复盘失败: {exc}")
            else:
                print(f"[{today_str}] 非交易日，跳过复盘")
            triggered_today = today_str
        time.sleep(60)


def replay_history(
    start_date: date,
    end_date: date,
    *,
    force: bool = False,
    replay_briefs: bool = True,
    replay_reviews: bool = True,
) -> None:
    if start_date > end_date:
        raise ValueError("start_date 不能晚于 end_date")

    print(
        f"开始历史补回：{start_date.isoformat()} ~ {end_date.isoformat()} "
        f"(force={force}, briefs={replay_briefs}, reviews={replay_reviews})"
    )

    client: Any | None = _get_supabase_client() if replay_briefs else None
    total_briefs = 0
    total_reviews = 0

    if replay_briefs and client is not None:
        for d in _iter_days(start_date, end_date):
            print(f"\n[补简报] {d.isoformat()}")
            generated = _run_brief_jobs_for_day(client, d, force=force)
            total_briefs += generated
            print(f"  当日新增/重建简报窗口: {generated}")

    if replay_reviews:
        for d in _iter_days(start_date, end_date):
            if not _is_trade_date(d):
                continue
            print(f"\n[补复盘] {d.isoformat()}")
            review_one_day(d, force=force)
            total_reviews += 1

    print(
        f"\n历史补回完成：处理日期 {start_date.isoformat()} ~ {end_date.isoformat()}，"
        f"简报窗口重建 {total_briefs} 个，复盘日处理 {total_reviews} 天"
    )


def run_service_loop(fetch_interval_sec: int) -> None:
    print(f"全流程循环启动：采集间隔 {fetch_interval_sec}s，复盘触发 17:00")
    next_collect = 0.0
    triggered_today: str | None = None
    while True:
        now_mono = time.monotonic()
        if now_mono >= next_collect:
            try:
                run_collect_once()
            except Exception as exc:
                print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 采集轮次失败: {exc}")
            next_collect = time.monotonic() + max(10, fetch_interval_sec)

        now_cn = datetime.now(CN_TZ)
        today_str = now_cn.strftime("%Y-%m-%d")
        if now_cn.hour == 17 and now_cn.minute < 10 and triggered_today != today_str:
            today = now_cn.date()
            if _is_trade_date(today):
                try:
                    review_one_day(today)
                except Exception as exc:
                    print(f"[{_fmt_dt(now_cn)}] 自动复盘失败: {exc}")
            else:
                print(f"[{today_str}] 非交易日，跳过自动复盘")
            triggered_today = today_str

        time.sleep(5)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Jin10 统一分析脚本：定期抓取新闻、定期事件预判、定期复盘沉淀，"
            "支持历史补回（Gemini搜索 + GPT-5.4总结）。"
        )
    )
    parser.add_argument("--once", action="store_true", help="兼容旧参数：等价 --collect-once")
    parser.add_argument("--collect-once", action="store_true", help="仅执行一次抓取+到点简报生成")
    parser.add_argument("--collect-loop", action="store_true", help="仅执行抓取循环")
    parser.add_argument("--collect-interval", type=int, default=120, help="采集循环间隔秒数（默认120）")

    parser.add_argument("--review-date", type=str, default=None, help="指定复盘日期 YYYY-MM-DD")
    parser.add_argument("--review-loop", action="store_true", help="仅运行日终复盘循环")

    parser.add_argument("--replay-start", type=str, default=None, help="历史补回起始日期 YYYY-MM-DD")
    parser.add_argument("--replay-end", type=str, default=None, help="历史补回结束日期 YYYY-MM-DD")
    parser.add_argument("--replay-skip-brief", action="store_true", help="补回时跳过简报重建")
    parser.add_argument("--replay-skip-review", action="store_true", help="补回时跳过复盘重建")

    parser.add_argument("--force", action="store_true", help="覆盖已存在的记录（简报/复盘）")
    parser.add_argument("--service-loop", action="store_true", help="全流程循环（默认行为）")
    return parser


if __name__ == "__main__":
    print(
        "NewsAnalysis.py has been retired as a formal runtime entry.\n"
        "Use controller.py for production scheduling, or use the V2/sector one-shot workers directly.",
        file=sys.stderr,
    )
    raise SystemExit(1)
