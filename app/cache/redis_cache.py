import time
from threading import Lock
from typing import Any


class RedisCache:
    """Cache-Aside dùng Redis với circuit breaker ngắn để tự hạ cấp nhanh khi Redis lỗi."""

    def __init__(self, client: Any, *, cooldown_seconds: float = 5.0) -> None:
        self._client = client
        self._cooldown_seconds = cooldown_seconds
        self._lock = Lock()
        self._backoff_until = 0.0
        self._hits = 0
        self._misses = 0

    @classmethod
    def from_url(cls, redis_url: str) -> "RedisCache":
        import redis

        client = redis.Redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=0.3,
            socket_timeout=0.3,
        )
        return cls(client)

    def _is_circuit_open(self) -> bool:
        return time.monotonic() < self._backoff_until

    def _trip_circuit(self) -> None:
        self._backoff_until = time.monotonic() + self._cooldown_seconds

    def get(self, key: str) -> str | None:
        if self._is_circuit_open():
            with self._lock:
                self._misses += 1
            return None

        try:
            value = self._client.get(key)
        except Exception:
            self._trip_circuit()
            with self._lock:
                self._misses += 1
            return None

        if isinstance(value, bytes):
            value = value.decode("utf-8")

        with self._lock:
            if value is None:
                self._misses += 1
            else:
                self._hits += 1
        return value

    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        if ttl_seconds <= 0 or self._is_circuit_open():
            return
        try:
            self._client.set(key, value, ex=ttl_seconds)
        except Exception:
            self._trip_circuit()
            return

    def get_version(self, namespace: str) -> int:
        if self._is_circuit_open():
            return 0
        version_key = f"mm:v:{namespace}"
        try:
            raw = self._client.get(version_key)
        except Exception:
            self._trip_circuit()
            return 0

        if raw is None:
            return 0
        try:
            return int(raw)
        except (TypeError, ValueError):
            return 0

    def bump_version(self, namespace: str) -> int:
        if self._is_circuit_open():
            return 1
        version_key = f"mm:v:{namespace}"
        try:
            return int(self._client.incr(version_key))
        except Exception:
            self._trip_circuit()
            return 1

    def increment_window(self, key: str, window_seconds: int) -> int | None:
        if self._is_circuit_open():
            return None
        try:
            count = int(self._client.incr(key))
            if count == 1:
                self._client.expire(key, window_seconds)
            return count
        except Exception:
            self._trip_circuit()
            return None

    def invalidate_sessions(self, district_code: str | None = None) -> None:
        self.bump_version("sessions:all")
        if district_code:
            self.bump_version(f"sessions:d:{district_code}")

    def invalidate_venues(self) -> None:
        self.bump_version("venues")

    def get_stats(self) -> dict[str, int]:
        with self._lock:
            return {"cache_hits": self._hits, "cache_misses": self._misses}
