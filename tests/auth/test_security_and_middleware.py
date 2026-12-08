import time
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Lock

import pytest
from fastapi.testclient import TestClient

from app.cache import reset_cache
from app.config import clear_settings_cache, load_settings
from app.db.session import create_session_factory
from app.domain.enums import Gender, SkillLevel
from app.domain.errors import DatabaseBusyError
from app.features.auth import dependencies as auth_dependencies
from app.features.auth import middleware as auth_middleware
from app.features.auth import security as auth_security
from app.features.auth.contracts import NewUser, User, UserCredentials
from app.features.auth.rate_limiter import LoginRateLimiter
from app.features.auth.security import Argon2PasswordHasher
from app.features.auth.service import AuthService


def test_settings_cache_and_validation(monkeypatch) -> None:
    clear_settings_cache()
    monkeypatch.setenv("JWT_SECRET_KEY", "x" * 32)
    monkeypatch.setenv("AUTH_HASH_CONCURRENCY", "6")
    monkeypatch.setenv("CACHE_TTL_SESSIONS_SECONDS", "20")

    first = load_settings()
    second = load_settings()
    assert first is second
    assert first.auth_hash_concurrency == 6
    assert first.cache_ttl_sessions_seconds == 20

    monkeypatch.setenv("AUTH_HASH_CONCURRENCY", "2")
    updated = load_settings()
    assert updated is not first
    assert updated.auth_hash_concurrency == 2

    monkeypatch.setenv("AUTH_HASH_CONCURRENCY", "0")
    with pytest.raises(ValueError, match="AUTH_HASH_CONCURRENCY"):
        load_settings()
    clear_settings_cache()


def test_pure_asgi_middleware_single_request_id_and_user_cache(
    client,
    auth_headers,
    game_data,
    monkeypatch,
) -> None:
    auth_dependencies.clear_authenticated_user_cache()
    headers = auth_headers(game_data["host"])

    first = client.get(f"/sessions/{game_data['first']}", headers=headers)
    assert first.status_code == 200
    assert len(first.headers.get_list("x-request-id")) == 1

    # Request thứ hai phải đọc user từ cache trong RAM mà không gọi lại lookup DB.
    def fail_lookup(_user_id: int):
        raise AssertionError("Không được truy vấn DB khi cache vẫn còn hạn")

    monkeypatch.setattr(auth_middleware, "lookup_authenticated_user", fail_lookup)
    second = client.get(f"/sessions/{game_data['first']}", headers=headers)
    assert second.status_code == 200
    assert len(second.headers.get_list("x-request-id")) == 1

    bad = client.get(f"/sessions/{game_data['first']}")
    assert bad.status_code == 401
    assert len(bad.headers.get_list("x-request-id")) == 1


def test_user_cache_expires_and_never_caches_missing_user(
    monkeypatch,
    db_engine,
    game_data,
    db_session_factory,
) -> None:
    auth_dependencies.clear_authenticated_user_cache()
    clear_settings_cache()
    monkeypatch.setenv("AUTH_USER_CACHE_TTL_SECONDS", "5")
    monkeypatch.setattr(auth_dependencies, "_session_factory", db_session_factory)
    now = 100.0
    monkeypatch.setattr(auth_dependencies.time, "monotonic", lambda: now)

    user = auth_dependencies.lookup_authenticated_user(game_data["host"])
    assert user is not None and user.id == game_data["host"]
    assert auth_dependencies.get_cached_authenticated_user(game_data["host"]) == user

    # Quá TTL thì cache hết hạn.
    now = 106.0
    assert auth_dependencies.get_cached_authenticated_user(game_data["host"]) is None

    # User không tồn tại không bao giờ được cache.
    assert auth_dependencies.lookup_authenticated_user(999999) is None
    assert auth_dependencies.get_cached_authenticated_user(999999) is None

    # Session factory khác dùng vùng cache độc lập.
    auth_dependencies.lookup_authenticated_user(game_data["host"])
    assert auth_dependencies.get_cached_authenticated_user(game_data["host"]) is not None
    other_factory = create_session_factory(db_engine)
    monkeypatch.setattr(auth_dependencies, "_session_factory", other_factory)
    assert auth_dependencies.get_cached_authenticated_user(game_data["host"]) is None
    auth_dependencies.clear_authenticated_user_cache()
    clear_settings_cache()


