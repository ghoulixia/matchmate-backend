import os
import time
from collections import OrderedDict
from threading import Lock
from typing import Any
from weakref import WeakKeyDictionary

from app.config import load_settings
from app.db.session import create_session_factory, engine
from app.db.unit_of_work import SqlAlchemyUnitOfWork
from app.domain.errors import DatabaseBusyError
from app.features.auth.contracts import User
from app.features.auth.rate_limiter import LoginRateLimiter
from app.features.auth.repository import SqlAlchemyUserRepository
from app.features.auth.security import Argon2PasswordHasher
from app.features.auth.service import AuthService
from app.features.auth.tokens import JwtTokenIssuer

_session_factory = create_session_factory(engine)
_USER_CACHE_MAX = 4096
_user_cache_lock = Lock()
# Tách cache theo từng _session_factory để các test dùng DB tạm không đọc nhầm user.
_user_caches: WeakKeyDictionary[Any, OrderedDict[int, tuple[float, User]]] = WeakKeyDictionary()
_login_rate_limiter = LoginRateLimiter()


def _resolve_user_cache_ttl() -> int:
    try:
        return load_settings().auth_user_cache_ttl_seconds
    except ValueError:
        raw = int(os.environ.get("AUTH_USER_CACHE_TTL_SECONDS", "60"))
        return max(0, raw)


def provide_registration_service() -> AuthService:
    uow = SqlAlchemyUnitOfWork(
        session_factory=_session_factory,
        busy_error_factory=DatabaseBusyError,
    )
    return AuthService(
        user_repository=SqlAlchemyUserRepository(lambda: uow.session),
        password_hasher=Argon2PasswordHasher(),
        uow=uow,
    )


def provide_login_service() -> AuthService:
    uow = SqlAlchemyUnitOfWork(
        session_factory=_session_factory,
        busy_error_factory=DatabaseBusyError,
    )
    return AuthService(
        user_repository=SqlAlchemyUserRepository(lambda: uow.session),
        password_hasher=Argon2PasswordHasher(),
        uow=uow,
    )


def provide_token_issuer() -> JwtTokenIssuer:
    settings = load_settings()
    return JwtTokenIssuer(
        secret_key=settings.jwt_secret_key,
        ttl_seconds=settings.access_token_expire_seconds,
    )


def provide_login_rate_limiter() -> LoginRateLimiter:
    return _login_rate_limiter


def get_cached_authenticated_user(user_id: int) -> User | None:
    if _resolve_user_cache_ttl() <= 0:
        return None
    factory = _session_factory
    now = time.monotonic()
    with _user_cache_lock:
        try:
            cache = _user_caches.get(factory)
        except TypeError:
            return None
        if cache is None:
            return None
        entry = cache.get(user_id)
        if entry is None:
            return None
        expires_at, user = entry
        if now >= expires_at:
            cache.pop(user_id, None)
            return None
        cache.move_to_end(user_id)
        return user


def _store_authenticated_user(factory: Any, user: User, ttl: int) -> None:
    if ttl <= 0:
        return
    expires_at = time.monotonic() + ttl
    with _user_cache_lock:
        try:
            cache = _user_caches.get(factory)
            if cache is None:
                cache = OrderedDict()
                _user_caches[factory] = cache
        except TypeError:
            return
        cache[user.id] = (expires_at, user)
        cache.move_to_end(user.id)
        if len(cache) > _USER_CACHE_MAX:
            cache.popitem(last=False)


def lookup_authenticated_user(user_id: int) -> User | None:
    cached = get_cached_authenticated_user(user_id)
    if cached is not None:
        return cached

    factory = _session_factory
    uow = SqlAlchemyUnitOfWork(
        session_factory=factory,
        busy_error_factory=DatabaseBusyError,
    )

    with uow.read():
        user = SqlAlchemyUserRepository(uow.session).get_by_id(user_id)

    # Không cache user=None để token có sub không tồn tại luôn bị chặn 401 ngay.
    if user is not None:
        _store_authenticated_user(factory, user, _resolve_user_cache_ttl())
    return user


def clear_authenticated_user_cache() -> None:
    with _user_cache_lock:
        _user_caches.clear()
