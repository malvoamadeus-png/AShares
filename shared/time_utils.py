from __future__ import annotations

from datetime import date, datetime, timedelta, timezone


CN_TZ = timezone(timedelta(hours=8))


def china_now() -> datetime:
    return datetime.now(CN_TZ)


def to_iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat()


def is_trade_date(d: date) -> bool:
    return d.weekday() < 5

