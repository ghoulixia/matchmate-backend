import hashlib
import os
import time
from threading import Lock

from app.cache import get_cache
from app.config import load_settings


def _resolve_rate_limit() -> int:
    try:
        return load_settings().login_rate_limit_per_min
    except ValueError:
        raw = int(os.environ.get("LOGIN_RATE_LIMIT_PER_MIN", "30"))
        return max(0, raw)


class LoginRateLimiter:
    """Giới hạn số lần đăng nhập trong cửa sổ 60 giây qua Redis hoặc bộ nhớ."""

    _WINDOW_SECONDS = 60

    def __init__(self) -> None:
        self._lock = Lock()
        self._buckets: dict[str, tuple[int, int]] = {}

    def check(self, client_ip: str, email: str) -> tuple[bool, int]:
        limit = _resolve_rate_limit()
        if limit <= 0:
            return True, 0

        raw_key = f"{client_ip.strip().lower()}:{email.strip().lower()}"
        digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:32]
        cache_key = f"mm:rl:login:{digest}"

        count = get_cache().increment_window(cache_key, self._WINDOW_SECONDS)
        if count is not None:
            if count > limit:
                return False, self._WINDOW_SECONDS
            return True, 0

        now = time.monotonic()
        bucket = int(now // self._WINDOW_SECONDS)
        retry_after = max(1, self._WINDOW_SECONDS - int(now % self._WINDOW_SECONDS))

        with self._lock:
            self._prune(bucket)
            prev_bucket, prev_count = self._buckets.get(digest, (bucket, 0))
            new_count = (prev_count + 1) if prev_bucket == bucket else 1
            self._buckets[digest] = (bucket, new_count)
            if new_count > limit:
                return False, retry_after
            return True, 0

    def _prune(self, current_bucket: int) -> None:
        if len(self._buckets) < 1024:
            return
        stale = [k for k, (b, _) in self._buckets.items() if b < current_bucket]
        for key in stale:
            self._buckets.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
