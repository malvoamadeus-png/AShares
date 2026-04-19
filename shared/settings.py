from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from datetime import timedelta, timezone
from functools import lru_cache
from pathlib import Path


CN_TZ = timezone(timedelta(hours=8))
DEFAULT_GPT_MODEL = "gpt-5.4"
ENV_PATHS = [Path.cwd() / ".env", Path(__file__).resolve().parent.parent / ".env"]


@dataclass(frozen=True)
class Settings:
    supabase_url: str
    supabase_service_role_key: str
    state_dir: Path
    state_file: Path
    default_gpt_model: str


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _iter_env_paths() -> list[Path]:
    explicit = os.getenv("A_SHARE_ENV_FILE", "").strip()
    if explicit:
        return [Path(explicit)]
    return ENV_PATHS


def _clear_caches() -> None:
    get_settings.cache_clear()
    module = sys.modules.get("shared.supabase_client")
    if module is not None and hasattr(module, "get_supabase_client"):
        module.get_supabase_client.cache_clear()


def load_env(force: bool = False) -> None:
    if _bool_env("A_SHARE_DISABLE_DOTENV", False):
        os.environ["_A_SHARE_ENV_LOADED"] = "1"
        if force:
            _clear_caches()
        return

    if not force and os.environ.get("_A_SHARE_ENV_LOADED", "") == "1":
        return

    loaded_any = False
    for env_path in _iter_env_paths():
        if not env_path.exists():
            continue
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip().lstrip("\ufeff")
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip("'\"")
            if not key:
                continue
            if force:
                os.environ[key] = value
            elif key not in os.environ:
                os.environ[key] = value
        loaded_any = True
        break
    os.environ["_A_SHARE_ENV_LOADED"] = "1"
    _clear_caches()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    load_env()

    supabase_url = os.getenv("SUPABASE_URL", "").strip()
    supabase_service_role_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    state_dir = Path(
        os.getenv(
            "A_SHARE_STATE_DIR",
            str(Path(__file__).resolve().parent.parent / "runtime"),
        )
    )
    state_file = Path(
        os.getenv("A_SHARE_STATE_FILE", str(state_dir / "controller_state.json"))
    )
    default_gpt_model = (
        os.getenv("GPT_SUMMARY_MODEL", "").strip()
        or os.getenv("OPENAI_RESEARCH_MODEL", "").strip()
        or os.getenv("OPENAI_MODEL_NAME", "").strip()
        or DEFAULT_GPT_MODEL
    )
    return Settings(
        supabase_url=supabase_url,
        supabase_service_role_key=supabase_service_role_key,
        state_dir=state_dir,
        state_file=state_file,
        default_gpt_model=default_gpt_model,
    )
