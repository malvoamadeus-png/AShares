# -*- coding: utf-8 -*-
"""V2 Watch 任务执行器：固定时点执行并回流主流程。"""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from shared.json_utils import parse_json_object
from shared.llm import run_gemini_search, run_gpt
from shared.settings import DEFAULT_GPT_MODEL, load_env
from shared.supabase_client import get_supabase_client
from shared.time_utils import CN_TZ
from windows_console import disable_quick_edit_mode


RUN_STATUS_CHOICES = {"success", "partial", "failed", "skipped"}
TASK_PRIORITY_CHOICES = {"low", "medium", "high", "critical"}

_WATCH_JUDGE_SYSTEM = (
    "你是A股事件驱动系统的Watch任务判定器。"
    "你只做结构化判定，不写空话。"
    "核心目标是判断是否出现了可回流主流程的新证据，而不是机械复述新闻。"
)


def _sha1_text(*parts: Any) -> str:
    text = "||".join(str(x or "") for x in parts)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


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


def _to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _next_fixed_run_at(now_utc: datetime) -> datetime:
    cn_now = now_utc.astimezone(CN_TZ)
    cn_today = cn_now.date()
    run_08 = datetime(cn_today.year, cn_today.month, cn_today.day, 8, 0, 0, tzinfo=CN_TZ)
    run_22 = datetime(cn_today.year, cn_today.month, cn_today.day, 22, 0, 0, tzinfo=CN_TZ)
    if cn_now < run_08:
        next_cn = run_08
    elif cn_now < run_22:
        next_cn = run_22
    else:
        next_day = cn_today + timedelta(days=1)
        next_cn = datetime(next_day.year, next_day.month, next_day.day, 8, 0, 0, tzinfo=CN_TZ)
    return next_cn.astimezone(timezone.utc)


def _importance_from_task_priority(priority_level: str) -> int:
    p = str(priority_level or "").strip().lower()
    return 1 if p in {"high", "critical"} else 0


def _make_watch_source_message_id(task_id: str, run_started_at: datetime) -> str:
    return f"watch:{task_id}:{_to_iso(run_started_at)}"


def _build_watch_search_query(task: dict[str, Any], event: dict[str, Any], hypothesis: dict[str, Any]) -> str:
    event_title = str(event.get("event_title", "")).strip()
    event_summary = str(event.get("event_summary", "")).strip()
    hypothesis_title = str(hypothesis.get("hypothesis_title", "")).strip()
    hypothesis_summary = str(hypothesis.get("thesis_summary", "")).strip()
    return (
        "请搜索以下A股事件跟踪任务相关的最新事实信息：\n"
        f"- 任务类型: {task.get('task_type')}\n"
        f"- 任务主题: {task.get('task_subject')}\n"
        f"- 任务目标: {task.get('task_goal')}\n"
        f"- 触发条件: {task.get('trigger_condition')}\n"
        f"- 停止条件: {task.get('stop_condition')}\n"
        f"- 关联事件: {event_title}\n"
        f"- 事件摘要: {event_summary}\n"
        f"- 关联假设: {hypothesis_title}\n"
        f"- 假设摘要: {hypothesis_summary}\n"
        "只需事实，不要主观评论。"
    )


def _build_watch_judge_prompt(
    task: dict[str, Any],
    event: dict[str, Any],
    hypothesis: dict[str, Any],
    search_text: str,
) -> str:
    return (
        "请根据以下任务定义与联网检索结果，判断是否触发主流程回流。\n"
        "输出 JSON 对象，字段如下：\n"
        "{"
        '"triggered_update": true/false,'
        '"signal_summary":"...",'
        '"key_facts":["..."],'
        '"confidence":0.0,'
        '"next_check_hint":"...",'
        '"run_status":"success/partial/skipped",'
        '"diff_summary":"..."'
        "}\n"
        "要求：\n"
        "1) 仅当出现新的、可验证、与任务目标直接相关的证据时，triggered_update=true\n"
        "2) confidence 范围 [0,1]\n"
        "3) run_status 只能是 success/partial/skipped\n"
        "4) key_facts 必须具体，可引用时间、主体、数值、官方动作\n"
        "5) 若信息不足，用 partial 或 skipped，不要硬触发\n\n"
        f"任务定义：\n{json.dumps(task, ensure_ascii=False, indent=2)}\n\n"
        f"关联事件：\n{json.dumps(event, ensure_ascii=False, indent=2)}\n\n"
        f"关联假设：\n{json.dumps(hypothesis, ensure_ascii=False, indent=2)}\n\n"
        f"联网检索结果：\n{search_text[:12000]}\n"
    )


