from threading import Lock

from app.cache.null_cache import NullCache
from app.cache.redis_cache import RedisCache
from app.config import get_env_str
from app.domain.ports import CacheBackend, CacheInvalidator

_lock = Lock()
_cached_url: str | None = None
_cached_backend: NullCache | RedisCache | None = None


def _get_backend() -> NullCache | RedisCache:
    global _cached_url, _cached_backend

    redis_url = get_env_str("REDIS_URL")
    with _lock:
        if _cached_backend is not None and _cached_url == redis_url:
            return _cached_backend

        backend: NullCache | RedisCache
        if not redis_url:
            backend = NullCache()
        else:
            try:
                backend = RedisCache.from_url(redis_url)
            except Exception:
                backend = NullCache()

        _cached_url = redis_url
        _cached_backend = backend
        return backend


def get_cache() -> CacheBackend:
    return _get_backend()


def get_cache_invalidator() -> CacheInvalidator:
    return _get_backend()


def get_cache_stats() -> dict[str, int]:
    return get_cache().get_stats()


def get_cache_stats_tuple() -> tuple[int, int]:
    stats = get_cache().get_stats()
    return stats["cache_hits"], stats["cache_misses"]


def reset_cache() -> None:
    global _cached_url, _cached_backend
    with _lock:
        _cached_url = None
        _cached_backend = None
