# -*- coding: utf-8 -*-
"""将 SQLite 中的五要素历史数据一次性导入到 Supabase。"""

from __future__ import annotations

import argparse
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any

from shared.settings import load_env
from shared.supabase_client import get_supabase_client


DEFAULT_DB_PATH = Path(__file__).resolve().parent / "sector_ranking.db"
TABLE_CONFIG = {
    "sector_daily_ranking": {
        "columns": ["trade_date", "rank", "code", "name", "change_pct", "turnover_pct"],
        "conflict": "trade_date,rank",
    },
    "sector_stock_daily": {
        "columns": [
            "trade_date",
            "sector_code",
            "sector_name",
            "stock_code",
            "stock_name",
            "stock_change_f3",
        ],
        "conflict": "trade_date,sector_code,stock_code",
    },
    "sector_research_daily": {
        "columns": [
            "trade_date",
            "sector_code",
            "sector_name",
            "model_name",
            "classification_check",
            "today_reason",
            "historical_cases",
            "sustainability_judgement",
            "future_triggers",
            "upstream_downstream_rotation",
            "raw_json",
            "created_at",
        ],
        "conflict": "trade_date,sector_code",
    },
    "sector_research_meta": {
        "columns": [
            "trade_date",
            "sector_code",
            "request_id",
            "latency_ms",
            "input_tokens",
            "output_tokens",
            "status",
            "error_message",
            "created_at",
        ],
        "conflict": "",
    },
    "industry_sector_momentum_daily": {
        "columns": [
            "trade_date",
            "direction",
            "rank",
            "code",
            "name",
            "change_pct",
            "turnover_pct",
        ],
        "conflict": "trade_date,direction,rank",
    },
}


def _parse_trade_date(raw: str | None) -> date | None:
    if not raw:
        return None
    return datetime.strptime(raw, "%Y-%m-%d").date()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.OperationalError:
        return set()
    return {str(row[1]) for row in rows if row and len(row) > 1}


def _resolve_existing_columns(conn: sqlite3.Connection, table: str, requested_columns: list[str]) -> list[str]:
    existing = _table_columns(conn, table)
    if not existing:
        return []
    return [column for column in requested_columns if column in existing]


def _sqlite_rows(conn: sqlite3.Connection, table: str, columns: list[str], trade_date: date | None) -> list[dict]:
    resolved_columns = _resolve_existing_columns(conn, table, columns)
    if not resolved_columns:
        return []
    cols = ", ".join(resolved_columns)
    if trade_date is None:
        sql = f"SELECT {cols} FROM {table}"
        params: tuple[Any, ...] = ()
    else:
        sql = f"SELECT {cols} FROM {table} WHERE trade_date = ?"
        params = (trade_date.isoformat(),)
    try:
        cur = conn.execute(sql, params)
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return []
        raise
    values = cur.fetchall()
    return [dict(zip(resolved_columns, row)) for row in values]


def _upsert_batches(
    supabase_client: Any,
    table: str,
    rows: list[dict],
    *,
    conflict: str,
    batch_size: int = 500,
) -> int:
    if not rows:
        return 0
    total = 0
    for i in range(0, len(rows), batch_size):
        batch = rows[i : i + batch_size]
        if conflict:
            supabase_client.table(table).upsert(batch, on_conflict=conflict).execute()
        else:
            supabase_client.table(table).insert(batch).execute()
        total += len(batch)
    return total


def sync_to_supabase(
    trade_date: date | None = None,
    db_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, int]:
    load_env()
    db_path = db_path or DEFAULT_DB_PATH
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        stats: dict[str, int] = {}
        table_rows: dict[str, list[dict]] = {}
        for table_name, cfg in TABLE_CONFIG.items():
            rows = _sqlite_rows(conn, table_name, cfg["columns"], trade_date)
            table_rows[table_name] = rows
            stats[f"{table_name}_rows"] = len(rows)

        if dry_run:
            return stats

        client = get_supabase_client()
        for table_name, cfg in TABLE_CONFIG.items():
            synced = _upsert_batches(
                supabase_client=client,
                table=table_name,
                rows=table_rows[table_name],
                conflict=cfg["conflict"],
            )
            stats[f"{table_name}_synced"] = synced
        return stats
    finally:
        conn.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="将 SQLite 五要素历史数据导入到 Supabase")
    parser.add_argument("--date", default=None, help="只导入指定交易日，格式 YYYY-MM-DD；默认导入全部")
    parser.add_argument("--db-path", default=str(DEFAULT_DB_PATH), help="SQLite 文件路径")
    parser.add_argument("--dry-run", action="store_true", help="仅读取统计，不实际写入 Supabase")
    return parser


if __name__ == "__main__":
    args = _build_parser().parse_args()
    target_date = _parse_trade_date(args.date)
    result = sync_to_supabase(
        trade_date=target_date,
        db_path=Path(args.db_path),
        dry_run=args.dry_run,
    )
    date_text = target_date.isoformat() if target_date else "ALL"
    print(f"导入范围: {date_text}")
    for key, value in result.items():
        print(f"{key}: {value}")