def _normalize_run_status(raw: Any, *, fallback: str) -> str:
    val = str(raw or "").strip().lower()
    if val in RUN_STATUS_CHOICES:
        return val
    return fallback


def _clamp_confidence(raw: Any) -> float:
    try:
        val = float(raw)
    except Exception:
        return 0.0
    if val < 0:
        return 0.0
    if val > 1:
        return 1.0
    return val


def _search_text_usable(search_text: str) -> bool:
    text = str(search_text or "").strip()
    if not text:
        return False
    markers = ("跳过联网搜索", "搜索失败", "未配置", "SDK 未安装")
    return not any(marker in text for marker in markers)


def _fetch_active_watch_tasks(client: Any) -> list[dict[str, Any]]:
    # Supabase/PostgREST 可能有默认返回条数上限，需分页拉取全部 active 任务。
    page_size = 200
    rows: list[dict[str, Any]] = []
    offset = 0
    while True:
        resp = (
            client.table("watch_tasks")
            .select(
                "task_id,event_id,hypothesis_id,task_type,task_subject,task_goal,task_source,"
                "trigger_condition,stop_condition,task_status,priority_level,task_frequency,"
                "latest_snapshot,last_checked_at,next_run_at"
            )
            .eq("task_status", "active")
            .order("created_at", desc=False)
            .range(offset, offset + page_size - 1)
            .execute()
        )
        batch = getattr(resp, "data", None) or []
        if not batch:
            break
        rows.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size
    priority_weight = {"critical": 4, "high": 3, "medium": 2, "low": 1}
    rows.sort(key=lambda row: priority_weight.get(str(row.get("priority_level", "")).strip().lower(), 0), reverse=True)
    return rows


