from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from shared.settings import get_settings, load_env
from shared.time_utils import CN_TZ, china_now, is_trade_date


RETRY_COOLDOWN_SEC = 300
MANUAL_SCHEDULE_PREFIX = "manual"


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _v2_shared_kwargs() -> dict[str, Any]:
    return {
        "sync_limit": _env_int("A_SHARE_SYNC_LIMIT", 500),
        "sync_since_hours": _env_int("A_SHARE_SYNC_SINCE_HOURS", 24),
        "sync_min_importance": _env_int("A_SHARE_SYNC_MIN_IMPORTANCE", 1),
        "candidate_limit": _env_int("A_SHARE_CANDIDATE_LIMIT", 80),
        "hypothesis_limit": _env_int("A_SHARE_HYPOTHESIS_LIMIT", 30),
    }


def _job_v2_fetch() -> dict[str, Any]:
    from v2_jin10_pipeline import run_once

    return run_once(
        pull_latest=True,
        sync_only=True,
        skip_sync=False,
        skip_hypothesis=False,
        **_v2_shared_kwargs(),
    )


def _job_v2_analysis() -> dict[str, Any]:
    from v2_jin10_pipeline import run_once

    return run_once(
        pull_latest=False,
        sync_only=False,
        skip_sync=True,
        skip_hypothesis=False,
        **_v2_shared_kwargs(),
    )


def _job_v2_watch() -> dict[str, Any]:
    from v2_jin10_pipeline import run_once as run_pipeline_once
    from v2_watch_runner import run_once as run_watch_once

    watch_stats = run_watch_once(
        task_limit=max(0, _env_int("A_SHARE_WATCH_TASK_LIMIT", 0)) or None
    )
    analysis_stats = run_pipeline_once(
        pull_latest=False,
        sync_only=False,
        skip_sync=True,
        skip_hypothesis=False,
        **_v2_shared_kwargs(),
    )
    return {"watch": watch_stats, "analysis": analysis_stats}


def _job_sector_daily() -> dict[str, Any]:
    from industry_momentum import run as run_momentum
    from sector_ranking import run as run_ranking
    from sector_research import run_research
    from shared.sector_storage import get_latest_sector_trade_date

    model = os.getenv("A_SHARE_SECTOR_MODEL", "gpt").strip() or "gpt"
    strict_classification = _env_bool("A_SHARE_SECTOR_STRICT_CLASSIFICATION", False)
    sector_limit_raw = _env_int("A_SHARE_SECTOR_LIMIT", 0)
    sector_limit = sector_limit_raw if sector_limit_raw > 0 else None

    momentum_stats = run_momentum()
    ranking_count = run_ranking()
    target_trade_date = get_latest_sector_trade_date()
    research_stats = run_research(
        trade_date=target_trade_date,
        limit=sector_limit,
        dry_run=False,
        skip_existing=False,
        model=model,
        strict_classification=strict_classification,
    )
    return {
        "momentum": momentum_stats,
        "ranking_count": ranking_count,
        "research": research_stats,
        "trade_date": target_trade_date.isoformat() if target_trade_date else None,
    }


@dataclass(frozen=True)
class JobSpec:
    name: str
    description: str
    kind: str
    interval_minutes: int | None = None
    slot_times: tuple[tuple[int, int], ...] = ()
    window_minutes: int = 1
    runner: Callable[[], dict[str, Any]] | None = None


JOB_SPECS: dict[str, JobSpec] = {
    "v2_fetch": JobSpec(
        name="v2_fetch",
        description="Pull Jin10 and sync raw news",
        kind="interval",
        interval_minutes=1,
        window_minutes=1,
        runner=_job_v2_fetch,
    ),
    "v2_analysis": JobSpec(
        name="v2_analysis",
        description="Candidate and hypothesis generation",
        kind="interval",
        interval_minutes=15,
        window_minutes=4,
        runner=_job_v2_analysis,
    ),
    "v2_watch": JobSpec(
        name="v2_watch",
        description="Run fixed watch tasks and trigger analysis",
        kind="fixed",
        slot_times=((8, 0), (22, 0)),
        window_minutes=20,
        runner=_job_v2_watch,
    ),
    "sector_daily": JobSpec(
        name="sector_daily",
        description="Run daily five-element sector pipeline",
        kind="fixed",
        slot_times=((15, 20),),
        window_minutes=40,
        runner=_job_sector_daily,
    ),
}


