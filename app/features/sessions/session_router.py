from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, status
from fastapi.security import HTTPBearer

from app.api.schemas import ErrorResponse
from app.cache import get_cache_invalidator
from app.db.session import create_session_factory, engine
from app.db.unit_of_work import SqlAlchemyUnitOfWork
from app.domain.errors import DatabaseBusyError
from app.domain.ports import CacheInvalidator
from app.domain.time_rules import SystemClock
from app.features.auth.repository import SqlAlchemyUserRepository
from app.features.sessions.session_repository import SqlAlchemySessionRepository
from app.features.sessions.session_schemas import CreateSessionRequest, SessionDetail
from app.features.sessions.session_service import SessionService

router = APIRouter(tags=["Sessions"])
_bearer = HTTPBearer(auto_error=False)
_session_factory = create_session_factory(engine)
_cache_invalidator: CacheInvalidator | None = None


def _provide_session_service() -> SessionService:
    uow = SqlAlchemyUnitOfWork(
        session_factory=_session_factory,
        busy_error_factory=DatabaseBusyError,
    )

    def session_provider():
        return uow.session

    return SessionService(
        sessions=SqlAlchemySessionRepository(session_provider),
        users=SqlAlchemyUserRepository(session_provider),
        clock=SystemClock(),
        uow=uow,
        cache_invalidator=(
            _cache_invalidator if _cache_invalidator is not None else get_cache_invalidator()
        ),
    )


def provide_create_session_service() -> SessionService:
    return _provide_session_service()


def provide_read_session_service() -> SessionService:
    return _provide_session_service()


@router.post(
    "/sessions",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(_bearer)],
    responses={
        401: {"model": ErrorResponse, "description": "UNAUTHORIZED"},
        404: {"model": ErrorResponse, "description": "VENUE_NOT_FOUND"},
        409: {"model": ErrorResponse, "description": "Xung đột nghiệp vụ"},
        422: {"model": ErrorResponse, "description": "Dữ liệu không hợp lệ"},
        503: {"model": ErrorResponse, "description": "DATABASE_BUSY"},
    },
)
def create_session(
    payload: CreateSessionRequest,
    request: Request,
    service: SessionService = Depends(provide_create_session_service),
) -> SessionDetail:
    session_id = service.create(
        data=payload.to_input(),
        host_id=request.state.principal.id,
    )
    return SessionDetail.model_validate(service.get_detail(session_id, request.state.principal.id))


@router.get(
    "/sessions/{session_id}",
    response_model=SessionDetail,
    dependencies=[Depends(_bearer)],
    responses={
        401: {"model": ErrorResponse, "description": "UNAUTHORIZED"},
        404: {"model": ErrorResponse, "description": "SESSION_NOT_FOUND"},
        422: {"model": ErrorResponse, "description": "VALIDATION_ERROR"},
        503: {"model": ErrorResponse, "description": "DATABASE_BUSY"},
    },
)
def get_session_detail(
    session_id: Annotated[int, Path(gt=0, le=9223372036854775807)],
    request: Request,
    service: SessionService = Depends(provide_read_session_service),
) -> SessionDetail:
    return SessionDetail.model_validate(service.get_detail(session_id, request.state.principal.id))


@router.delete(
    "/sessions/{session_id}",
    response_model=SessionDetail,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(_bearer)],
    responses={
        401: {"model": ErrorResponse, "description": "UNAUTHORIZED"},
        403: {"model": ErrorResponse, "description": "FORBIDDEN"},
        404: {"model": ErrorResponse, "description": "SESSION_NOT_FOUND"},
        409: {"model": ErrorResponse, "description": "SESSION_ALREADY_STARTED"},
        422: {"model": ErrorResponse, "description": "VALIDATION_ERROR"},
        503: {"model": ErrorResponse, "description": "DATABASE_BUSY"},
    },
)
def cancel_session(
    session_id: Annotated[int, Path(gt=0, le=9223372036854775807)],
    request: Request,
    service: SessionService = Depends(provide_create_session_service),
) -> SessionDetail:
    return SessionDetail.model_validate(service.cancel(session_id, request.state.principal.id))
