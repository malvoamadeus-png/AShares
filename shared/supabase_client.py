from __future__ import annotations

from functools import lru_cache
from typing import Any

from .settings import get_settings


@lru_cache(maxsize=1)
def get_supabase_client() -> Any:
    settings = get_settings()
    if not settings.supabase_url or not settings.supabase_service_role_key:
        raise ValueError("缺少 Supabase 环境变量：SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY")
    try:
        from supabase import create_client  # type: ignore
    except ImportError as exc:
        raise ImportError("未安装 Supabase SDK，请执行: pip install supabase") from exc
    return create_client(settings.supabase_url, settings.supabase_service_role_key)

