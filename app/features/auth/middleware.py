import re
from urllib.parse import parse_qs
from uuid import uuid4

import jwt
from fastapi import Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.error_handlers import make_error_response
from app.config import load_settings
from app.domain.errors import DatabaseBusyError
from app.features.auth.dependencies import (
    get_cached_authenticated_user,
    lookup_authenticated_user,
)

_PROTECTED_ROUTES = (
    ("POST", r"/sessions"),
    ("GET", r"/sessions/[^/]+"),
    ("DELETE", r"/sessions/[^/]+"),
    ("POST", r"/participations"),
    ("POST", r"/participations/[^/]+/decision"),
    ("DELETE", r"/participations/[^/]+"),
    ("POST", r"/matching/requests"),
)


def _requires_authentication(method: str, raw_path: str, query_string: bytes) -> bool:
    path = raw_path.rstrip("/") or "/"

    if method == "GET" and path == "/sessions":
        params = parse_qs(query_string.decode("latin-1"), keep_blank_values=True)
        host_me = (params.get("host_me", [""])[-1]).lower()
        return host_me in {"true", "1", "yes", "on", "t", "y"}

    return any(
        method == required_method and re.fullmatch(pattern, path)
        for required_method, pattern in _PROTECTED_ROUTES
    )


def requires_authentication(request: Request) -> bool:
    return _requires_authentication(
        request.method,
        request.url.path,
        request.url.query.encode("latin-1"),
    )


class JwtMiddleware:
    """Pure ASGI middleware kiểm JWT một lần, giảm chi phí so với BaseHTTPMiddleware."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        state = scope.setdefault("state", {})
        request_id = uuid4().hex
        state["request_id"] = request_id
        state["principal"] = None

        method = scope.get("method", "GET")
        if method != "OPTIONS":
            headers = Headers(scope=scope)
            authorization = headers.get("Authorization")

            if authorization is None:
                if _requires_authentication(
                    method,
                    scope.get("path", "/"),
                    scope.get("query_string", b""),
                ):
                    await self._send_unauthorized(scope, receive, send)
                    return
            else:
                parts = authorization.split()
                if len(parts) != 2 or parts[0].lower() != "bearer":
                    await self._send_unauthorized(scope, receive, send)
                    return

                settings = load_settings()

                try:
                    claims = jwt.decode(
                        parts[1],
                        settings.jwt_secret_key,
                        algorithms=["HS256"],
                        options={"require": ["sub", "iat", "exp"]},
                    )

                    subject = claims["sub"]
                    if not isinstance(subject, str) or not re.fullmatch(
                        r"[1-9][0-9]{0,18}", subject
                    ):
                        raise jwt.InvalidTokenError()

                    user_id = int(subject)
                    if user_id > 9223372036854775807:
                        raise jwt.InvalidTokenError()

                    if (
                        type(claims["iat"]) is not int
                        or type(claims["exp"]) is not int
                        or claims["exp"] <= claims["iat"]
                    ):
                        raise jwt.InvalidTokenError()

                except jwt.InvalidTokenError:
                    await self._send_unauthorized(scope, receive, send)
                    return

                user = get_cached_authenticated_user(user_id)
                if user is None:
                    try:
                        user = await run_in_threadpool(lookup_authenticated_user, user_id)
                    except DatabaseBusyError:
                        request = Request(scope, receive=receive)
                        response = make_error_response(
                            request,
                            status_code=503,
                            code="DATABASE_BUSY",
                            message="Hệ thống đang bận, vui lòng thử lại",
                            headers={"Retry-After": "1"},
                        )
                        await response(scope, receive, send)
                        return

                if user is None:
                    await self._send_unauthorized(scope, receive, send)
                    return

                state["principal"] = user

        async def send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                response_headers = MutableHeaders(scope=message)
                if "x-request-id" not in response_headers:
                    response_headers.append("X-Request-ID", request_id)
            await send(message)

        await self.app(scope, receive, send_with_request_id)

    @staticmethod
    async def _send_unauthorized(scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive=receive)
        response = make_error_response(
            request,
            status_code=401,
            code="UNAUTHORIZED",
            message="Yêu cầu đăng nhập bằng token hợp lệ",
            headers={"WWW-Authenticate": "Bearer"},
        )
        await response(scope, receive, send)
