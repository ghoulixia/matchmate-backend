from threading import Lock


class NullCache:
    """Cache rỗng khi chưa cấu hình Redis hoặc Redis tạm thời lỗi."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._misses = 0

    def get(self, key: str) -> str | None:
        with self._lock:
            self._misses += 1
        return None

    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        return None

    def get_version(self, namespace: str) -> int:
        return 1

    def bump_version(self, namespace: str) -> int:
        return 1

    def increment_window(self, key: str, window_seconds: int) -> int | None:
        return None

    def invalidate_sessions(self, district_code: str | None = None) -> None:
        return None

    def invalidate_venues(self) -> None:
        return None

    def get_stats(self) -> dict[str, int]:
        with self._lock:
            return {"cache_hits": 0, "cache_misses": self._misses}
