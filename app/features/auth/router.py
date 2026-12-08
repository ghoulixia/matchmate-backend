from collections.abc import Callable, Iterator

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse

from app.api.error_handlers import make_error_response
from app.api.schemas import ErrorResponse
from app.features.auth.contracts import TokenIssuer
from app.features.auth.dependencies import provide_login_rate_limiter
from app.features.auth.rate_limiter import LoginRateLimiter
from app.features.auth.schemas import LoginRequest, RegisterRequest, TokenData, UserSelf
from app.features.auth.service import AuthService


def create_auth_router(
    service_provider: Callable[..., AuthService | Iterator[AuthService]],
) -> APIRouter:
    router = APIRouter(prefix="/auth", tags=["Auth"])

    @router.post(
        "/register",
        response_model=UserSelf,
        status_code=status.HTTP_201_CREATED,
        responses={
            409: {
                "model": ErrorResponse,
                "description": "EMAIL_ALREADY_EXISTS: email đã được đăng ký",
            },
            422: {
                "model": ErrorResponse,
                "description": "VALIDATION_ERROR: dữ liệu không hợp lệ",
            },
            503: {
                "model": ErrorResponse,
                "description": "DATABASE_BUSY: hết thời gian chờ khóa DB",
                "headers": {
                    "Retry-After": {
                        "description": "Thời gian chờ gợi ý, tính bằng giây",
                        "schema": {"type": "integer", "example": 1},
                    }
                },
            },
        },
    )
    def register(
        payload: RegisterRequest,
        service: AuthService = Depends(service_provider),
    ) -> UserSelf:
        user = service.register(
            email=str(payload.email),
            password=payload.password,
            display_name=payload.display_name,
            skill_level=payload.skill_level,
            gender=payload.gender,
        )

        return UserSelf(
            id=user.id,
            email=user.email,
            display_name=user.display_name,
            skill_level=user.skill_level,
            gender=user.gender,
            created_at=user.created_at,
            updated_at=user.updated_at,
        )

    return router


def create_login_router(
    service_provider: Callable[..., AuthService | Iterator[AuthService]],
    token_issuer_provider: Callable[..., TokenIssuer],
    rate_limiter_provider: Callable[..., LoginRateLimiter] = provide_login_rate_limiter,
) -> APIRouter:
    router = APIRouter(prefix="/auth", tags=["Auth"])

    @router.post(
        "/login",
        response_model=TokenData,
        responses={
            401: {"model": ErrorResponse, "description": "INVALID_CREDENTIALS"},
            422: {"model": ErrorResponse, "description": "VALIDATION_ERROR"},
            429: {
                "model": ErrorResponse,
                "description": "RATE_LIMIT_EXCEEDED: vượt giới hạn đăng nhập",
                "headers": {
                    "Retry-After": {
                        "description": "Thời gian chờ trước khi thử lại, tính bằng giây",
                        "schema": {"type": "integer", "example": 60},
                    }
                },
            },
            503: {"model": ErrorResponse, "description": "DATABASE_BUSY"},
        },
    )
    def login(
        payload: LoginRequest,
        request: Request,
        service: AuthService = Depends(service_provider),
        token_issuer: TokenIssuer = Depends(token_issuer_provider),
        rate_limiter: LoginRateLimiter = Depends(rate_limiter_provider),
    ) -> TokenData | JSONResponse:
        client_ip = request.client.host if request.client else "unknown"
        allowed, retry_after = rate_limiter.check(client_ip, str(payload.email))
        if not allowed:
            return make_error_response(
                request,
                status_code=429,
                code="RATE_LIMIT_EXCEEDED",
                message="Quá nhiều lần đăng nhập, vui lòng thử lại sau",
                headers={"Retry-After": str(retry_after)},
            )

        result = service.login(
            email=str(payload.email),
            password=payload.password,
            token_issuer=token_issuer,
        )
        return TokenData(
            access_token=result.access_token,
            token_type=result.token_type,
            expires_in=result.expires_in,
        )

    return router