@dataclass
class ActiveProcess:
    process: subprocess.Popen[Any]
    schedule_key: str
    started_at: str


class JobLock:
    def __init__(self, lock_path: Path, schedule_key: str | None = None) -> None:
        self.lock_path = lock_path
        self.schedule_key = schedule_key
        self.acquired = False

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        if self.lock_path.exists():
            payload = _read_json_file(self.lock_path)
            pid = int(payload.get("pid", 0) or 0)
            if pid and _pid_is_alive(pid):
                raise RuntimeError(f"job lock already held by pid={pid}")
            try:
                self.lock_path.unlink()
            except OSError:
                pass

        payload = {
            "pid": os.getpid(),
            "acquired_at": datetime.now().isoformat(),
            "schedule_key": self.schedule_key,
        }
        fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
        except Exception:
            try:
                self.lock_path.unlink()
            except OSError:
                pass
            raise
        self.acquired = True

    def release(self) -> None:
        if not self.acquired:
            return
        try:
            self.lock_path.unlink()
        except OSError:
            pass
        self.acquired = False

    def __enter__(self) -> "JobLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def _state_path() -> Path:
    settings = get_settings()
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    return settings.state_file


def _locks_dir() -> Path:
    settings = get_settings()
    path = settings.state_dir / "locks"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _lock_path(job_name: str) -> Path:
    return _locks_dir() / f"{job_name}.lock"


def _controller_lock_path() -> Path:
    return _locks_dir() / "controller.lock"


def _read_json_file(path: Path) -> dict[str, Any]:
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


def _load_state() -> dict[str, Any]:
    state = _read_json_file(_state_path())
    state.setdefault("jobs", {})
    return state


def _save_state(state: dict[str, Any]) -> None:
    path = _state_path()
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _job_state(state: dict[str, Any], job_name: str) -> dict[str, Any]:
    jobs = state.setdefault("jobs", {})
    job = jobs.setdefault(job_name, {})
    return job


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _cleanup_stale_locks(state: dict[str, Any]) -> None:
    for job_name in JOB_SPECS:
        lock_path = _lock_path(job_name)
        payload = _read_json_file(lock_path)
        pid = int(payload.get("pid", 0) or 0)
        if not pid or not _pid_is_alive(pid):
            if lock_path.exists():
                try:
                    lock_path.unlink()
                except OSError:
                    pass
            _job_state(state, job_name).pop("active", None)


