"""Pure ASGI middleware đo latency và đếm trạng thái theo mẫu route."""

import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.observability.metrics import MetricsRegistry

DEFAULT_EXCLUDE_PATHS = frozenset({"/metrics", "/health", "/health/live", "/health/ready"})


class MetricsMiddleware:
    """Đo thời gian xử lý HTTP mà không dùng BaseHTTPMiddleware."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        registry: MetricsRegistry,
        exclude_paths: frozenset[str] = DEFAULT_EXCLUDE_PATHS,
    ) -> None:
        self.app = app
        self.registry = registry
        self.exclude_paths = exclude_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw_path = scope.get("path", "")
        if raw_path in self.exclude_paths:
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET")
        status_code = 500
        started = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            route = scope.get("route")
            route_path = getattr(route, "path", None) or raw_path
            if route_path not in self.exclude_paths:
                duration_ms = (time.perf_counter() - started) * 1000.0
                self.registry.record(method, route_path, status_code, duration_ms)
