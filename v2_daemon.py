# -*- coding: utf-8 -*-
"""Long-running scheduler for V2 (triple-lane cadence).

Cadence:
1) Fetch lane: pull Jin10 + sync raw every 1 minute (default).
2) Analysis lane: candidate/hypothesis generation every 15 minutes (default).
3) Watch lane: fixed CN slots 08:00 and 22:00; triggers an immediate analysis run.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from shared.time_utils import CN_TZ
from v2_jin10_pipeline import run_once as run_pipeline_once
from v2_watch_runner import run_once as run_watch_once
from windows_console import disable_quick_edit_mode


WATCH_SLOT_HOURS = (8, 22)


def _now_cn() -> datetime:
    return datetime.now(CN_TZ)


def _slot_start(cn_now: datetime, hour: int) -> datetime:
    return cn_now.replace(hour=hour, minute=0, second=0, microsecond=0)


def _current_watch_slot(cn_now: datetime, window_minutes: int) -> tuple[int, datetime] | None:
    safe_window = max(1, int(window_minutes))
    for hour in WATCH_SLOT_HOURS:
        start = _slot_start(cn_now, hour)
        end = start + timedelta(minutes=safe_window)
        if start <= cn_now < end:
            return hour, start
    return None


def _next_watch_slot_time(cn_now: datetime) -> datetime:
    for hour in WATCH_SLOT_HOURS:
        candidate = _slot_start(cn_now, hour)
        if candidate > cn_now:
            return candidate
    next_day = (cn_now + timedelta(days=1)).date()
    return datetime(next_day.year, next_day.month, next_day.day, WATCH_SLOT_HOURS[0], 0, 0, tzinfo=CN_TZ)


def _watch_slot_key(slot_start: datetime, slot_hour: int) -> str:
    return f"{slot_start.strftime('%Y-%m-%d')}@{slot_hour:02d}:00"


def _bucket_start(cn_now: datetime, interval_minutes: int) -> datetime:
    safe_interval = max(1, int(interval_minutes))
    day_start = cn_now.replace(hour=0, minute=0, second=0, microsecond=0)
    minutes_from_day_start = int((cn_now - day_start).total_seconds() // 60)
    bucket_minutes = (minutes_from_day_start // safe_interval) * safe_interval
    return day_start + timedelta(minutes=bucket_minutes)


def _bucket_key(bucket_start: datetime) -> str:
    return bucket_start.strftime("%Y-%m-%d %H:%M")


def _current_bucket(cn_now: datetime, interval_minutes: int, window_minutes: int) -> datetime | None:
    start = _bucket_start(cn_now, interval_minutes)
    end = start + timedelta(minutes=max(1, int(window_minutes)))
    if start <= cn_now < end:
        return start
    return None


def _next_bucket_time(cn_now: datetime, interval_minutes: int) -> datetime:
    return _bucket_start(cn_now, interval_minutes) + timedelta(minutes=max(1, int(interval_minutes)))


def _load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            return {}
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _migrate_legacy_state(state: dict[str, Any]) -> dict[str, Any]:
    legacy_map = {
        "last_success_slot_key": "watch_last_success_key",
        "last_attempt_slot_key": "watch_last_attempt_key",
        "last_attempt_epoch": "watch_last_attempt_epoch",
        "last_error": "watch_last_error",
        "last_error_at": "watch_last_error_at",
        "last_success_at": "watch_last_success_at",
        "pipeline_last_success_key": "analysis_last_success_key",
        "pipeline_last_attempt_key": "analysis_last_attempt_key",
        "pipeline_last_attempt_epoch": "analysis_last_attempt_epoch",
        "pipeline_last_error": "analysis_last_error",
        "pipeline_last_error_at": "analysis_last_error_at",
        "pipeline_last_success_at": "analysis_last_success_at",
    }
    for old_key, new_key in legacy_map.items():
        if new_key not in state and state.get(old_key) is not None:
            state[new_key] = state.get(old_key)
    return state


def _should_attempt(state: dict[str, Any], lane: str, key: str, retry_cooldown_sec: int) -> bool:
    last_success = str(state.get(f"{lane}_last_success_key", "")).strip()
    last_attempt = str(state.get(f"{lane}_last_attempt_key", "")).strip()
    last_attempt_epoch = float(state.get(f"{lane}_last_attempt_epoch", 0) or 0)
    if key == last_success:
        return False
    if key != last_attempt:
        return True
    return (time.time() - last_attempt_epoch) >= max(5, int(retry_cooldown_sec))


def _mark_attempt(state: dict[str, Any], lane: str, key: str) -> None:
    state[f"{lane}_last_attempt_key"] = key
    state[f"{lane}_last_attempt_epoch"] = time.time()


def _mark_success(state: dict[str, Any], lane: str, key: str) -> None:
    state[f"{lane}_last_success_key"] = key
    state[f"{lane}_last_success_at"] = _now_cn().isoformat()
    state[f"{lane}_last_error"] = ""


def _mark_error(state: dict[str, Any], lane: str, exc: Exception) -> None:
    state[f"{lane}_last_error"] = f"{type(exc).__name__}: {exc}"
    state[f"{lane}_last_error_at"] = _now_cn().isoformat()


def _run_fetch_sync_only(args: argparse.Namespace) -> dict[str, Any]:
    return run_pipeline_once(
        pull_latest=True,
        sync_limit=args.sync_limit,
        sync_since_hours=args.sync_since_hours,
        sync_min_importance=args.sync_min_importance,
        candidate_limit=args.candidate_limit,
        hypothesis_limit=args.hypothesis_limit,
        sync_only=True,
        skip_sync=False,
        skip_hypothesis=False,
    )


def _run_analysis_only(args: argparse.Namespace) -> dict[str, Any]:
    return run_pipeline_once(
        pull_latest=False,
        sync_limit=args.sync_limit,
        sync_since_hours=args.sync_since_hours,
        sync_min_importance=args.sync_min_importance,
        candidate_limit=args.candidate_limit,
        hypothesis_limit=args.hypothesis_limit,
        sync_only=False,
        skip_sync=True,
        skip_hypothesis=False,
    )


def _run_watch_then_analysis(args: argparse.Namespace) -> dict[str, Any]:
    watch_stats = run_watch_once(task_limit=args.watch_task_limit if args.watch_task_limit > 0 else None)
    analysis_stats = _run_analysis_only(args)
    return {"watch": watch_stats, "analysis": analysis_stats}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="V2 scheduler (fetch 1m + analysis 15m + watch 08:00/22:00 CN)"
    )
    parser.add_argument("--run-now", action="store_true", help="immediately execute one batch (fetch+watch+analysis)")
    parser.add_argument("--run-forever", action="store_true", help="run scheduler loop forever")
    parser.add_argument("--check-interval-sec", type=int, default=30, help="scheduler loop interval")
    parser.add_argument("--retry-cooldown-sec", type=int, default=300, help="cooldown before retrying a failed key")
    parser.add_argument("--state-file", type=str, default="runtime/v2_daemon_state.json", help="state json file path")

    parser.add_argument("--fetch-interval-minutes", type=int, default=1, help="fetch cadence minutes")
    parser.add_argument("--fetch-window-minutes", type=int, default=1, help="trigger window after each fetch bucket")
    parser.add_argument("--analysis-interval-minutes", type=int, default=15, help="analysis cadence minutes")
    parser.add_argument("--analysis-window-minutes", type=int, default=4, help="trigger window after each analysis bucket")
    parser.add_argument("--watch-window-minutes", type=int, default=20, help="trigger window after 08:00/22:00 slots")

    # 兼容旧参数：映射到 analysis lane。
    parser.add_argument("--pipeline-interval-minutes", type=int, default=None, help="alias of --analysis-interval-minutes")
    parser.add_argument("--pipeline-window-minutes", type=int, default=None, help="alias of --analysis-window-minutes")

    parser.add_argument("--watch-task-limit", type=int, default=0, help="0 means no limit")
    parser.add_argument("--sync-limit", type=int, default=500)
    parser.add_argument("--sync-since-hours", type=int, default=24)
    parser.add_argument("--sync-min-importance", type=int, default=1)
    parser.add_argument("--candidate-limit", type=int, default=80)
    parser.add_argument("--hypothesis-limit", type=int, default=30)
    return parser


def _print_line(text: str) -> None:
    print(text, flush=True)


def _print_json(prefix: str, payload: dict[str, Any]) -> None:
    _print_line(f"{prefix} {json.dumps(payload, ensure_ascii=False)}")


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()
    if not args.run_now and not args.run_forever:
        parser.error("use at least one: --run-now or --run-forever")

    quick_edit_disabled = disable_quick_edit_mode()

    if args.pipeline_interval_minutes is not None:
        args.analysis_interval_minutes = args.pipeline_interval_minutes
    if args.pipeline_window_minutes is not None:
        args.analysis_window_minutes = args.pipeline_window_minutes

    state_path = Path(args.state_file)
    state = _migrate_legacy_state(_load_state(state_path))
    _print_line(f"[daemon] state_file={state_path.resolve()}")
    if quick_edit_disabled:
        _print_line("[daemon] Windows QuickEdit disabled for this console session")
    _print_line(
        "[daemon] cadence: "
        f"fetch={max(1, int(args.fetch_interval_minutes))}m, "
        f"analysis={max(1, int(args.analysis_interval_minutes))}m, "
        "watch=08:00/22:00 CN"
    )

    if args.run_now:
        _print_line(f"[daemon] run-now at {_now_cn().strftime('%Y-%m-%d %H:%M:%S %Z')}")
        try:
            now_cn = _now_cn()
            result = {
                "fetch": _run_fetch_sync_only(args),
                **_run_watch_then_analysis(args),
            }
            _mark_success(state, "fetch", _bucket_key(_bucket_start(now_cn, args.fetch_interval_minutes)))
            _mark_success(state, "analysis", _bucket_key(_bucket_start(now_cn, args.analysis_interval_minutes)))
            watch_slot = _current_watch_slot(now_cn, args.watch_window_minutes)
            if watch_slot is not None:
                slot_hour, slot_start = watch_slot
                _mark_success(state, "watch", _watch_slot_key(slot_start, slot_hour))
            _save_state(state_path, state)
            _print_json("[daemon] run-now result:", result)
        except Exception as exc:
            _print_line(f"[daemon] run-now failed: {type(exc).__name__}: {exc}")
            traceback.print_exc()
            if not args.run_forever:
                raise
        if not args.run_forever:
            return

    last_heartbeat_bucket = ""
    while True:
        now_cn = _now_cn()
        retry_cooldown = max(5, int(args.retry_cooldown_sec))

        # Lane A: fetch (every 1 minute by default)
        fetch_bucket = _current_bucket(now_cn, args.fetch_interval_minutes, args.fetch_window_minutes)
        if fetch_bucket is not None:
            fetch_key = _bucket_key(fetch_bucket)
            if _should_attempt(state, "fetch", fetch_key, retry_cooldown):
                _mark_attempt(state, "fetch", fetch_key)
                _save_state(state_path, state)
                _print_line(f"[daemon] triggering fetch bucket={fetch_key} at {now_cn.strftime('%Y-%m-%d %H:%M:%S %Z')}")
                try:
                    result = _run_fetch_sync_only(args)
                    _mark_success(state, "fetch", fetch_key)
                    _save_state(state_path, state)
                    _print_json("[daemon] fetch result:", result)
                except Exception as exc:
                    _mark_error(state, "fetch", exc)
                    _save_state(state_path, state)
                    _print_line(f"[daemon] fetch failed: {type(exc).__name__}: {exc}")
                    traceback.print_exc()

        # Lane B: watch fixed slots (08:00 / 22:00)
        watch_slot = _current_watch_slot(now_cn, args.watch_window_minutes)
        if watch_slot is not None:
            slot_hour, slot_start = watch_slot
            watch_key = _watch_slot_key(slot_start, slot_hour)
            if _should_attempt(state, "watch", watch_key, retry_cooldown):
                _mark_attempt(state, "watch", watch_key)
                _save_state(state_path, state)
                _print_line(f"[daemon] triggering watch slot={watch_key} at {now_cn.strftime('%Y-%m-%d %H:%M:%S %Z')}")
                try:
                    result = _run_watch_then_analysis(args)
                    _mark_success(state, "watch", watch_key)
                    analysis_key = _bucket_key(_bucket_start(_now_cn(), args.analysis_interval_minutes))
                    _mark_success(state, "analysis", analysis_key)
                    _save_state(state_path, state)
                    _print_json("[daemon] watch+analysis result:", result)
                except Exception as exc:
                    _mark_error(state, "watch", exc)
                    _save_state(state_path, state)
                    _print_line(f"[daemon] watch slot failed: {type(exc).__name__}: {exc}")
                    traceback.print_exc()

        # Lane C: analysis (every 15 minutes by default)
        analysis_bucket = _current_bucket(
            now_cn,
            args.analysis_interval_minutes,
            args.analysis_window_minutes,
        )
        if analysis_bucket is not None:
            analysis_key = _bucket_key(analysis_bucket)
            if _should_attempt(state, "analysis", analysis_key, retry_cooldown):
                _mark_attempt(state, "analysis", analysis_key)
                _save_state(state_path, state)
                _print_line(
                    f"[daemon] triggering analysis bucket={analysis_key} at {now_cn.strftime('%Y-%m-%d %H:%M:%S %Z')}"
                )
                try:
                    result = _run_analysis_only(args)
                    _mark_success(state, "analysis", analysis_key)
                    _save_state(state_path, state)
                    _print_json("[daemon] analysis result:", result)
                except Exception as exc:
                    _mark_error(state, "analysis", exc)
                    _save_state(state_path, state)
                    _print_line(f"[daemon] analysis failed: {type(exc).__name__}: {exc}")
                    traceback.print_exc()

        next_fetch = _next_bucket_time(now_cn, args.fetch_interval_minutes)
        next_analysis = _next_bucket_time(now_cn, args.analysis_interval_minutes)
        next_watch = _next_watch_slot_time(now_cn)
        hb_bucket = now_cn.strftime("%Y-%m-%d %H:%M")
        if hb_bucket[-1] in {"0", "5"} and hb_bucket != last_heartbeat_bucket:
            last_heartbeat_bucket = hb_bucket
            _print_line(
                f"[daemon] heartbeat now={now_cn.strftime('%Y-%m-%d %H:%M:%S %Z')} "
                f"next_fetch={next_fetch.strftime('%Y-%m-%d %H:%M:%S %Z')} "
                f"next_analysis={next_analysis.strftime('%Y-%m-%d %H:%M:%S %Z')} "
                f"next_watch={next_watch.strftime('%Y-%m-%d %H:%M:%S %Z')}"
            )

        time.sleep(max(5, int(args.check_interval_sec)))


if __name__ == "__main__":
    print(
        "[deprecated] v2_daemon.py is no longer the formal runtime entry. "
        "Use controller.py run for production scheduling.",
        file=sys.stderr,
    )
    main()
