"""Các endpoint kiểm tra liveness, readiness và đọc metrics."""

import os
from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

import app.db.session as db_session
from app.observability.metrics import MetricsRegistry

RedisStatus = Literal["ok", "disabled", "degraded"]


def default_db_checker() -> bool:
    """Kiểm tra kết nối DB thật bằng SELECT 1."""
    try:
        with db_session.engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


def default_redis_checker(redis_url: str | None = None) -> RedisStatus:
    """Kiểm tra Redis khi REDIS_URL được cấu hình; lỗi cache trả degraded."""
    url = redis_url if redis_url is not None else os.getenv("REDIS_URL", "").strip()
    if not url:
        return "disabled"

    try:
        import redis  # type: ignore[import-not-found]
    except ImportError:
        return "degraded"

    client = None
    try:
        client = redis.Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1)
        return "ok" if client.ping() else "degraded"
    except Exception:
        return "degraded"
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def create_observability_router(
    registry: MetricsRegistry,
    *,
    db_checker: Callable[[], bool] | None = None,
    redis_checker: Callable[[], RedisStatus] | None = None,
) -> APIRouter:
    router = APIRouter(tags=["Technical"])

    @router.get("/health/live", summary="Application liveness")
    def health_live() -> dict[str, str]:
        return {"status": "alive"}

    @router.get("/health/ready", summary="Application readiness (DB & Redis)")
    def health_ready() -> JSONResponse:
        check_db = db_checker or default_db_checker
        check_redis = redis_checker or default_redis_checker

        db_ok = check_db()
        redis_status = check_redis()

        payload = {
            "status": "ready" if db_ok else "not_ready",
            "checks": {
                "database": "ok" if db_ok else "error",
                "redis": redis_status,
            },
        }
        return JSONResponse(
            status_code=200 if db_ok else 503,
            content=payload,
        )

    @router.get("/metrics", summary="Runtime request and latency metrics")
    def get_metrics() -> dict[str, Any]:
        return registry.snapshot()

    return router
