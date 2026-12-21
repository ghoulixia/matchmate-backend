import os
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import Engine
from sqlalchemy.schema import CreateSchema, DropSchema

from app.db.matching_request_writer import SqlAlchemyMatchingRequestWriter
from app.db.models import VenueModel
from app.db.session import create_db_engine
from app.db.unit_of_work import SqlAlchemyUnitOfWork
from app.domain.errors import DatabaseBusyError
from app.features.sessions import participation_dependencies
from app.features.sessions.participation_repository import SqlAlchemyParticipationRepository
from app.features.sessions.participation_service import ParticipationService
from app.main import app

NOW = datetime(2030, 11, 1, 10, tzinfo=timezone.utc)


@pytest.fixture
def db_engine(tmp_path: Path) -> Iterator[Engine]:
    """Use a per-test PostgreSQL schema when POSTGRES_TEST_DATABASE_URL is set."""
    postgres_url = os.getenv("POSTGRES_TEST_DATABASE_URL")
    if not postgres_url:
        engine = create_db_engine(f"sqlite:///{tmp_path / 'test.db'}")
        try:
            VenueModel.metadata.create_all(engine)
            yield engine
        finally:
            engine.dispose()
        return

    engine = create_db_engine(postgres_url)
    schema = f"test_{uuid4().hex}"
    schema_created = False
    try:
        with engine.begin() as connection:
            connection.execute(CreateSchema(schema))
        schema_created = True

        isolated_engine = engine.execution_options(schema_translate_map={None: schema})
        VenueModel.metadata.create_all(isolated_engine)
        yield isolated_engine
    finally:
        if schema_created:
            with engine.begin() as connection:
                connection.execute(DropSchema(schema, cascade=True))
        engine.dispose()


class FakeClock:
    def __init__(self):
        self.value = NOW

    def now(self):
        return self.value


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def make_service(db_session_factory, clock):
    def build(factory=None, timer=None, cache_invalidator=None):
        uow = SqlAlchemyUnitOfWork(factory or db_session_factory, DatabaseBusyError)
        service_options = {}
        if cache_invalidator is not None:
            service_options["cache_invalidator"] = cache_invalidator
        return ParticipationService(
            SqlAlchemyParticipationRepository(lambda: uow.session),
            uow,
            SqlAlchemyMatchingRequestWriter(lambda: uow.session),
            timer or clock,
            **service_options,
        )

    return build


@pytest.fixture
def service(make_service):
    return make_service()


@pytest.fixture
def client(client, make_service):
    # Mở rộng client chung bằng Clock cố định cho các ca đúng ranh giới giờ bắt đầu.
    app.dependency_overrides[participation_dependencies.provide_participation_service] = (
        make_service
    )
    return client