def _build_lookup_map(client: Any, *, tasks: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    event_ids = sorted({str(t.get("event_id", "")).strip() for t in tasks if str(t.get("event_id", "")).strip()})
    hypo_ids = sorted({str(t.get("hypothesis_id", "")).strip() for t in tasks if str(t.get("hypothesis_id", "")).strip()})

    event_map: dict[str, dict[str, Any]] = {}
    hypo_map: dict[str, dict[str, Any]] = {}

    if event_ids:
        event_resp = (
            client.table("event_cards")
            .select("event_id,event_title,event_summary,event_status,theme_key,theme_delta,theme_state_snapshot")
            .in_("event_id", event_ids)
            .execute()
        )
        for row in getattr(event_resp, "data", None) or []:
            key = str(row.get("event_id", "")).strip()
            if key:
                event_map[key] = row

    if hypo_ids:
        hypo_resp = (
            client.table("hypothesis_cards")
            .select("hypothesis_id,hypothesis_title,thesis_summary,thesis_type,tradeability_level")
            .in_("hypothesis_id", hypo_ids)
            .execute()
        )
        for row in getattr(hypo_resp, "data", None) or []:
            key = str(row.get("hypothesis_id", "")).strip()
            if key:
                hypo_map[key] = row

    return event_map, hypo_map


def _upsert_watch_raw_signal(
    client: Any,
    *,
    task: dict[str, Any],
    run_started_at: datetime,
    run_finished_at: datetime,
    signal_summary: str,
    key_facts: list[str],
    confidence: float,
) -> None:
    task_id = str(task.get("task_id", "")).strip()
    if not task_id:
        return
    source_message_id = _make_watch_source_message_id(task_id, run_started_at)
    task_subject = str(task.get("task_subject", "")).strip() or "watch_signal"
    priority_level = str(task.get("priority_level", "")).strip().lower()
    title = f"[Watch触发] {task_subject}"
    content_lines = [signal_summary] + [f"- {x}" for x in key_facts[:6]]
    content = "\n".join([x for x in content_lines if x]).strip() or task_subject
    payload = {
        "source": "watch_task",
        "source_message_id": source_message_id,
        "source_type": "market_data",
        "published_at": _to_iso(run_finished_at),
        "title": title,
        "content": content,
        "url": None,
        "language": "zh",
        "region": "CN",
        "importance_hint": _importance_from_task_priority(priority_level),
        "dedupe_hash": _sha1_text("watch_task", source_message_id, title, content),
        "entities_raw": [],
        "raw_payload": {
            "origin": "watch_runner",
            "task_id": task_id,
            "event_id": task.get("event_id"),
            "hypothesis_id": task.get("hypothesis_id"),
            "task_type": task.get("task_type"),
            "task_subject": task_subject,
            "priority_level": priority_level if priority_level in TASK_PRIORITY_CHOICES else "medium",
            "signal_summary": signal_summary,
            "key_facts": key_facts,
            "confidence": confidence,
            "run_started_at": _to_iso(run_started_at),
            "run_finished_at": _to_iso(run_finished_at),
        },
    }
    client.table("raw_news").upsert(payload, on_conflict="source,source_message_id").execute()


def run_once(*, task_limit: int | None = None) -> dict[str, int]:
    load_env()
    client = get_supabase_client()
    tasks = _fetch_active_watch_tasks(client)
    if task_limit is not None and task_limit > 0:
        tasks = tasks[:task_limit]
    if not tasks:
        return {
            "active_tasks": 0,
            "runs_success": 0,
            "runs_partial": 0,
            "runs_failed": 0,
            "runs_skipped": 0,
            "triggered_updates": 0,
            "raw_signals_written": 0,
        }

    event_map, hypo_map = _build_lookup_map(client, tasks=tasks)

    runs_success = 0
    runs_partial = 0
    runs_failed = 0
    runs_skipped = 0
    triggered_updates = 0
    raw_signals_written = 0

    for task in tasks:
        task_id = str(task.get("task_id", "")).strip()
        run_started_at = datetime.now(timezone.utc)
        try:
            event = event_map.get(str(task.get("event_id", "")).strip(), {})
            hypothesis = hypo_map.get(str(task.get("hypothesis_id", "")).strip(), {})

            search_query = _build_watch_search_query(task, event, hypothesis)
            search_text = run_gemini_search(search_query)
            search_usable = _search_text_usable(search_text)

            fallback_status = "success" if search_usable else "failed"
            triggered_update = False
            signal_summary = "本次未发现可触发主流程的新增证据。"
            key_facts: list[str] = []
            confidence = 0.0
            next_check_hint = "按固定时点继续观察。"
            diff_summary = "无新增触发信号。"
            run_status = fallback_status

            if search_usable:
                prompt = _build_watch_judge_prompt(task, event, hypothesis, search_text)
                judge_text = run_gpt(
                    prompt,
                    system=_WATCH_JUDGE_SYSTEM,
                    temperature=0.1,
                    max_tokens=4000,
                    reasoning_effort="medium",
                    model=DEFAULT_GPT_MODEL,
                )
                obj = parse_json_object(judge_text)
                if obj:
                    triggered_update = bool(obj.get("triggered_update", False))
                    signal_summary = str(obj.get("signal_summary", "")).strip() or signal_summary
                    key_facts = _ensure_str_list(obj.get("key_facts"))
                    confidence = _clamp_confidence(obj.get("confidence", 0.0))
                    next_check_hint = str(obj.get("next_check_hint", "")).strip() or next_check_hint
                    diff_summary = str(obj.get("diff_summary", "")).strip() or diff_summary
                    run_status = _normalize_run_status(obj.get("run_status"), fallback=fallback_status)
                else:
                    run_status = "partial"
                    diff_summary = "判定输出非结构化，降级为 partial。"
            else:
                diff_summary = "联网检索不可用，本轮未进行有效判定。"

            run_finished_at = datetime.now(timezone.utc)
            snapshot = {
                "task_id": task_id,
                "task_type": task.get("task_type"),
                "task_subject": task.get("task_subject"),
                "event_id": task.get("event_id"),
                "hypothesis_id": task.get("hypothesis_id"),
                "triggered_update": triggered_update,
                "signal_summary": signal_summary,
                "key_facts": key_facts,
                "confidence": confidence,
                "next_check_hint": next_check_hint,
                "search_excerpt": str(search_text or "")[:4000],
            }

            client.table("watch_task_runs").insert(
                {
                    "task_id": task_id,
                    "run_started_at": _to_iso(run_started_at),
                    "run_finished_at": _to_iso(run_finished_at),
                    "run_status": run_status if run_status in RUN_STATUS_CHOICES else "failed",
                    "snapshot": snapshot,
                    "diff_summary": diff_summary,
                    "triggered_update": triggered_update,
                    "created_event_id": None,
                }
            ).execute()

            next_run_at = _next_fixed_run_at(run_finished_at)
            client.table("watch_tasks").update(
                {
                    "last_checked_at": _to_iso(run_finished_at),
                    "latest_snapshot": snapshot,
                    "next_run_at": _to_iso(next_run_at),
                }
            ).eq("task_id", task_id).execute()

            if triggered_update:
                _upsert_watch_raw_signal(
                    client,
                    task=task,
                    run_started_at=run_started_at,
                    run_finished_at=run_finished_at,
                    signal_summary=signal_summary,
                    key_facts=key_facts,
                    confidence=confidence,
                )
                triggered_updates += 1
                raw_signals_written += 1

            if run_status == "success":
                runs_success += 1
            elif run_status == "partial":
                runs_partial += 1
            elif run_status == "skipped":
                runs_skipped += 1
            else:
                runs_failed += 1
        except Exception as exc:
            run_finished_at = datetime.now(timezone.utc)
            snapshot = {
                "task_id": task_id,
                "triggered_update": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
            client.table("watch_task_runs").insert(
                {
                    "task_id": task_id,
                    "run_started_at": _to_iso(run_started_at),
                    "run_finished_at": _to_iso(run_finished_at),
                    "run_status": "failed",
                    "snapshot": snapshot,
                    "diff_summary": "任务执行异常，已记录错误。",
                    "triggered_update": False,
                    "created_event_id": None,
                }
            ).execute()
            next_run_at = _next_fixed_run_at(run_finished_at)
            client.table("watch_tasks").update(
                {
                    "last_checked_at": _to_iso(run_finished_at),
                    "latest_snapshot": snapshot,
                    "next_run_at": _to_iso(next_run_at),
                }
            ).eq("task_id", task_id).execute()
            runs_failed += 1

    return {
        "active_tasks": len(tasks),
        "runs_success": runs_success,
        "runs_partial": runs_partial,
        "runs_failed": runs_failed,
        "runs_skipped": runs_skipped,
        "triggered_updates": triggered_updates,
        "raw_signals_written": raw_signals_written,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="V2 WatchRunner")
    parser.add_argument("--run-once", action="store_true", help="执行一轮 watch 任务")
    parser.add_argument("--task-limit", type=int, default=0, help="本轮最多执行任务数（0=不限制）")
    return parser


if __name__ == "__main__":
    disable_quick_edit_mode()
    args = _build_parser().parse_args()
    # 默认为 run-once；提供参数是为了调度命令语义更明确。
    result = run_once(task_limit=args.task_limit if args.task_limit > 0 else None)
    print(json.dumps(result, ensure_ascii=False, indent=2))
