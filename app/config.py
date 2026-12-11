import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
_dotenv_loaded = False


@dataclass(frozen=True)
class Settings:
    jwt_secret_key: str
    access_token_expire_seconds: int
    redis_url: str = ""
    auth_hash_concurrency: int = 4
    cache_ttl_venues_seconds: int = 300
    cache_ttl_sessions_seconds: int = 15
    login_rate_limit_per_min: int = 30
    auth_user_cache_ttl_seconds: int = 60


@lru_cache(maxsize=16)
def _build_settings(
    secret: str,
    algorithm: str,
    minutes_raw: str,
    redis_url: str,
    hash_concurrency_raw: str,
    venues_ttl_raw: str,
    sessions_ttl_raw: str,
    rate_limit_raw: str,
    user_cache_ttl_raw: str,
) -> Settings:
    minutes = int(minutes_raw)
    auth_hash_concurrency = int(hash_concurrency_raw)
    cache_ttl_venues_seconds = int(venues_ttl_raw)
    cache_ttl_sessions_seconds = int(sessions_ttl_raw)
    login_rate_limit_per_min = int(rate_limit_raw)
    auth_user_cache_ttl_seconds = int(user_cache_ttl_raw)

    if len(secret.encode("utf-8")) < 32:
        raise ValueError("JWT_SECRET_KEY must contain at least 32 bytes")

    if algorithm != "HS256":
        raise ValueError("Only HS256 is supported")

    if minutes <= 0:
        raise ValueError("Token lifetime must be positive")

    if auth_hash_concurrency < 1:
        raise ValueError("AUTH_HASH_CONCURRENCY must be at least 1")

    if cache_ttl_venues_seconds < 0 or cache_ttl_sessions_seconds < 0:
        raise ValueError("Cache TTL must be non-negative")

    if login_rate_limit_per_min < 0:
        raise ValueError("LOGIN_RATE_LIMIT_PER_MIN must be non-negative")

    if auth_user_cache_ttl_seconds < 0:
        raise ValueError("AUTH_USER_CACHE_TTL_SECONDS must be non-negative")

    return Settings(
        jwt_secret_key=secret,
        access_token_expire_seconds=minutes * 60,
        redis_url=redis_url.strip(),
        auth_hash_concurrency=auth_hash_concurrency,
        cache_ttl_venues_seconds=cache_ttl_venues_seconds,
        cache_ttl_sessions_seconds=cache_ttl_sessions_seconds,
        login_rate_limit_per_min=login_rate_limit_per_min,
        auth_user_cache_ttl_seconds=auth_user_cache_ttl_seconds,
    )


def _ensure_dotenv_loaded() -> None:
    global _dotenv_loaded

    if not _dotenv_loaded or "JWT_SECRET_KEY" not in os.environ:
        load_dotenv(_ENV_PATH, override=False)
        _dotenv_loaded = True


def get_env_str(name: str, default: str = "") -> str:
    _ensure_dotenv_loaded()
    return os.environ.get(name, default).strip()


def get_env_int(name: str, default: int, *, minimum: int = 0) -> int:
    _ensure_dotenv_loaded()
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return max(minimum, int(raw))


def load_settings() -> Settings:
    _ensure_dotenv_loaded()

    return _build_settings(
        os.environ.get("JWT_SECRET_KEY", ""),
        os.environ.get("JWT_ALGORITHM", "HS256"),
        os.environ.get("ACCESS_TOKEN_EXPIRE_MINUTES", "60"),
        os.environ.get("REDIS_URL", ""),
        os.environ.get("AUTH_HASH_CONCURRENCY", "4"),
        os.environ.get("CACHE_TTL_VENUES_SECONDS", "300"),
        os.environ.get("CACHE_TTL_SESSIONS_SECONDS", "15"),
        os.environ.get("LOGIN_RATE_LIMIT_PER_MIN", "30"),
        os.environ.get("AUTH_USER_CACHE_TTL_SECONDS", "60"),
    )


def clear_settings_cache() -> None:
    global _dotenv_loaded
    _dotenv_loaded = False
    _build_settings.cache_clear()
