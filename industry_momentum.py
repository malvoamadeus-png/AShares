# -*- coding: utf-8 -*-
"""获取行业板块涨跌榜（日快照）并直接写入 Supabase。"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import requests

from shared.sector_storage import replace_momentum_rows


BASE_URL = "https://push2.eastmoney.com/api/qt/clist/get"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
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


def _to_origin_value(raw: object) -> float | None:
    if raw is None:
        return None
    try:
        return float(raw) / 10000.0
    except (TypeError, ValueError):
        return None


def _infer_trade_date(*rows_groups: list[dict]) -> date:
    ts_values: list[int] = []
    for rows in rows_groups:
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


def fetch_industry_rank(top_n: int = 30, ascending: bool = False) -> list[dict]:
    params = {
        "np": 1,
        "fltt": 1,
        "invt": 2,
        "fs": "m:90+t:2+f:!50",
        "fields": "f12,f14,f3,f8,f124",
        "fid": "f3",
        "pn": 1,
        "pz": top_n,
        "po": 0 if ascending else 1,
        "dect": 1,
        "ut": "fa5fd1943c7b386f172d6893dbfba10b",
        "wbp2u": "|0|0|0|web",
    }
    url = f"{BASE_URL}?{urlencode(params)}"
    resp = requests.get(url, headers=HEADERS, proxies=PROXIES, timeout=20)
    resp.raise_for_status()
    data = _parse_response(resp.text)
    return ((data.get("data") or {}).get("diff") or [])


def _build_rows(rows: list[dict], direction: str, trade_date: date) -> list[dict]:
    payloads: list[dict] = []
    for rank, item in enumerate(rows, start=1):
        code = str(item.get("f12") or "")
        name = str(item.get("f14") or "")
        if not code or not name:
            continue
        payloads.append(
            {
                "trade_date": trade_date.isoformat(),
                "direction": direction,
                "rank": rank,
                "code": code,
                "name": name,
                "change_pct": _to_origin_value(item.get("f3")),
                "turnover_pct": _to_origin_value(item.get("f8")),
            }
        )
    return payloads


def run(trade_date: date | None = None, db_path: Path | None = None, top_n: int = 30) -> dict[str, int]:
    _ = db_path
    up_rows = fetch_industry_rank(top_n=top_n, ascending=False)
    down_rows = fetch_industry_rank(top_n=top_n, ascending=True)
    target_trade_date = trade_date or _infer_trade_date(up_rows, down_rows)
    up_payloads = _build_rows(up_rows, "up", target_trade_date)
    down_payloads = _build_rows(down_rows, "down", target_trade_date)
    up = replace_momentum_rows(target_trade_date, "up", up_payloads)
    down = replace_momentum_rows(target_trade_date, "down", down_payloads)
    return {"up": up, "down": down}


if __name__ == "__main__":
    stats = run()
    print(f"已写入行业板块涨幅榜 {stats['up']} 条，跌幅榜 {stats['down']} 条到 Supabase")
