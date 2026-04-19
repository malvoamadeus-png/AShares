from __future__ import annotations

from datetime import date
from typing import Any

from .supabase_client import get_supabase_client


def _batched_upsert(table: str, rows: list[dict[str, Any]], *, conflict: str, batch_size: int = 500) -> int:
    if not rows:
        return 0
    client = get_supabase_client()
    total = 0
    for i in range(0, len(rows), batch_size):
        batch = rows[i : i + batch_size]
        client.table(table).upsert(batch, on_conflict=conflict).execute()
        total += len(batch)
    return total


def replace_sector_rankings(trade_date: date, rows: list[dict[str, Any]]) -> int:
    client = get_supabase_client()
    client.table("sector_daily_ranking").delete().eq("trade_date", trade_date.isoformat()).execute()
    return _batched_upsert("sector_daily_ranking", rows, conflict="trade_date,rank")


def replace_sector_stocks(trade_date: date, rows: list[dict[str, Any]]) -> int:
    client = get_supabase_client()
    client.table("sector_stock_daily").delete().eq("trade_date", trade_date.isoformat()).execute()
    return _batched_upsert("sector_stock_daily", rows, conflict="trade_date,sector_code,stock_code")


def replace_momentum_rows(trade_date: date, direction: str, rows: list[dict[str, Any]]) -> int:
    client = get_supabase_client()
    client.table("industry_sector_momentum_daily").delete().eq("trade_date", trade_date.isoformat()).eq(
        "direction", direction
    ).execute()
    return _batched_upsert(
        "industry_sector_momentum_daily",
        rows,
        conflict="trade_date,direction,rank",
    )


def fetch_sector_rows(trade_date: date) -> list[dict[str, Any]]:
    client = get_supabase_client()
    resp = (
        client.table("sector_daily_ranking")
        .select("rank,code,name,change_pct,turnover_pct")
        .eq("trade_date", trade_date.isoformat())
        .order("rank", desc=False)
        .range(0, 199)
        .execute()
    )
    return getattr(resp, "data", None) or []


def fetch_sector_stocks_for_date(trade_date: date) -> list[dict[str, Any]]:
    client = get_supabase_client()
    resp = (
        client.table("sector_stock_daily")
        .select("sector_code,sector_name,stock_code,stock_name,stock_change_f3")
        .eq("trade_date", trade_date.isoformat())
        .order("sector_code", desc=False)
        .order("stock_change_f3", desc=True)
        .range(0, 1999)
        .execute()
    )
    return getattr(resp, "data", None) or []


def fetch_existing_sector_research(trade_date: date) -> dict[str, dict[str, Any]]:
    client = get_supabase_client()
    resp = (
        client.table("sector_research_daily")
        .select("sector_code,model_name")
        .eq("trade_date", trade_date.isoformat())
        .range(0, 199)
        .execute()
    )
    rows = getattr(resp, "data", None) or []
    return {
        str(row.get("sector_code", "")).strip(): row
        for row in rows
        if str(row.get("sector_code", "")).strip()
    }


def upsert_sector_research_result(
    trade_date: date,
    sector_code: str,
    sector_name: str,
    result: dict[str, str],
    model_name: str,
    raw_json: str,
) -> None:
    client = get_supabase_client()
    client.table("sector_research_daily").upsert(
        {
            "trade_date": trade_date.isoformat(),
            "sector_code": sector_code,
            "sector_name": sector_name,
            "model_name": model_name,
            "classification_check": result["classification_check"],
            "today_reason": result["today_reason"],
            "historical_cases": result["historical_cases"],
            "sustainability_judgement": result["sustainability_judgement"],
            "future_triggers": result["future_triggers"],
            "upstream_downstream_rotation": result["upstream_downstream_rotation"],
            "raw_json": raw_json,
        },
        on_conflict="trade_date,sector_code",
    ).execute()


def insert_sector_research_meta(
    trade_date: date,
    sector_code: str,
    request_id: str | None,
    latency_ms: int | None,
    input_tokens: int | None,
    output_tokens: int | None,
    status: str,
    error_message: str | None,
) -> None:
    client = get_supabase_client()
    client.table("sector_research_meta").insert(
        {
            "trade_date": trade_date.isoformat(),
            "sector_code": sector_code,
            "request_id": request_id,
            "latency_ms": latency_ms,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "status": status,
            "error_message": error_message,
        }
    ).execute()


def get_latest_sector_trade_date() -> date | None:
    client = get_supabase_client()
    resp = (
        client.table("sector_daily_ranking")
        .select("trade_date")
        .order("trade_date", desc=True)
        .limit(1)
        .maybeSingle()
        .execute()
    )
    row = getattr(resp, "data", None)
    if not row or not row.get("trade_date"):
        return None
    return date.fromisoformat(str(row["trade_date"]))
