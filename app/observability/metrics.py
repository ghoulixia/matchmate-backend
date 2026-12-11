"""Thu thập số liệu request nhẹ trong bộ nhớ, an toàn cho đa luồng."""

import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

DEFAULT_WINDOW_SIZE = 1000
CacheStatsProvider = Callable[[], tuple[int, int]]


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    index = max(0, min(len(sorted_values) - 1, math.ceil((pct / 100.0) * len(sorted_values)) - 1))
    return round(sorted_values[index], 2)


@dataclass
class _RouteBucket:
    count: int = 0
    status_2xx: int = 0
    status_4xx: int = 0
    status_5xx: int = 0
    status_503: int = 0
    latencies_ms: deque[float] = field(default_factory=lambda: deque(maxlen=DEFAULT_WINDOW_SIZE))


class MetricsRegistry:
    """Lưu bộ đếm request, phân bố latency và trạng thái cache."""

    def __init__(self, window_size: int = DEFAULT_WINDOW_SIZE) -> None:
        self._window_size = window_size
        self._lock = threading.Lock()
        self._started_at = time.monotonic()
        self._total_requests = 0
        self._total_4xx = 0
        self._total_5xx = 0
        self._total_503 = 0
        self._routes: dict[str, _RouteBucket] = {}
        self._cache_stats_provider: CacheStatsProvider | None = None

    def register_cache_stats_provider(self, provider: CacheStatsProvider | None) -> None:
        """Gắn nguồn đọc (cache_hits, cache_misses) từ module cache."""
        with self._lock:
            self._cache_stats_provider = provider

    def record(self, method: str, route: str, status_code: int, duration_ms: float) -> None:
        key = f"{method.upper()} {route}"
        with self._lock:
            self._total_requests += 1
            bucket = self._routes.get(key)
            if bucket is None:
                bucket = _RouteBucket(latencies_ms=deque(maxlen=self._window_size))
                self._routes[key] = bucket

            bucket.count += 1
            bucket.latencies_ms.append(max(0.0, duration_ms))

            if 200 <= status_code < 400:
                bucket.status_2xx += 1
            elif 400 <= status_code < 500:
                bucket.status_4xx += 1
                self._total_4xx += 1
            elif status_code >= 500:
                bucket.status_5xx += 1
                self._total_5xx += 1
                if status_code == 503:
                    bucket.status_503 += 1
                    self._total_503 += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            uptime_seconds = round(time.monotonic() - self._started_at, 2)
            total_requests = self._total_requests
            total_4xx = self._total_4xx
            total_5xx = self._total_5xx
            total_503 = self._total_503
            provider = self._cache_stats_provider
            route_items = [
                (
                    key,
                    bucket.count,
                    bucket.status_2xx,
                    bucket.status_4xx,
                    bucket.status_5xx,
                    bucket.status_503,
                    list(bucket.latencies_ms),
                )
                for key, bucket in self._routes.items()
            ]

        hits, misses = 0, 0
        if provider is not None:
            try:
                hits, misses = provider()
            except Exception:
                hits, misses = 0, 0

        cache_total = hits + misses
        hit_rate = round(hits / cache_total, 4) if cache_total > 0 else 0.0

        routes: dict[str, dict[str, Any]] = {}
        for key, count, s2xx, s4xx, s5xx, s503, samples in sorted(route_items):
            ordered = sorted(samples)
            avg_ms = round(sum(ordered) / len(ordered), 2) if ordered else 0.0
            routes[key] = {
                "count": count,
                "2xx": s2xx,
                "4xx": s4xx,
                "5xx": s5xx,
                "503": s503,
                "avg_ms": avg_ms,
                "p50_ms": _percentile(ordered, 50),
                "p95_ms": _percentile(ordered, 95),
                "p99_ms": _percentile(ordered, 99),
            }

        return {
            "uptime_seconds": uptime_seconds,
            "total_requests": total_requests,
            "errors": {
                "4xx": total_4xx,
                "5xx": total_5xx,
                "503": total_503,
            },
            "cache": {
                "hits": hits,
                "misses": misses,
                "hit_rate": hit_rate,
            },
            "routes": routes,
        }

    def reset(self) -> None:
        with self._lock:
            self._started_at = time.monotonic()
            self._total_requests = 0
            self._total_4xx = 0
            self._total_5xx = 0
            self._total_503 = 0
            self._routes.clear()


metrics_registry = MetricsRegistry()
