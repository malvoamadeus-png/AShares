# -*- coding: utf-8 -*-
"""V2 Jin10 -> EventCard 最小主链路。"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from shared.json_utils import parse_json_array, parse_json_object
from shared.jin10 import (
    fetch_jin10_raw,
    normalize_jin10_rows,
    parse_newest_js,
    upsert_jin10_news_rows,
)
from shared.llm import run_gpt
from shared.settings import DEFAULT_GPT_MODEL, load_env
from shared.supabase_client import get_supabase_client
from shared.time_utils import CN_TZ
from windows_console import disable_quick_edit_mode

EVENT_TYPE_PRIMARY_CHOICES = [
    "policy_regulation",
    "company_announcement",
    "price_move",
    "supply_disruption",
    "demand_change",
    "technology_breakthrough",
    "industry_standard",
    "order_contract",
    "geopolitical_risk",
    "financial_statement",
    "capital_market_action",
]

MARKET_SCOPE_CHOICES = [
    "single_stock",
    "sector",
    "industry_chain",
    "cross_market",
    "macro_mapping",
]

IMPORTANCE_LEVEL_CHOICES = ["low", "medium", "high", "critical"]
NOVELTY_LEVEL_CHOICES = [
    "old_story",
    "known_story_new_detail",
    "meaningful_new_story",
    "structural_new_story",
]

THESIS_TYPE_CHOICES = [
    "theme_ignition",
    "single_stock_repricing",
    "industry_chain_pass_through",
    "supply_shock_trade",
    "policy_expectation_trade",
    "price_elasticity_trade",
    "order_realization_trade",
    "observation_only",
]

IMPACT_SCOPE_CHOICES = [
    "single_stock_only",
    "leading_names_first",
    "sector_diffusion_possible",
    "industry_chain_wide",
]

TIME_HORIZON_CHOICES = [
    "intraday",
    "t_plus_1_to_3",
    "one_week",
    "multi_week",
    "structural_tracking",
]

PRIORITY_LEVEL_CHOICES = ["watch", "important", "urgent", "must_review"]
TRADEABILITY_LEVEL_CHOICES = [
    "noise",
    "observe_only",
    "conditional_trade",
    "high_conviction_if_confirmed",
]

ROLE_TYPE_CHOICES = [
    "theme_leader",
    "high_recognition",
    "core_component",
    "system_integrator",
    "resource_upstream",
    "price_elasticity",
    "order_realization",
    "policy_anchor",
    "follow_up_candidate",
    "comparison_baseline",
]

MAPPING_CONFIDENCE_CHOICES = ["low", "medium", "high"]

TASK_TYPE_CHOICES = [
    "price_watch",
    "policy_watch",
    "commodity_watch",
    "company_filing_watch",
    "leading_stock_watch",
    "market_board_watch",
    "supply_chain_watch",
    "geopolitical_watch",
    "theme_rotation_watch",
    "review_watch",
]

TASK_FREQUENCY_CHOICES = ["1m", "5m", "15m", "1h", "daily", "weekly"]
TASK_PRIORITY_CHOICES = ["low", "medium", "high", "critical"]

DEFAULT_MAX_STOCKS = 5
DEFAULT_MAX_TASKS = 4
OBSERVE_ONLY_MAX_STOCKS = 2
OBSERVE_ONLY_MAX_TASKS = 2
THEME_STATE_CHOICES = ["hot", "warm", "cooling", "cold"]
THEME_DELTA_CHOICES = ["escalation", "continuation", "deescalation", "noise"]
THEME_SCORE_DELTAS = {
    "escalation": 2,
    "continuation": 0,
    "deescalation": -1,
    "noise": -2,
}


_CANDIDATE_SYSTEM = (
    "你是A股事件候选检测器。你的任务不是写研报，而是把原始快讯整理成内部事件卡。"
    "整体原则是宁可保守拒绝，也不要把映射模糊、交易性很弱的内容硬做成 candidate。"
    "只有具备明确 A 股映射，或者具备清晰海外到 A 股传导链条的消息，才适合进入 candidate。"
    "同一张事件卡必须保持单一主线，不要把时间接近但因果链不同、市场变量不同、只是背景相似的消息拼盘式合并。"
    "每个输出对象必须提供 theme_key、theme_delta、delta_reason，用于追踪主题边际变化。"
)

_FAST_HYPOTHESIS_SYSTEM = (
    "你是A股事件驱动研究员。请基于单个事件卡输出轻量交易假设、股票角色和基础观察任务。"
    "要求克制、可执行、可追踪，不要空话。"
    "如果 A 股映射较弱、传导链条不清、或者更适合观察而非交易，优先输出 observation_only / observe_only，"
    "不要为了凑完整度硬编股票和任务。"
    "需要结合主题状态(theme_state/theme_delta)评估边际变化，而不是仅根据单条新闻字面利好做交易结论。"
)


def _sha1_text(*parts: Any) -> str:
    text = "||".join(str(x or "") for x in parts)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _parse_cn_timestamp(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=CN_TZ)
        return dt.astimezone(CN_TZ)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=CN_TZ)
        except ValueError:
            continue
    return None


def _to_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat()


def _ensure_str_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        vals = [str(x).strip() for x in raw if str(x).strip()]
    elif isinstance(raw, str):
        vals = [raw.strip()] if raw.strip() else []
    else:
        vals = []
    seen: set[str] = set()
    result: list[str] = []
    for val in vals:
        if val in seen:
            continue
        seen.add(val)
        result.append(val)
    return result


def _pick_choice(raw: Any, allowed: list[str], default: str) -> str:
    value = str(raw or "").strip()
    return value if value in allowed else default


def _clean_news_title(raw: Any) -> str:
    text = re.sub(r"<[^>]+>", "", str(raw or "")).strip()
    return re.sub(r"\s+", " ", text).strip()


def _is_invalid_news_title(raw: Any) -> bool:
    title = _clean_news_title(raw)
    if not title:
        return True
    placeholder_titles = {"(无标题)", "无标题", "(untitled)", "untitled", "(???)", "???"}
    if title in placeholder_titles or title.lower() in placeholder_titles:
        return True
    return bool(re.fullmatch(r"[-—_./,，。:：;；!！?？()\[\]（）【】\s]+", title))


def _normalize_theme_key(raw: Any, *, fallback_title: str, fallback_type: str) -> str:
    value = str(raw or "").strip().lower()
    if value in {"", "none", "null", "n/a", "na", "unknown", "无", "未分类"}:
        value = ""
    value = re.sub(r"\s+", "_", value)
    if value:
        return value[:80]
    title = re.sub(r"\s+", "", str(fallback_title or "").strip().lower())
    etype = re.sub(r"\s+", "_", str(fallback_type or "").strip().lower()) or "misc"
    if title:
        return f"{etype}:{title[:32]}"
    return ""


def _score_to_theme_state(score: int) -> str:
    if score >= 6:
        return "hot"
    if score >= 3:
        return "warm"
    if score >= 1:
        return "cooling"
    return "cold"


def _apply_theme_transition(prev_score: int, prev_cooling_streak: int, theme_delta: str) -> tuple[int, str, int]:
    score_delta = THEME_SCORE_DELTAS.get(theme_delta, 0)
    new_score = max(0, min(10, prev_score + score_delta))
    if theme_delta in {"deescalation", "noise"}:
        cooling_streak = prev_cooling_streak + 1
    elif theme_delta == "escalation":
        cooling_streak = 0
    else:
        cooling_streak = max(0, prev_cooling_streak)
    return new_score, _score_to_theme_state(new_score), cooling_streak


def _pick_theme_delta(raw: Any) -> str:
    return _pick_choice(raw, THEME_DELTA_CHOICES, "continuation")


def _coerce_theme_snapshot(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except Exception:
            return {}
    return {}


def _should_force_observe_only(theme_state: str, theme_delta: str) -> bool:
    return theme_state in {"cooling", "cold"} and theme_delta in {"continuation", "noise"}


def _upsert_theme_memory(
    client: Any,
    *,
    theme_key: str,
    theme_name: str,
    theme_delta: str,
    event_dt: datetime,
) -> dict[str, Any]:
    resp = client.table("theme_memory").select(
        "theme_key,theme_name,state,score,last_event_at,last_escalation_at,cooling_streak"
    ).eq("theme_key", theme_key).limit(1).execute()
    rows = getattr(resp, "data", None) or []
    current = rows[0] if rows else {}

    prev_score = int(current.get("score", 0) or 0)
    prev_state = str(current.get("state", "")).strip()
    if prev_state not in THEME_STATE_CHOICES:
        prev_state = _score_to_theme_state(prev_score)
    prev_cooling_streak = int(current.get("cooling_streak", 0) or 0)

    new_score, new_state, new_cooling_streak = _apply_theme_transition(prev_score, prev_cooling_streak, theme_delta)
    event_ts = event_dt.astimezone(timezone.utc).isoformat()
    last_escalation_at = (
        event_ts if theme_delta == "escalation" else (current.get("last_escalation_at") or None)
    )

    payload = {
        "theme_key": theme_key,
        "theme_name": str(theme_name or current.get("theme_name") or theme_key).strip()[:120] or theme_key,
        "state": new_state,
        "score": new_score,
        "last_event_at": event_ts,
        "last_escalation_at": last_escalation_at,
        "cooling_streak": new_cooling_streak,
    }
    client.table("theme_memory").upsert(payload, on_conflict="theme_key").execute()

    return {
        "theme_key": theme_key,
        "theme_name": payload["theme_name"],
        "state": new_state,
        "score": new_score,
        "prev_state": prev_state,
        "prev_score": prev_score,
        "delta": theme_delta,
        "cooling_streak": new_cooling_streak,
        "last_escalation_at": last_escalation_at,
        "last_event_at": event_ts,
    }


def _dedupe_stock_rows(rows: list[dict[str, Any]], *, limit: int) -> list[dict[str, Any]]:
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for row in sorted(rows, key=lambda item: int(item.get("priority_rank", 999) or 999)):
        key = str(row.get("stock_code") or row.get("stock_name") or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        row["priority_rank"] = len(result) + 1
        result.append(row)
        if len(result) >= limit:
            break
    return result


def _dedupe_task_rows(rows: list[dict[str, Any]], *, limit: int) -> list[dict[str, Any]]:
    seen: set[tuple[str, str]] = set()
    result: list[dict[str, Any]] = []
    for row in rows:
        key = (str(row.get("task_type") or "").strip(), str(row.get("task_subject") or "").strip())
        if not key[0] or not key[1] or key in seen:
            continue
        seen.add(key)
        result.append(row)
        if len(result) >= limit:
            break
    return result


def _next_run_at(freq: str, now_utc: datetime) -> datetime:
    if freq == "1m":
        return now_utc + timedelta(minutes=1)
    if freq == "5m":
        return now_utc + timedelta(minutes=5)
    if freq == "15m":
        return now_utc + timedelta(minutes=15)
    if freq == "1h":
        return now_utc + timedelta(hours=1)
    if freq == "daily":
        return now_utc + timedelta(days=1)
    return now_utc + timedelta(days=7)


def _pull_latest_into_jin10() -> dict[str, int]:
    client = get_supabase_client()
    js_text = fetch_jin10_raw()
    items = parse_newest_js(js_text)
    rows = normalize_jin10_rows(items)
    return upsert_jin10_news_rows(client, rows)


def _fetch_recent_jin10_rows(
    client: Any,
    *,
    limit: int,
    since_hours: int | None,
    min_importance: int = 1,
) -> list[dict[str, Any]]:
    query = (
        client.table("jin10_news")
        .select("news_id,news_time,title,importance,created_at")
        .gte("importance", min_importance)
        .order("news_time", desc=True)
        .limit(limit)
    )
    if since_hours is not None and since_hours > 0:
        since_dt = datetime.now(CN_TZ) - timedelta(hours=since_hours)
        query = query.gte("news_time", since_dt.strftime("%Y-%m-%d %H:%M:%S"))
    resp = query.execute()
    return getattr(resp, "data", None) or []


def sync_raw_news_from_jin10(
    client: Any,
    *,
    limit: int = 500,
    since_hours: int | None = 72,
    min_importance: int = 1,
) -> dict[str, int]:
    source_rows = _fetch_recent_jin10_rows(
        client,
        limit=limit,
        since_hours=since_hours,
        min_importance=min_importance,
    )
    rows = [row for row in source_rows if not _is_invalid_news_title(row.get("title"))]
    if not rows:
        return {"submitted": 0, "inserted": 0, "updated": 0}

    ids = [str(row.get("news_id", "")).strip() for row in rows if str(row.get("news_id", "")).strip()]
    existing: set[str] = set()
    if ids:
        resp = (
            client.table("raw_news")
            .select("source_message_id")
            .eq("source", "jin10")
            .in_("source_message_id", ids)
            .execute()
        )
        existing = {
            str(item.get("source_message_id", "")).strip()
            for item in (getattr(resp, "data", None) or [])
            if str(item.get("source_message_id", "")).strip()
        }

    payloads: list[dict[str, Any]] = []
    for row in rows:
        news_id = str(row.get("news_id", "")).strip()
        if not news_id:
            continue
        title = _clean_news_title(row.get("title"))
        if not title:
            continue
        news_dt = _parse_cn_timestamp(str(row.get("news_time", "")).strip())
        payloads.append(
            {
                "source": "jin10",
                "source_message_id": news_id,
                "source_type": "flash_news",
                "published_at": _to_iso(news_dt) or datetime.now(timezone.utc).isoformat(),
                "title": title,
                "content": title,
                "url": None,
                "language": "zh",
                "region": "CN",
                "importance_hint": int(row.get("importance", 0) or 0),
                "dedupe_hash": _sha1_text("jin10", news_id, title, row.get("news_time")),
                "entities_raw": [],
                "raw_payload": {
                    "origin_table": "jin10_news",
                    "news_id": news_id,
                    "news_time": row.get("news_time"),
                    "importance": int(row.get("importance", 0) or 0),
                    "created_at": row.get("created_at"),
                },
            }
        )

    if not payloads:
        return {"submitted": 0, "inserted": 0, "updated": 0}
    valid_ids = {str(x.get("source_message_id", "")).strip() for x in payloads}
    client.table("raw_news").upsert(payloads, on_conflict="source,source_message_id").execute()
    submitted = len(payloads)
    updated = len([x for x in valid_ids if x in existing])
    inserted = max(0, submitted - updated)
    return {"submitted": submitted, "inserted": inserted, "updated": updated}


def _fetch_unlinked_raw_news(
    client: Any,
    *,
    limit: int = 30,
    min_importance: int = 1,
    sources: tuple[str, ...] = ("jin10", "watch_task"),
) -> list[dict[str, Any]]:
    source_list = [s for s in sources if s]
    if not source_list:
        return []
    resp = (
        client.table("raw_news")
        .select("raw_news_id,source,source_message_id,published_at,title,content,importance_hint")
        .in_("source", source_list)
        .order("published_at", desc=True)
        .limit(max(limit * 8, 120))
        .execute()
    )
    rows = getattr(resp, "data", None) or []
    if not rows:
        return []

    filtered_rows: list[dict[str, Any]] = []
    for row in rows:
        source = str(row.get("source", "")).strip()
        importance = int(row.get("importance_hint", 0) or 0)
        # Jin10 维持 importance 门槛；watch_task 作为回流信号默认放行。
        if source == "jin10" and importance < min_importance:
            continue
        title = _clean_news_title(row.get("title"))
        if _is_invalid_news_title(title):
            continue
        normalized_row = dict(row)
        normalized_row["title"] = title
        filtered_rows.append(normalized_row)

    if not filtered_rows:
        return []

    raw_ids = [
        str(row.get("raw_news_id", "")).strip()
        for row in filtered_rows
        if str(row.get("raw_news_id", "")).strip()
    ]
    if not raw_ids:
        return []
    ref_resp = client.table("event_source_refs").select("raw_news_id").in_("raw_news_id", raw_ids).execute()
    linked = {
        str(item.get("raw_news_id", "")).strip()
        for item in (getattr(ref_resp, "data", None) or [])
        if str(item.get("raw_news_id", "")).strip()
    }
    pending = [row for row in filtered_rows if str(row.get("raw_news_id", "")).strip() not in linked]
    return pending[:limit]


def _build_candidate_prompt(raw_rows: list[dict[str, Any]]) -> str:
    lines = []
    for row in raw_rows:
        raw_id = str(row.get("raw_news_id", "")).strip()
        source = str(row.get("source", "")).strip()
        title = str(row.get("title", "")).strip()
        published_at = str(row.get("published_at", "")).strip()
        importance = int(row.get("importance_hint", 0) or 0)
        lines.append(
            f"- raw_news_id={raw_id} | source={source} | time={published_at} | "
            f"importance={importance} | title={title}"
        )
    return (
        "请把以下原始快讯整理成内部事件卡。\n"
        "要求：\n"
        "1) 尽量覆盖所有输入 raw_news_id，允许把相近消息合并成一个事件\n"
        "2) 每个输出对象都必须包含 source_raw_news_ids\n"
        "3) decision 只能是 candidate 或 rejected\n"
        f"4) event_type_primary 优先从 {EVENT_TYPE_PRIMARY_CHOICES} 里选\n"
        f"5) market_scope 只能从 {MARKET_SCOPE_CHOICES} 里选\n"
        f"6) importance_level 只能从 {IMPORTANCE_LEVEL_CHOICES} 里选\n"
        f"7) novelty_level 只能从 {NOVELTY_LEVEL_CHOICES} 里选\n"
        "8) candidate 必须满足：存在明确 A 股映射，或者存在可以说清楚的海外到 A 股传导链条\n"
        "9) 以下内容默认应判 rejected：海外采访/评论/表态、地方社会新闻、劳工纠纷、治安案件、情绪图表、指数技术图、国债拍卖统计、例行宏观碎片、只有海外市场含义但缺乏 A 股映射的新闻\n"
        "10) 对于地缘、能源、商品、宏观类新闻，只有在能够明确指出受影响的 A 股方向、行业链条或公司线索时，才可进入 candidate，否则 rejected\n"
        "11) 合并规则从严：只有当多条快讯描述的是同一核心事实，或共同指向同一条明确的市场传导变量时，才允许合并\n"
        "12) 一张事件卡只允许一个主驱动、一个主传导链、一个主要市场变量；如果同时掺杂战场进展、官员讲话、公司表态、价格异动等多种不同层级信息，应拆开或拒绝较弱部分\n"
        "13) 不要把只是背景噪音的 headlines 塞进已经成立的事件卡；宁可保留 1 到 4 条最关键 source_raw_news_ids，把其余弱相关内容单独 rejected\n"
        "14) 对地缘类新闻，只有真正改变油价、航运、供给、制裁、保险、运力等市场变量的事实，才可并入 candidate；单纯战况播报、个体袭击、零散治安事件通常不应并入\n"
        "15) 不要为了覆盖率把弱相关内容硬做成 candidate，宁可保守\n"
        "16) candidate 的 event_title、event_summary、trigger_facts 必须围绕同一主线，不能写成杂糅拼盘\n"
        "17) theme_delta 只能从 ['escalation','continuation','deescalation','noise'] 里选\n"
        "18) 每条输出都必须给 theme_key（稳定主题键）与 delta_reason（为什么是该 delta）\n"
        "19) rejected 也要给 rejection_reason，便于内部消化，不要漏掉\n\n"
        "输出 JSON 数组，每个对象字段：\n"
        "{"
        '"source_raw_news_ids":["..."],'
        '"decision":"candidate/rejected",'
        '"event_title":"...",'
        '"event_summary":"...",'
        '"event_type_primary":"...",'
        '"market_scope":"...",'
        '"importance_level":"...",'
        '"novelty_level":"...",'
        '"trigger_facts":["..."],'
        '"counter_facts":["..."],'
        '"primary_entities":["..."],'
        '"secondary_entities":["..."],'
        '"event_tags":["..."],'
        '"theme_key":"...",'
        '"theme_delta":"...",'
        '"delta_reason":"...",'
        '"rejection_reason":"..."'
        "}\n"
        "只输出 JSON。\n\n"
        "原始快讯：\n" + "\n".join(lines)
    )


def detect_candidate_events(client: Any, *, limit: int = 20, min_importance: int = 1) -> dict[str, int]:
    raw_rows = _fetch_unlinked_raw_news(client, limit=limit, min_importance=min_importance)
    if not raw_rows:
        return {
            "pending_raw_news": 0,
            "created_events": 0,
            "rejected_events": 0,
            "theme_linked_events": 0,
            "theme_state_updates": 0,
            "watch_source_candidates": 0,
        }

    prompt = _build_candidate_prompt(raw_rows)
    text = run_gpt(
        prompt,
        system=_CANDIDATE_SYSTEM,
        temperature=0.1,
        max_tokens=7000,
        reasoning_effort="medium",
        model=DEFAULT_GPT_MODEL,
    )
    parsed = parse_json_array(text)

    raw_map = {str(row.get("raw_news_id", "")).strip(): row for row in raw_rows}
    covered_ids: set[str] = set()
    created_events = 0
    rejected_events = 0
    theme_linked_events = 0
    theme_state_updates = 0
    watch_source_candidates = len([r for r in raw_rows if str(r.get("source", "")).strip() == "watch_task"])

    for item in parsed:
        source_ids = [rid for rid in _ensure_str_list(item.get("source_raw_news_ids")) if rid in raw_map]
        if not source_ids:
            continue
        covered_ids.update(source_ids)

        decision = str(item.get("decision", "")).strip().lower()
        is_candidate = decision == "candidate"
        published_values = [
            datetime.fromisoformat(str(raw_map[rid]["published_at"]).replace("Z", "+00:00"))
            for rid in source_ids
            if raw_map[rid].get("published_at")
        ]
        event_dt = max(published_values) if published_values else datetime.now(timezone.utc)

        event_id = str(uuid.uuid4())
        event_title = (
            str(item.get("event_title", "")).strip()
            or str(raw_map[source_ids[0]].get("title", "")).strip()
            or "(未命名事件)"
        )
        event_summary = (
            str(item.get("event_summary", "")).strip()
            or str(raw_map[source_ids[0]].get("title", "")).strip()
            or "(无摘要)"
        )
        event_type_primary = _pick_choice(item.get("event_type_primary"), EVENT_TYPE_PRIMARY_CHOICES, "company_announcement")
        theme_key = _normalize_theme_key(
            item.get("theme_key"),
            fallback_title=event_title if is_candidate else "",
            fallback_type=event_type_primary if is_candidate else "",
        )
        theme_delta = _pick_theme_delta(item.get("theme_delta"))
        delta_reason = str(item.get("delta_reason", "")).strip() or None
        payload = {
            "event_id": event_id,
            "version": 1,
            "is_latest": True,
            "event_title": event_title,
            "event_summary": event_summary,
            "event_date": event_dt.astimezone(CN_TZ).date().isoformat(),
            "event_status": "active" if is_candidate else "rejected",
            "lifecycle_stage": "candidate_detected",
            "importance_level": _pick_choice(item.get("importance_level"), IMPORTANCE_LEVEL_CHOICES, "medium"),
            "novelty_level": _pick_choice(item.get("novelty_level"), NOVELTY_LEVEL_CHOICES, "meaningful_new_story"),
            "market_scope": _pick_choice(item.get("market_scope"), MARKET_SCOPE_CHOICES, "sector"),
            "event_type_primary": event_type_primary,
            "event_type_secondary": None,
            "theme_key": theme_key or None,
            "theme_delta": theme_delta if theme_key else None,
            "theme_state_snapshot": {},
            "delta_reason": delta_reason if theme_key else None,
            "trigger_facts": _ensure_str_list(item.get("trigger_facts")),
            "counter_facts": _ensure_str_list(item.get("counter_facts")),
            "source_refs": source_ids,
            "primary_entities": _ensure_str_list(item.get("primary_entities")),
            "secondary_entities": _ensure_str_list(item.get("secondary_entities")),
            "event_tags": _ensure_str_list(item.get("event_tags")),
            "confidence_initial": 0.7 if is_candidate else 0.2,
            "related_event_ids": [],
            "rejection_reason": str(item.get("rejection_reason", "")).strip() if not is_candidate else None,
        }
        if is_candidate and theme_key:
            payload["theme_state_snapshot"] = _upsert_theme_memory(
                client,
                theme_key=theme_key,
                theme_name=event_title,
                theme_delta=theme_delta,
                event_dt=event_dt,
            )
            theme_linked_events += 1
            theme_state_updates += 1
        client.table("event_cards").insert(payload).execute()

        link_rows = []
        for idx, raw_id in enumerate(source_ids):
            link_rows.append(
                {
                    "event_id": event_id,
                    "raw_news_id": raw_id,
                    "ref_role": "supporting_fact" if is_candidate else "rejected_noise",
                    "is_primary": idx == 0,
                }
            )
        client.table("event_source_refs").insert(link_rows).execute()

        if is_candidate:
            created_events += 1
        else:
            rejected_events += 1

    uncovered = [rid for rid in raw_map if rid not in covered_ids]
    for rid in uncovered:
        row = raw_map[rid]
        event_id = str(uuid.uuid4())
        title = str(row.get("title", "")).strip() or "(未命名事件)"
        published_at = str(row.get("published_at", "")).strip()
        try:
            event_dt = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
        except Exception:
            event_dt = datetime.now(timezone.utc)
        client.table("event_cards").insert(
            {
                "event_id": event_id,
                "version": 1,
                "is_latest": True,
                "event_title": title,
                "event_summary": title,
                "event_date": event_dt.astimezone(CN_TZ).date().isoformat(),
                "event_status": "rejected",
                "lifecycle_stage": "candidate_detected",
                "importance_level": "low",
                "novelty_level": "known_story_new_detail",
                "market_scope": "single_stock",
                "event_type_primary": "company_announcement",
                "theme_key": None,
                "theme_delta": None,
                "theme_state_snapshot": {},
                "delta_reason": None,
                "trigger_facts": [title],
                "counter_facts": [],
                "source_refs": [rid],
                "primary_entities": [],
                "secondary_entities": [],
                "event_tags": ["fallback_uncovered"],
                "confidence_initial": 0.1,
                "related_event_ids": [],
                "rejection_reason": "候选检测未覆盖，默认低优先级噪音",
            }
        ).execute()
        client.table("event_source_refs").insert(
            {
                "event_id": event_id,
                "raw_news_id": rid,
                "ref_role": "rejected_noise",
                "is_primary": True,
            }
        ).execute()
        rejected_events += 1

    return {
        "pending_raw_news": len(raw_rows),
        "created_events": created_events,
        "rejected_events": rejected_events,
        "theme_linked_events": theme_linked_events,
        "theme_state_updates": theme_state_updates,
        "watch_source_candidates": watch_source_candidates,
    }


def _fetch_events_without_hypothesis(client: Any, *, limit: int = 10) -> list[dict[str, Any]]:
    event_resp = (
        client.table("event_cards")
        .select(
            "event_id,event_title,event_summary,event_date,event_type_primary,market_scope,"
            "trigger_facts,counter_facts,primary_entities,event_tags,event_status,created_at,"
            "theme_key,theme_delta,theme_state_snapshot,delta_reason"
        )
        .eq("event_status", "active")
        .order("created_at", desc=True)
        .limit(max(limit * 4, 30))
        .execute()
    )
    events = getattr(event_resp, "data", None) or []
    if not events:
        return []
    event_ids = [str(row.get("event_id", "")).strip() for row in events if str(row.get("event_id", "")).strip()]
    hypo_resp = client.table("hypothesis_cards").select("event_id").in_("event_id", event_ids).execute()
    linked = {
        str(item.get("event_id", "")).strip()
        for item in (getattr(hypo_resp, "data", None) or [])
        if str(item.get("event_id", "")).strip()
    }
    return [row for row in events if str(row.get("event_id", "")).strip() not in linked][:limit]


def _build_fast_hypothesis_prompt(event: dict[str, Any]) -> str:
    theme_snapshot = _coerce_theme_snapshot(event.get("theme_state_snapshot"))
    theme_state = str(theme_snapshot.get("state", "unknown")).strip() or "unknown"
    theme_score = theme_snapshot.get("score")
    theme_delta = str(event.get("theme_delta", "")).strip() or "continuation"
    theme_key = str(event.get("theme_key", "")).strip() or "unclassified"
    delta_reason = str(event.get("delta_reason", "")).strip() or "未提供"
    theme_context = (
        f"theme_key={theme_key} | theme_state={theme_state} | "
        f"theme_score={theme_score} | theme_delta={theme_delta} | delta_reason={delta_reason}"
    )
    return (
        "请基于以下事件卡输出轻量交易假设。\n"
        "要求：\n"
        f"1) thesis_type 只能从 {THESIS_TYPE_CHOICES} 里选\n"
        f"2) impact_scope 只能从 {IMPACT_SCOPE_CHOICES} 里选\n"
        f"3) time_horizon 只能从 {TIME_HORIZON_CHOICES} 里选\n"
        f"4) priority_level 只能从 {PRIORITY_LEVEL_CHOICES} 里选\n"
        f"5) tradeability_level 只能从 {TRADEABILITY_LEVEL_CHOICES} 里选\n"
        f"6) 股票的 role_type 只能从 {ROLE_TYPE_CHOICES} 里选\n"
        f"7) 股票的 mapping_confidence 只能从 {MAPPING_CONFIDENCE_CHOICES} 里选\n"
        f"8) watch_tasks.task_type 只能从 {TASK_TYPE_CHOICES} 里选\n"
        f"9) watch_tasks.task_frequency 只能从 {TASK_FREQUENCY_CHOICES} 里选\n"
        f"10) watch_tasks.priority_level 只能从 {TASK_PRIORITY_CHOICES} 里选\n"
        f"11) 股票最多 {DEFAULT_MAX_STOCKS} 个，观察任务最多 {DEFAULT_MAX_TASKS} 个\n"
        f"12) 如果 thesis_type=observation_only 或 tradeability_level=observe_only，则股票最多 {OBSERVE_ONLY_MAX_STOCKS} 个，观察任务最多 {OBSERVE_ONLY_MAX_TASKS} 个，并且允许 stocks 为空\n"
        "13) 如果事件更适合观察而非交易，要明确给出 observation_only / observe_only\n"
        "14) 只有与 A 股主板/创业板/科创板公司存在明确映射关系时，才输出股票；不要用港股、美股、海外公司来充数\n"
        "15) 对海外扰动、地缘风险、商品供需类新闻，如果无法清楚落到 A 股受益/受损链条，优先 observation_only / observe_only\n"
        "16) 股票角色、筛选依据、观察任务的触发条件和停止条件都要具体，不要写空泛口号\n"
        "17) stock_code 如不确定可留空，但不要编造代码；没有明确 A 股映射时宁可不填股票\n"
        "18) 若 theme_state 为 cooling/cold 且 theme_delta 为 continuation/noise，默认应采用 observation_only / observe_only；"
        "只有存在清晰、可验证的升级证据时才可上调到 conditional_trade\n\n"
        "输出 JSON 对象，字段：\n"
        "{"
        '"thesis_type":"...",'
        '"hypothesis_title":"...",'
        '"thesis_summary":"...",'
        '"mechanism_chain":["..."],'
        '"why_this_path":"...",'
        '"why_not_other_paths":"...",'
        '"required_confirmations":["..."],'
        '"invalidating_conditions":["..."],'
        '"expected_market_behavior":["..."],'
        '"impact_scope":"...",'
        '"time_horizon":"...",'
        '"priority_level":"...",'
        '"tradeability_level":"...",'
        '"stocks":[{'
        '"stock_code":"000000",'
        '"stock_name":"...",'
        '"role_type":"...",'
        '"role_subtype":"...",'
        '"role_reason":"...",'
        '"selection_basis":"...",'
        '"exposure_type":"...",'
        '"historical_behavior":"...",'
        '"watch_metrics":["..."],'
        '"disqualifying_risks":["..."],'
        '"priority_rank":1,'
        '"mapping_confidence":"..."'
        "}],"
        '"watch_tasks":[{'
        '"task_type":"...",'
        '"task_subject":"...",'
        '"task_goal":"...",'
        '"task_frequency":"...",'
        '"task_source":"...",'
        '"trigger_condition":"...",'
        '"stop_condition":"...",'
        '"priority_level":"...",'
        '"severity_if_missed":"...",'
        '"derived_from_logic":"..."'
        "}]"
        "}\n"
        "只输出 JSON。\n\n"
        f"主题上下文：\n{theme_context}\n\n"
        f"事件卡：\n{json.dumps(event, ensure_ascii=False, indent=2)}"
    )


def build_fast_hypotheses(client: Any, *, limit: int = 10) -> dict[str, int]:
    events = _fetch_events_without_hypothesis(client, limit=limit)
    if not events:
        return {
            "pending_events": 0,
            "created_hypotheses": 0,
            "created_mappings": 0,
            "created_tasks": 0,
            "forced_observe_only": 0,
        }

    created_hypotheses = 0
    created_mappings = 0
    created_tasks = 0
    forced_observe_only = 0
    now_utc = datetime.now(timezone.utc)

    for event in events:
        theme_snapshot = _coerce_theme_snapshot(event.get("theme_state_snapshot"))
        theme_state = str(theme_snapshot.get("state", "")).strip()
        theme_delta = str(event.get("theme_delta", "")).strip() or "continuation"
        force_observe_only = _should_force_observe_only(theme_state, theme_delta)

        prompt = _build_fast_hypothesis_prompt(event)
        text = run_gpt(
            prompt,
            system=_FAST_HYPOTHESIS_SYSTEM,
            temperature=0.15,
            max_tokens=9000,
            reasoning_effort="medium",
            model=DEFAULT_GPT_MODEL,
        )
        obj = parse_json_object(text)
        if not obj:
            continue

        thesis_type = _pick_choice(obj.get("thesis_type"), THESIS_TYPE_CHOICES, "observation_only")
        tradeability_level = _pick_choice(
            obj.get("tradeability_level"), TRADEABILITY_LEVEL_CHOICES, "observe_only"
        )
        if force_observe_only:
            thesis_type = "observation_only"
            tradeability_level = "observe_only"
            forced_observe_only += 1
        is_observe_only = thesis_type == "observation_only" or tradeability_level in {"observe_only", "noise"}
        max_stock_rows = OBSERVE_ONLY_MAX_STOCKS if is_observe_only else DEFAULT_MAX_STOCKS
        max_task_rows = OBSERVE_ONLY_MAX_TASKS if is_observe_only else DEFAULT_MAX_TASKS

        hypothesis_id = str(uuid.uuid4())
        payload = {
            "hypothesis_id": hypothesis_id,
            "event_id": event["event_id"],
            "version": 1,
            "is_latest": True,
            "thesis_type": thesis_type,
            "hypothesis_title": str(obj.get("hypothesis_title", "")).strip()
            or str(event.get("event_title", "")).strip()
            or "未命名假设",
            "thesis_summary": str(obj.get("thesis_summary", "")).strip()
            or str(event.get("event_summary", "")).strip()
            or "暂无摘要",
            "mechanism_chain": _ensure_str_list(obj.get("mechanism_chain")),
            "why_this_path": str(obj.get("why_this_path", "")).strip() or "待补充",
            "why_not_other_paths": str(obj.get("why_not_other_paths", "")).strip() or None,
            "historical_analog_refs": _ensure_str_list(obj.get("historical_analog_refs")),
            "required_confirmations": _ensure_str_list(obj.get("required_confirmations")),
            "invalidating_conditions": _ensure_str_list(obj.get("invalidating_conditions")),
            "expected_market_behavior": _ensure_str_list(obj.get("expected_market_behavior")),
            "impact_scope": _pick_choice(obj.get("impact_scope"), IMPACT_SCOPE_CHOICES, "single_stock_only"),
            "time_horizon": _pick_choice(obj.get("time_horizon"), TIME_HORIZON_CHOICES, "intraday"),
            "priority_level": _pick_choice(obj.get("priority_level"), PRIORITY_LEVEL_CHOICES, "watch"),
            "tradeability_level": tradeability_level,
            "evidence_refs": {
                "event_id": event["event_id"],
                "source_refs": event.get("trigger_facts", []),
                "theme_key": event.get("theme_key"),
                "theme_state": theme_state or None,
                "theme_delta": theme_delta,
            },
            "created_by": "v2_fast_pipeline",
        }
        client.table("hypothesis_cards").insert(payload).execute()
        created_hypotheses += 1

        stock_rows = []
        for raw_stock in obj.get("stocks", []) if isinstance(obj.get("stocks"), list) else []:
            if not isinstance(raw_stock, dict):
                continue
            stock_code = str(raw_stock.get("stock_code", "")).strip()
            stock_name = str(raw_stock.get("stock_name", "")).strip()
            if not stock_name:
                continue
            if stock_code and (not stock_code.isdigit() or len(stock_code) != 6):
                stock_code = ""
            stock_rows.append(
                {
                    "mapping_id": str(uuid.uuid4()),
                    "event_id": event["event_id"],
                    "hypothesis_id": hypothesis_id,
                    "stock_code": stock_code,
                    "stock_name": stock_name,
                    "role_type": _pick_choice(raw_stock.get("role_type"), ROLE_TYPE_CHOICES, "follow_up_candidate"),
                    "role_subtype": str(raw_stock.get("role_subtype", "")).strip() or None,
                    "role_reason": str(raw_stock.get("role_reason", "")).strip() or "待补充",
                    "selection_basis": str(raw_stock.get("selection_basis", "")).strip() or "待补充",
                    "exposure_type": str(raw_stock.get("exposure_type", "")).strip() or None,
                    "historical_behavior": str(raw_stock.get("historical_behavior", "")).strip() or None,
                    "watch_metrics": _ensure_str_list(raw_stock.get("watch_metrics")),
                    "disqualifying_risks": _ensure_str_list(raw_stock.get("disqualifying_risks")),
                    "priority_rank": max(1, int(raw_stock.get("priority_rank", len(stock_rows) + 1) or 1)),
                    "mapping_confidence": _pick_choice(
                        raw_stock.get("mapping_confidence"), MAPPING_CONFIDENCE_CHOICES, "medium"
                    ),
                }
            )
        stock_rows = _dedupe_stock_rows(stock_rows, limit=max_stock_rows)
        if stock_rows:
            client.table("stock_role_mappings").insert(stock_rows).execute()
            created_mappings += len(stock_rows)

        task_rows = []
        for raw_task in obj.get("watch_tasks", []) if isinstance(obj.get("watch_tasks"), list) else []:
            if not isinstance(raw_task, dict):
                continue
            task_type = _pick_choice(raw_task.get("task_type"), TASK_TYPE_CHOICES, "")
            if not task_type:
                continue
            task_subject = str(raw_task.get("task_subject", "")).strip()
            task_goal = str(raw_task.get("task_goal", "")).strip()
            if not task_subject or not task_goal:
                continue
            task_freq = _pick_choice(raw_task.get("task_frequency"), TASK_FREQUENCY_CHOICES, "daily")
            task_rows.append(
                {
                    "task_id": str(uuid.uuid4()),
                    "event_id": event["event_id"],
                    "hypothesis_id": hypothesis_id,
                    "task_type": task_type,
                    "task_subject": task_subject,
                    "task_goal": task_goal,
                    "task_frequency": task_freq,
                    "task_source": str(raw_task.get("task_source", "")).strip() or None,
                    "trigger_condition": str(raw_task.get("trigger_condition", "")).strip() or None,
                    "stop_condition": str(raw_task.get("stop_condition", "")).strip() or None,
                    "task_status": "active",
                    "priority_level": _pick_choice(raw_task.get("priority_level"), TASK_PRIORITY_CHOICES, "medium"),
                    "severity_if_missed": str(raw_task.get("severity_if_missed", "")).strip() or None,
                    "owner_module": "v2_fast_pipeline",
                    "derived_from_logic": str(raw_task.get("derived_from_logic", "")).strip() or None,
                    "latest_snapshot": {},
                    "next_run_at": _next_run_at(task_freq, now_utc).isoformat(),
                }
            )
        task_rows = _dedupe_task_rows(task_rows, limit=max_task_rows)
        if task_rows:
            client.table("watch_tasks").upsert(task_rows, on_conflict="hypothesis_id,task_type,task_subject").execute()
            created_tasks += len(task_rows)

        lifecycle_stage = "watching" if task_rows else "mapped"
        client.table("event_cards").update({"lifecycle_stage": lifecycle_stage}).eq("event_id", event["event_id"]).execute()

    return {
        "pending_events": len(events),
        "created_hypotheses": created_hypotheses,
        "created_mappings": created_mappings,
        "created_tasks": created_tasks,
        "forced_observe_only": forced_observe_only,
    }


def run_once(
    *,
    pull_latest: bool = False,
    sync_limit: int = 500,
    sync_since_hours: int | None = 72,
    sync_min_importance: int = 1,
    candidate_limit: int = 20,
    hypothesis_limit: int = 10,
    sync_only: bool = False,
    skip_sync: bool = False,
    skip_hypothesis: bool = False,
) -> dict[str, Any]:
    load_env()
    stats: dict[str, Any] = {}
    if pull_latest:
        stats["jin10_pull"] = _pull_latest_into_jin10()
    client = get_supabase_client()
    if skip_sync:
        stats["raw_sync"] = {"submitted": 0, "inserted": 0, "updated": 0}
    else:
        stats["raw_sync"] = sync_raw_news_from_jin10(
            client,
            limit=sync_limit,
            since_hours=sync_since_hours,
            min_importance=sync_min_importance,
        )
    if sync_only:
        return stats
    stats["candidate_detect"] = detect_candidate_events(
        client,
        limit=candidate_limit,
        min_importance=sync_min_importance,
    )
    if not skip_hypothesis:
        stats["fast_hypothesis"] = build_fast_hypotheses(client, limit=hypothesis_limit)
    return stats


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="V2 Jin10 最小主链路")
    parser.add_argument("--pull-latest", action="store_true", help="先从 Jin10 抓最新快讯并同步到 jin10_news")
    parser.add_argument("--sync-limit", type=int, default=500, help="同步到 raw_news 的 jin10_news 条数上限")
    parser.add_argument("--sync-since-hours", type=int, default=72, help="仅同步最近 N 小时的 jin10_news")
    parser.add_argument("--sync-min-importance", type=int, default=1, help="仅同步/处理 importance >= N 的新闻")
    parser.add_argument("--candidate-limit", type=int, default=20, help="单轮候选事件检测的 raw_news 上限")
    parser.add_argument("--hypothesis-limit", type=int, default=10, help="单轮轻量假设生成的事件上限")
    parser.add_argument("--sync-only", action="store_true", help="只同步 raw_news，不继续做事件检测")
    parser.add_argument("--skip-sync", action="store_true", help="跳过 raw_news 同步，仅执行候选/假设阶段")
    parser.add_argument("--skip-hypothesis", action="store_true", help="做到 event_cards 为止，跳过假设与映射")
    return parser


if __name__ == "__main__":
    disable_quick_edit_mode()
    args = _build_parser().parse_args()
    result = run_once(
        pull_latest=args.pull_latest,
        sync_limit=args.sync_limit,
        sync_since_hours=args.sync_since_hours,
        sync_min_importance=args.sync_min_importance,
        candidate_limit=args.candidate_limit,
        hypothesis_limit=args.hypothesis_limit,
        sync_only=args.sync_only,
        skip_sync=args.skip_sync,
        skip_hypothesis=args.skip_hypothesis,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
