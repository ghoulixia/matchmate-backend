from app.cache import get_cache_invalidator
from app.db.matching_request_writer import SqlAlchemyMatchingRequestWriter
from app.db.session import create_session_factory, engine
from app.db.unit_of_work import SqlAlchemyUnitOfWork
from app.domain.errors import DatabaseBusyError
from app.domain.ports import CacheInvalidator
from app.domain.time_rules import SystemClock
from app.features.sessions.participation_repository import SqlAlchemyParticipationRepository
from app.features.sessions.participation_service import ParticipationService

_session_factory = create_session_factory(engine)
_cache_invalidator: CacheInvalidator | None = None


def provide_participation_service() -> ParticipationService:
    uow = SqlAlchemyUnitOfWork(_session_factory, DatabaseBusyError)
    # Callback chỉ lấy Session khi Service đã mở UoW; không mở transaction từ dependency.
    return ParticipationService(
        repository=SqlAlchemyParticipationRepository(lambda: uow.session),
        uow=uow,
        matching_writer=SqlAlchemyMatchingRequestWriter(lambda: uow.session),
        clock=SystemClock(),
        cache_invalidator=(
            _cache_invalidator if _cache_invalidator is not None else get_cache_invalidator()
        ),
    )
