# -*- coding: utf-8 -*-
"""
获取每日涨幅前 20 的概念板块，并直接写入 Supabase。
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import requests

from shared.sector_storage import get_latest_sector_trade_date, replace_sector_rankings, replace_sector_stocks


BASE_URL = "https://push2.eastmoney.com/api/qt/clist/get"
PARAMS = {
    "np": 1,
    "fltt": 1,
    "invt": 2,
    "fs": "m:90+t:3",
    "fields": "f12,f13,f14,f3,f152,f8,f124",
    "fid": "f3",
    "pn": 1,
    "pz": 20,
    "po": 1,
    "ut": "fa5fd1943c7b386f172d6893dbfba10b",
    "dect": 1,
    "wbp2u": "|0|0|0|web",
}
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": "https://quote.eastmoney.com/",
}
PROXIES = {"http": None, "https": None}
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "sector_ranking.db"


def _parse_response(text: str) -> dict:
    text = text.strip()
    match = re.match(r"^[^(]+\((.*)\)\s*$", text, re.DOTALL)
    if match:
        return json.loads(match.group(1))
    return json.loads(text)


def fetch_top20_sectors() -> list[dict]:
    url = f"{BASE_URL}?{urlencode(PARAMS)}"
    resp = requests.get(url, headers=HEADERS, proxies=PROXIES, timeout=15)
    resp.raise_for_status()
    data = _parse_response(resp.text)
    return ((data.get("data") or {}).get("diff") or [])


def _to_origin_value(raw: object) -> float | None:
    if raw is None:
        return None
    try:
        return float(raw) / 10000.0
    except (TypeError, ValueError):
        return None


def _infer_trade_date(rows: list[dict]) -> date:
    ts_values: list[int] = []
    for item in rows:
        raw = item.get("f124")
        try:
            if raw is not None:
                ts_values.append(int(raw))
        except (TypeError, ValueError):
            continue
    if not ts_values:
        return date.today()
    latest_ts = max(ts_values)
    sh_tz = timezone(timedelta(hours=8))
    return datetime.fromtimestamp(latest_ts, tz=sh_tz).date()


def fetch_sector_stocks(sector_code: str, page_size: int = 50) -> list[dict]:
    params = {
        "fid": "f3",
        "po": 1,
        "pz": page_size,
        "pn": 1,
        "np": 1,
        "fltt": 2,
        "invt": 2,
        "ut": "8dec03ba335b81bf4ebdf7b29ec27d15",
        "fs": f"b:{sector_code}",
        "fields": "f12,f14,f3,f1,f13",
    }
    url = f"{BASE_URL}?{urlencode(params)}"
    resp = requests.get(url, headers=HEADERS, proxies=PROXIES, timeout=15)
    resp.raise_for_status()
    data = _parse_response(resp.text)
    return ((data.get("data") or {}).get("diff") or [])


def _build_ranking_rows(rows: list[dict], trade_date: date) -> list[dict]:
    payloads: list[dict] = []
    for rank, item in enumerate(rows, start=1):
        payloads.append(
            {
                "trade_date": trade_date.isoformat(),
                "rank": rank,
                "code": str(item.get("f12") or ""),
                "name": str(item.get("f14") or ""),
                "change_pct": _to_origin_value(item.get("f3")),
                "turnover_pct": _to_origin_value(item.get("f8")),
            }
        )
    return [row for row in payloads if row["code"] and row["name"]]


def _build_stock_rows(rows: list[dict], trade_date: date) -> list[dict]:
    payloads: list[dict] = []
    for item in rows:
        sector_code = str(item.get("f12") or "")
        sector_name = str(item.get("f14") or "")
        if not sector_code or not sector_name:
            continue
        stock_rows = fetch_sector_stocks(sector_code, page_size=50)
        for stock_item in stock_rows:
            stock_code = str(stock_item.get("f12") or "")
            stock_name = str(stock_item.get("f14") or "")
            raw_f3 = stock_item.get("f3")
            try:
                stock_change_f3 = float(raw_f3) if raw_f3 is not None else None
            except (TypeError, ValueError):
                stock_change_f3 = None
            if not stock_code or not stock_name:
                continue
            payloads.append(
                {
                    "trade_date": trade_date.isoformat(),
                    "sector_code": sector_code,
                    "sector_name": sector_name,
                    "stock_code": stock_code,
                    "stock_name": stock_name,
                    "stock_change_f3": stock_change_f3,
                }
            )
    return payloads


def run(trade_date: date | None = None, db_path: Path | None = None) -> int:
    _ = db_path
    rows = fetch_top20_sectors()
    if not rows:
        return 0
    target_trade_date = trade_date or _infer_trade_date(rows)
    ranking_rows = _build_ranking_rows(rows, target_trade_date)
    stock_rows = _build_stock_rows(rows, target_trade_date)
    replace_sector_rankings(target_trade_date, ranking_rows)
    replace_sector_stocks(target_trade_date, stock_rows)
    return len(ranking_rows)


def _parse_trade_date(raw: str | None) -> date | None:
    if not raw:
        return None
    return datetime.strptime(raw, "%Y-%m-%d").date()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="获取每日涨幅前 20 概念板块并写入 Supabase")
    parser.add_argument(
        "--trade-date",
        default=None,
        help="手动指定入库交易日，格式 YYYY-MM-DD；不填则按接口 f124 自动识别",
    )
    parser.add_argument(
        "--db-path",
        default=str(DEFAULT_DB_PATH),
        help="兼容旧参数，正式链路已不再使用 SQLite",
    )
    args = parser.parse_args()
    td = _parse_trade_date(args.trade_date)
    n = run(trade_date=td, db_path=Path(args.db_path))
    actual_date = td or get_latest_sector_trade_date()
    actual_text = actual_date.isoformat() if actual_date else "unknown"
    print(f"已写入 {actual_text} 涨幅前 {n} 条板块数据到 Supabase")
