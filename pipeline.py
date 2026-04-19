# -*- coding: utf-8 -*-
"""每日板块调研流水线：行业动量 -> 板块排名 -> AI 调研。"""

from __future__ import annotations

import argparse
import time
from datetime import date, datetime
from pathlib import Path

from shared.sector_storage import get_latest_sector_trade_date


DEFAULT_DB_PATH = Path(__file__).resolve().parent / "sector_ranking.db"


def _parse_trade_date(raw: str | None) -> date | None:
    if not raw:
        return None
    return datetime.strptime(raw, "%Y-%m-%d").date()


def main() -> None:
    parser = argparse.ArgumentParser(description="每日板块调研流水线")
    parser.add_argument("--date", dest="trade_date", default=None, help="交易日 YYYY-MM-DD，默认自动识别")
    parser.add_argument(
        "--db-path",
        default=str(DEFAULT_DB_PATH),
        help="兼容旧参数，正式链路已不再使用 SQLite",
    )
    parser.add_argument("--limit", type=int, default=None, help="调研板块数量限制")
    parser.add_argument("--model", choices=["gemini", "doubao", "gpt"], default="gpt")
    parser.add_argument("--skip-existing", action="store_true", help="跳过已有调研的板块")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--strict-classification", action="store_true")
    parser.add_argument("--skip-momentum", action="store_true", help="跳过行业动量采集")
    parser.add_argument("--skip-ranking", action="store_true", help="跳过板块排名采集")
    parser.add_argument("--skip-research", action="store_true", help="跳过 AI 调研")
    args = parser.parse_args()

    _ = Path(args.db_path)
    requested_trade_date = _parse_trade_date(args.trade_date)
    resolved_trade_date = requested_trade_date
    t0 = time.time()

    if not args.skip_momentum:
        print("=" * 50)
        print("[1/3] 行业板块动量采集")
        print("=" * 50)
        from industry_momentum import run as run_momentum

        stats = run_momentum(trade_date=resolved_trade_date)
        print(f"  涨幅榜 {stats['up']} 条，跌幅榜 {stats['down']} 条")
    else:
        print("[1/3] 跳过行业动量")

    if not args.skip_ranking:
        print("=" * 50)
        print("[2/3] 概念板块排名 + 成分股采集")
        print("=" * 50)
        from sector_ranking import run as run_ranking

        n = run_ranking(trade_date=resolved_trade_date)
        print(f"  写入 {n} 个板块及成分股")
        if resolved_trade_date is None:
            resolved_trade_date = get_latest_sector_trade_date()
    else:
        print("[2/3] 跳过板块排名")
        if resolved_trade_date is None:
            resolved_trade_date = get_latest_sector_trade_date()

    if not args.skip_research:
        print("=" * 50)
        print(f"[3/3] AI 板块调研 (model={args.model})")
        print("=" * 50)
        from sector_research import run_research

        stats = run_research(
            trade_date=resolved_trade_date,
            limit=args.limit,
            db_path=None,
            dry_run=args.dry_run,
            skip_existing=args.skip_existing,
            model=args.model,
            strict_classification=args.strict_classification,
        )
        print(f"  total={stats['total']}, success={stats['success']}, failed={stats['failed']}")
    else:
        print("[3/3] 跳过 AI 调研")

    elapsed = time.time() - t0
    print("=" * 50)
    print(f"流水线完成，耗时 {elapsed:.0f}s")


if __name__ == "__main__":
    main()