def test_middleware_returns_503_when_user_lookup_hits_busy_db(
    client,
    auth_headers,
    game_data,
    monkeypatch,
) -> None:
    auth_dependencies.clear_authenticated_user_cache()

    def busy_lookup(_user_id: int):
        raise DatabaseBusyError()

    monkeypatch.setattr(auth_middleware, "lookup_authenticated_user", busy_lookup)
    response = client.get(
        f"/sessions/{game_data['first']}",
        headers=auth_headers(game_data["host"]),
    )
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"
    assert response.json()["error"]["code"] == "DATABASE_BUSY"


def test_auth_service_runs_argon2_outside_db_transactions() -> None:
    events: list[str] = []

    class FakeUow:
        @contextmanager
        def write(self):
            events.append("write_enter")
            yield self
            events.append("write_exit")

        @contextmanager
        def read(self):
            events.append("read_enter")
            yield self
            events.append("read_exit")

        def commit(self) -> None:
            events.append("commit")

    class FakeRepo:
        def __init__(self) -> None:
            self.saved: User | None = None

        def get_by_email(self, email: str) -> User | None:
            events.append("get_by_email")
            return None

        def create(self, data: NewUser) -> User:
            events.append("create")
            now = datetime(2030, 1, 1, tzinfo=timezone.utc)
            self.saved = User(
                id=1,
                email=data.email,
                display_name=data.display_name,
                skill_level=data.skill_level,
                gender=data.gender,
                created_at=now,
                updated_at=now,
            )
            return self.saved

        def get_credentials_by_email(self, email: str) -> UserCredentials | None:
            events.append("get_credentials")
            return UserCredentials(user_id=1, password_hash="hashed:secret-password")

    class SpyHasher:
        def hash(self, password: str) -> str:
            events.append("hash")
            return "hashed:" + password

        def verify(self, password: str, password_hash: str) -> bool:
            events.append("verify")
            return password_hash == "hashed:" + password

    service = AuthService(FakeRepo(), SpyHasher(), uow=FakeUow())
    service.register(
        email="a@example.com",
        password="secret-password",
        display_name="Player",
        skill_level=SkillLevel.TB,
        gender=Gender.MALE,
    )
    assert events == ["hash", "write_enter", "get_by_email", "create", "commit", "write_exit"]

    events.clear()
    user_id = service.authenticate(email="a@example.com", password="secret-password")
    assert user_id == 1
    assert events == ["read_enter", "get_credentials", "read_exit", "verify"]


def test_argon2_uses_owasp_params_and_bulkhead_concurrency(monkeypatch) -> None:
    clear_settings_cache()
    hasher = Argon2PasswordHasher()
    hashed = hasher.hash("example-password")
    assert "m=19456,t=2,p=1" in hashed
    assert hasher.verify("example-password", hashed) is True

    monkeypatch.setenv("AUTH_HASH_CONCURRENCY", "2")
    active = 0
    max_active = 0
    lock = Lock()

    class SlowHasher:
        def verify(self, _password: str, _password_hash: str) -> bool:
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return True

    monkeypatch.setattr(auth_security, "_password_hash", SlowHasher())

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: hasher.verify("pw", hashed), range(6)))

    assert results == [True] * 6
    assert max_active <= 2
    clear_settings_cache()


def test_login_rate_limiter_enforces_limit_and_can_disable(
    client: TestClient,
    monkeypatch,
) -> None:
    reset_cache()
    clear_settings_cache()
    auth_dependencies.provide_login_rate_limiter().reset()
    monkeypatch.setenv("LOGIN_RATE_LIMIT_PER_MIN", "2")

    assert (
        client.post(
            "/auth/register",
            json={
                "email": "ratelimit@example.com",
                "password": "example-password",
                "display_name": "Rate Limit",
                "skill_level": "TB",
                "gender": "MALE",
            },
        ).status_code
        == 201
    )

    login_body = {"email": "ratelimit@example.com", "password": "wrong-password"}
    assert client.post("/auth/login", json=login_body).status_code == 401
    assert client.post("/auth/login", json=login_body).status_code == 401

    limited = client.post("/auth/login", json=login_body)
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
    assert int(limited.headers["Retry-After"]) >= 1

    # Đặt = 0 để tắt rate limit khi cần chạy load test.
    monkeypatch.setenv("LOGIN_RATE_LIMIT_PER_MIN", "0")
    assert client.post("/auth/login", json=login_body).status_code == 401

    limiter = LoginRateLimiter()
    monkeypatch.setenv("LOGIN_RATE_LIMIT_PER_MIN", "1")
    assert limiter.check("127.0.0.1", "a@example.com")[0] is True
    assert limiter.check("127.0.0.1", "a@example.com")[0] is False
    clear_settings_cache()
