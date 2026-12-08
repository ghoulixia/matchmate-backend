import os

from fastapi import Depends, Request

from app.cache import get_cache
from app.config import load_settings
from app.db.session import create_session_factory, engine
from app.db.unit_of_work import SqlAlchemyUnitOfWork
from app.domain.errors import DatabaseBusyError, DomainError
from app.domain.ports import CacheBackend, Clock
from app.domain.time_rules import SystemClock
from app.features.discovery.repository import (
    SqlAlchemyDiscoveryRepository,
    SqlAlchemyMatchingRepository,
)
from app.features.discovery.service import DiscoveryService

_session_factory = create_session_factory(engine)


def provide_clock() -> Clock:
    return SystemClock()


def provide_uow() -> SqlAlchemyUnitOfWork:
    return SqlAlchemyUnitOfWork(
        session_factory=_session_factory, busy_error_factory=DatabaseBusyError
    )


def _resolve_cache_ttls() -> tuple[int, int]:
    try:
        settings = load_settings()
        return settings.cache_ttl_venues_seconds, settings.cache_ttl_sessions_seconds
    except ValueError:
        venues_ttl = max(0, int(os.environ.get("CACHE_TTL_VENUES_SECONDS", "300")))
        sessions_ttl = max(0, int(os.environ.get("CACHE_TTL_SESSIONS_SECONDS", "15")))
        return venues_ttl, sessions_ttl


def provide_discovery_service(
    uow: SqlAlchemyUnitOfWork = Depends(provide_uow),
    clock: Clock = Depends(provide_clock),
    cache: CacheBackend = Depends(get_cache),
) -> DiscoveryService:
    venues_ttl, sessions_ttl = _resolve_cache_ttls()
    return DiscoveryService(
        uow=uow,
        clock=clock,
        discovery_repo=SqlAlchemyDiscoveryRepository(uow),
        matching_repo=SqlAlchemyMatchingRepository(uow),
        cache=cache,
        venues_ttl=venues_ttl,
        sessions_ttl=sessions_ttl,
    )


def provide_optional_user_id(request: Request) -> int | None:
    principal = getattr(request.state, "principal", None)
    if principal is None:
        return None

    return principal.id


def provide_current_user_id(request: Request) -> int:
    user_id = provide_optional_user_id(request)
    if user_id is None:
        raise DomainError("UNAUTHORIZED", "Cần đăng nhập")

    return user_id
