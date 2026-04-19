from __future__ import annotations

import json
import random
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .supabase_client import get_supabase_client


BASE_URL = "https://www.jin10.com/flash_newest.js"


def _build_url_with_random() -> str:
    nonce = random.randint(100_000, 999_999)
    return f"{BASE_URL}?{urlencode({'r': nonce})}"


def fetch_jin10_raw(timeout_sec: int = 20) -> str:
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


def parse_newest_js(js_text: str) -> list[dict[str, Any]]:
    match = re.search(r"var\s+newest\s*=\s*(\[.*\])\s*;?\s*$", js_text, flags=re.DOTALL)
    if not match:
        raise ValueError("未匹配到 newest 数组")
    payload = json.loads(match.group(1))
    if not isinstance(payload, list):
        raise ValueError("newest 不是数组")
    return [item for item in payload if isinstance(item, dict)]


def normalize_jin10_rows(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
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


def upsert_jin10_news_rows(client: Any, rows: list[dict[str, Any]]) -> dict[str, int]:
    if not rows:
        return {"submitted": 0, "inserted": 0, "updated": 0}

    dedup: dict[str, dict[str, Any]] = {}
    for row in rows:
        nid = str(row.get("news_id", "")).strip()
        if nid:
            dedup[nid] = row
    all_rows = list(dedup.values())

    filtered_rows: list[dict[str, Any]] = []
    for row in all_rows:
        try:
            importance = int(row.get("importance", 0) or 0)
        except (TypeError, ValueError):
            importance = 0
        if importance >= 1:
            filtered_rows.append(row)

    if not filtered_rows:
        return {"submitted": 0, "inserted": 0, "updated": 0}

    ids = [str(row.get("news_id", "")).strip() for row in filtered_rows if str(row.get("news_id", "")).strip()]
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
        client.table("jin10_news").upsert(filtered_rows, on_conflict="news_id").execute()
    except Exception as exc:
        msg = str(exc)
        if "PGRST205" in msg or "public.jin10_news" in msg:
            raise RuntimeError(
                "Supabase 表 jin10_news 不存在，请先执行项目根目录下的 jin10_news_schema.sql"
            ) from exc
        raise

    submitted = len(filtered_rows)
    updated = len([x for x in ids if x in existing_ids])
    inserted = max(0, submitted - updated)
    return {"submitted": submitted, "inserted": inserted, "updated": updated}


def pull_latest_into_jin10() -> dict[str, int]:
    client = get_supabase_client()
    js_text = fetch_jin10_raw()
    items = parse_newest_js(js_text)
    rows = normalize_jin10_rows(items)
    return upsert_jin10_news_rows(client, rows)