def _bucket_start(cn_now: datetime, interval_minutes: int) -> datetime:
    safe_interval = max(1, int(interval_minutes))
    day_start = cn_now.replace(hour=0, minute=0, second=0, microsecond=0)
    minutes_from_day_start = int((cn_now - day_start).total_seconds() // 60)
    bucket_minutes = (minutes_from_day_start // safe_interval) * safe_interval
    return day_start + timedelta(minutes=bucket_minutes)


def _next_bucket_time(cn_now: datetime, interval_minutes: int) -> datetime:
    return _bucket_start(cn_now, interval_minutes) + timedelta(minutes=max(1, int(interval_minutes)))


def _slot_time(cn_now: datetime, hour: int, minute: int) -> datetime:
    return cn_now.replace(hour=hour, minute=minute, second=0, microsecond=0)


def _next_slot_time(cn_now: datetime, slots: tuple[tuple[int, int], ...]) -> datetime:
    for hour, minute in slots:
        candidate = _slot_time(cn_now, hour, minute)
        if candidate > cn_now:
            return candidate
    next_day = (cn_now + timedelta(days=1)).date()
    hour, minute = slots[0]
    return datetime(next_day.year, next_day.month, next_day.day, hour, minute, 0, tzinfo=CN_TZ)


def _current_schedule_key(spec: JobSpec, cn_now: datetime) -> tuple[str, datetime, datetime] | None:
    if spec.kind == "interval":
        assert spec.interval_minutes is not None
        start = _bucket_start(cn_now, spec.interval_minutes)
        end = start + timedelta(minutes=spec.window_minutes)
        if start <= cn_now < end:
            expires_at = _next_bucket_time(cn_now, spec.interval_minutes)
            return start.strftime("%Y-%m-%d %H:%M"), start, expires_at
        return None

    for hour, minute in spec.slot_times:
        start = _slot_time(cn_now, hour, minute)
        end = start + timedelta(minutes=spec.window_minutes)
        if spec.name == "sector_daily" and not is_trade_date(cn_now.date()):
            return None
        if start <= cn_now < end:
            key = f"{start.strftime('%Y-%m-%d')}@{hour:02d}:{minute:02d}"
            return key, start, end
    return None


def _next_due_time(spec: JobSpec, cn_now: datetime) -> datetime:
    if spec.kind == "interval":
        assert spec.interval_minutes is not None
        return _next_bucket_time(cn_now, spec.interval_minutes)
    if spec.name == "sector_daily" and not is_trade_date(cn_now.date()):
        next_day = cn_now.date() + timedelta(days=1)
        while not is_trade_date(next_day):
            next_day += timedelta(days=1)
        hour, minute = spec.slot_times[0]
        return datetime(next_day.year, next_day.month, next_day.day, hour, minute, 0, tzinfo=CN_TZ)
    return _next_slot_time(cn_now, spec.slot_times)


def _should_attempt(job_state: dict[str, Any], key: str, now_ts: float) -> bool:
    last_success = str(job_state.get("last_success_key", "")).strip()
    last_attempt = str(job_state.get("last_attempt_key", "")).strip()
    last_attempt_epoch = float(job_state.get("last_attempt_epoch", 0) or 0)
    active = job_state.get("active") or {}
    active_pid = int(active.get("pid", 0) or 0)
    if active_pid and _pid_is_alive(active_pid):
        return False
    if key == last_success:
        return False
    if key != last_attempt:
        return True
    return (now_ts - last_attempt_epoch) >= RETRY_COOLDOWN_SEC


def _mark_attempt(job_state: dict[str, Any], key: str) -> None:
    job_state["last_attempt_key"] = key
    job_state["last_attempt_epoch"] = time.time()


def _mark_success(job_state: dict[str, Any], key: str) -> None:
    job_state["last_success_key"] = key
    job_state["last_success_at"] = china_now().isoformat()
    job_state["last_error"] = ""
    job_state["last_error_at"] = ""
    job_state.pop("active", None)


def _mark_error(job_state: dict[str, Any], message: str) -> None:
    job_state["last_error"] = message
    job_state["last_error_at"] = china_now().isoformat()
    job_state.pop("active", None)


def _run_job_direct(job_name: str) -> dict[str, Any]:
    spec = JOB_SPECS[job_name]
    assert spec.runner is not None
    return spec.runner()


def _spawn_job_subprocess(job_name: str, schedule_key: str) -> subprocess.Popen[Any]:
    args = [sys.executable, str(Path(__file__).resolve()), "run-job", job_name, "--schedule-key", schedule_key]
    return subprocess.Popen(args)


def _render_status(state: dict[str, Any]) -> dict[str, Any]:
    now_cn = china_now()
    controller_lock = _read_json_file(_controller_lock_path())
    controller_pid = int(controller_lock.get("pid", 0) or 0)
    jobs_payload: dict[str, Any] = {}
    for job_name, spec in JOB_SPECS.items():
        job_state = _job_state(state, job_name)
        active = job_state.get("active") or {}
        jobs_payload[job_name] = {
            "description": spec.description,
            "last_success_key": job_state.get("last_success_key"),
            "last_success_at": job_state.get("last_success_at"),
            "last_attempt_key": job_state.get("last_attempt_key"),
            "last_error": job_state.get("last_error"),
            "last_error_at": job_state.get("last_error_at"),
            "active": active if active else None,
            "next_due_at": _next_due_time(spec, now_cn).isoformat(),
        }
    return {
        "now_cn": now_cn.isoformat(),
        "state_file": str(_state_path()),
        "controller": {
            "lock_file": str(_controller_lock_path()),
            "pid": controller_pid if controller_pid and _pid_is_alive(controller_pid) else None,
            "started_at": controller_lock.get("acquired_at") if controller_pid and _pid_is_alive(controller_pid) else None,
        },
        "jobs": jobs_payload,
    }


def _command_list_jobs() -> int:
    for spec in JOB_SPECS.values():
        print(f"{spec.name}: {spec.description}")
    return 0


def _command_status() -> int:
    load_env()
    state = _load_state()
    _cleanup_stale_locks(state)
    _save_state(state)
    print(json.dumps(_render_status(state), ensure_ascii=False, indent=2))
    return 0


def _command_run_job(job_name: str, schedule_key: str | None) -> int:
    if job_name not in JOB_SPECS:
        raise ValueError(f"unknown job: {job_name}")
    load_env()
    actual_schedule_key = schedule_key or f"{MANUAL_SCHEDULE_PREFIX}@{china_now().strftime('%Y-%m-%d %H:%M:%S')}"
    with JobLock(_lock_path(job_name), schedule_key=actual_schedule_key):
        state = _load_state()
        _cleanup_stale_locks(state)
        job_state = _job_state(state, job_name)
        _mark_attempt(job_state, actual_schedule_key)
        job_state["active"] = {
            "pid": os.getpid(),
            "schedule_key": actual_schedule_key,
            "started_at": china_now().isoformat(),
        }
        _save_state(state)
        try:
            result = _run_job_direct(job_name)
        except Exception as exc:
            state = _load_state()
            job_state = _job_state(state, job_name)
            _mark_error(job_state, f"{type(exc).__name__}: {exc}")
            _save_state(state)
            raise
        else:
            state = _load_state()
            job_state = _job_state(state, job_name)
            _mark_success(job_state, actual_schedule_key)
            _save_state(state)
            payload = {
                "job": job_name,
                "schedule_key": actual_schedule_key,
                "result": result,
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _command_run(check_interval_sec: int) -> int:
    load_env()
    with JobLock(_controller_lock_path()):
        state = _load_state()
        _cleanup_stale_locks(state)
        _save_state(state)
        active_processes: dict[str, ActiveProcess] = {}

        print(f"[controller] state_file={_state_path().resolve()}")
        print("[controller] jobs=" + ", ".join(JOB_SPECS))

        while True:
            finished_jobs: list[str] = []
            for job_name, active in list(active_processes.items()):
                return_code = active.process.poll()
                if return_code is None:
                    continue
                job_state = _job_state(state, job_name)
                if return_code == 0:
                    _mark_success(job_state, active.schedule_key)
                    print(f"[controller] job success: {job_name} key={active.schedule_key}")
                else:
                    _mark_error(job_state, f"exit_code={return_code}")
                    print(f"[controller] job failed: {job_name} key={active.schedule_key} exit={return_code}")
                finished_jobs.append(job_name)
            for job_name in finished_jobs:
                active_processes.pop(job_name, None)
            if finished_jobs:
                _save_state(state)

            now_cn = china_now()
            now_ts = time.time()
            for job_name, spec in JOB_SPECS.items():
                schedule_info = _current_schedule_key(spec, now_cn)
                if schedule_info is None:
                    continue
                schedule_key, _slot_start, expires_at = schedule_info
                if now_cn >= expires_at:
                    continue
                if _lock_path(job_name).exists():
                    payload = _read_json_file(_lock_path(job_name))
                    pid = int(payload.get("pid", 0) or 0)
                    if pid and _pid_is_alive(pid):
                        continue
                    try:
                        _lock_path(job_name).unlink()
                    except OSError:
                        pass
                job_state = _job_state(state, job_name)
                if not _should_attempt(job_state, schedule_key, now_ts):
                    continue
                process = _spawn_job_subprocess(job_name, schedule_key)
                _mark_attempt(job_state, schedule_key)
                job_state["active"] = {
                    "pid": process.pid,
                    "schedule_key": schedule_key,
                    "started_at": now_cn.isoformat(),
                }
                active_processes[job_name] = ActiveProcess(
                    process=process,
                    schedule_key=schedule_key,
                    started_at=now_cn.isoformat(),
                )
                _save_state(state)
                print(f"[controller] job started: {job_name} key={schedule_key} pid={process.pid}")

            time.sleep(max(5, int(check_interval_sec)))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Unified A-share controller")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="Run the controller loop")
    run_parser.add_argument("--check-interval-sec", type=int, default=30)

    subparsers.add_parser("status", help="Show controller state")
    subparsers.add_parser("list-jobs", help="List registered jobs")

    run_job_parser = subparsers.add_parser("run-job", help="Run one job immediately")
    run_job_parser.add_argument("job_name", choices=sorted(JOB_SPECS))
    run_job_parser.add_argument("--schedule-key", default=None)
    return parser


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()
    try:
        if args.command == "run":
            return _command_run(args.check_interval_sec)
        if args.command == "status":
            return _command_status()
        if args.command == "list-jobs":
            return _command_list_jobs()
        if args.command == "run-job":
            return _command_run_job(args.job_name, args.schedule_key)
        parser.error(f"unsupported command: {args.command}")
        return 2
    except KeyboardInterrupt:
        print("\n[controller] stopped by user")
        return 130
    except Exception as exc:
        print(f"[controller] {type(exc).__name__}: {exc}", file=sys.stderr)
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
