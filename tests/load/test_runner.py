from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.db.models import (
    MatchingRequestModel,
    ParticipationModel,
    SessionModel,
    UserModel,
    VenueModel,
)
from app.features.auth.security import Argon2PasswordHasher
from scripts.run_kaggle_load_test import (
    CONTENTION_SESSIONS,
    MATCHING_POOL_SIZE,
    check_invariants,
    flush_redis,
    infer_db_backend,
    missing_routes,
    prepare_dataset,
    reset_database,
    resolve_profiles,
    resolve_runtime_config,
)
from scripts.seed_load_data import TEST_PASSWORD, check_target_db


@pytest.mark.parametrize("users", [10, 100])
def test_load_dataset_has_required_boundaries_and_separate_actors(db_engine, users):
    now = datetime(2030, 11, 1, tzinfo=timezone.utc)
    manifest = prepare_dataset(db_engine, users, now)
    assert len(manifest["session_ids"]) == 30 and len(manifest["venue_ids"]) == 10
    assert len(manifest["read"]) == users and len(manifest["pairs"]) == users
    actors = [entry[role]["email"] for entry in manifest["pairs"] for role in ("host", "player")]
    assert len(set(actors)) == 2 * users
    assert not set(actors) & {entry["email"] for entry in manifest["read"]}
    with db_engine.connect() as connection:
        games = connection.execute(select(SessionModel.__table__)).mappings().all()
        assert sum(game["play_type"] == "DOUBLES" for game in games) == 21
        assert sum(game["play_type"] == "SINGLES" for game in games) == 9
        durations = {(game["ends_at"] - game["starts_at"]).total_seconds() / 60 for game in games}
        assert {60, 240} <= durations
        assert any(game["fee_male_vnd"] == game["fee_female_vnd"] == 0 for game in games)
        assert all(game["starts_at"] > now for game in games)
        assert connection.scalar(select(func.count()).select_from(ParticipationModel)) == 30
        assert connection.scalar(select(func.count()).select_from(VenueModel)) == 10
        password_hash = connection.scalar(select(UserModel.password_hash).limit(1))
    assert Argon2PasswordHasher().verify(TEST_PASSWORD, password_hash)
    assert not any(check_invariants(db_engine).values())


def test_load_preflight_names_missing_business_routes():
    schema = {"paths": {"/health": {"get": {}}, "/auth/register": {"post": {}}}}
    missing = set(missing_routes(schema))
    assert ("get", "/venues") in missing
    assert ("get", "/sessions/{session_id}") in missing
    assert ("delete", "/sessions/{session_id}") in missing
    assert ("post", "/participations/{participation_id}/decision") in missing
    assert ("post", "/matching/requests") in missing
    assert ("post", "/auth/register") not in missing


def test_invariant_detector_catches_capacity(db_session_factory, db_engine, game_data):
    with db_session_factory() as session:
        game = session.get(SessionModel, game_data["first"])
        game.play_type = "SINGLES"
        game.accepted_count += 2
        for actor in ("player", "other"):
            session.add(
                ParticipationModel(
                    user_id=game_data[actor],
                    session_id=game.id,
                    status="ACCEPTED",
                    gender_at_join="MALE",
                    quoted_fee_vnd=0,
                    created_at=game.created_at,
                    decided_at=game.created_at,
                )
            )
        session.commit()
    assert check_invariants(db_engine)["over_capacity"] == 1


def test_invariant_detector_catches_overlap_and_incomplete_cancel(
    db_session_factory, db_engine, game_data
):
    with db_session_factory() as session:
        first = session.get(SessionModel, game_data["first"])
        second = session.get(SessionModel, game_data["second"])
        second.starts_at = first.starts_at + timedelta(minutes=30)
        first.status, first.cancelled_at = "CANCELLED", first.created_at
        session.commit()
    result = check_invariants(db_engine)
    assert result["accepted_overlap"] == 1 and result["active_in_cancelled"] == 1


def test_invariant_detector_catches_open_game_without_host(
    db_session_factory, db_engine, game_data
):
    with db_session_factory() as session:
        host = session.scalar(
            select(ParticipationModel).where(
                ParticipationModel.session_id == game_data["first"],
                ParticipationModel.user_id == game_data["host"],
            )
        )
        host.status, host.cancelled_at = "CANCELLED", host.created_at
        session.commit()
    assert check_invariants(db_engine)["open_without_host"] == 1


def test_runner_writes_summary_to_artifacts_not_docs(monkeypatch, tmp_path):
    import sys

    from scripts import run_kaggle_load_test as runner

    fake = {
        "profile": "read",
        "environment": "test",
        "virtual_users": 10,
        "measurement_complete": True,
        "aggregate": {"Requests/s": "6.5", "50%": "11", "95%": "14", "99%": "34"},
        "errors": {},
        "invariants": {"over_capacity": 0},
        "exit_code": 0,
    }
    # Test chỉ mock runner nên không cần cài locust.
    monkeypatch.setattr(runner.importlib.util, "find_spec", lambda _name: object())
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["run", "--profile", "read", "--users", "10"])
    monkeypatch.setattr(runner, "run_case", lambda *args: fake)

    assert runner.main() == 0

    summary = (tmp_path / "artifacts" / "summary.md").read_bytes().decode("utf-8")
    assert "# Kết quả tải" in summary
    assert "| read | test | 10 | True | 6.5 | 11 | 14 | 34 |" in summary
    assert not (tmp_path / "docs").exists()


def test_large_session_dataset_has_zero_invariants(db_engine):
    now = datetime(2030, 11, 1, tzinfo=timezone.utc)
    manifest = prepare_dataset(db_engine, 20, now, session_count=500)
    assert len(manifest["session_ids"]) == 500
    assert len(manifest["read"]) == 20
    with db_engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(SessionModel)) == 500
        assert connection.scalar(select(func.count()).select_from(ParticipationModel)) == 500
    assert not any(check_invariants(db_engine).values())


def test_contention_and_matching_datasets_have_zero_invariants(db_engine):
    now = datetime(2030, 11, 1, tzinfo=timezone.utc)
    manifest = prepare_dataset(
        db_engine,
        10,
        now,
        include_contention=True,
        include_matching=True,
    )
    assert len(manifest["contention"]["sessions"]) == CONTENTION_SESSIONS
    assert len(manifest["contention"]["players"]) == 10
    assert len(manifest["matching"]["actors"]) == 10
    assert len(manifest["matching"]["venue_ids"]) == 2
    assert len(manifest["matching"]["slots"]) == 2
    with db_engine.connect() as connection:
        assert (
            connection.scalar(select(func.count()).select_from(MatchingRequestModel))
            == MATCHING_POOL_SIZE
        )
    assert not any(check_invariants(db_engine).values())


def test_check_target_db_allows_sqlite_and_local_postgres(monkeypatch):
    for url in (
        "sqlite:///./app.db",
        "postgresql+psycopg://matchmate:matchmate@localhost:5432/matchmate",
        "postgresql+psycopg://matchmate:matchmate@127.0.0.1:5432/matchmate",
        "postgresql+psycopg://matchmate:matchmate@postgres:5432/matchmate",
    ):
        monkeypatch.setenv("DATABASE_URL", url)
        monkeypatch.delenv("ALLOW_NON_LOCAL_SEED", raising=False)
        check_target_db()

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@prod.example.com:5432/db")
    with pytest.raises(SystemExit):
        check_target_db()


def test_resolve_profiles():
    assert resolve_profiles("full") == ("read", "lifecycle")
    assert resolve_profiles("phase2_extra") == ("read_large", "contention", "matching")
    assert resolve_profiles("all") == (
        "read",
        "lifecycle",
        "read_large",
        "contention",
        "matching",
    )
    assert resolve_profiles("contention") == ("contention",)


def test_runtime_config_and_db_backend_resolution(monkeypatch):
    assert infer_db_backend("sqlite:///./load.db") == "sqlite"
    assert infer_db_backend("postgresql+psycopg://u:p@127.0.0.1:5432/db") == "postgresql"

    workers, db_url, redis_url = resolve_runtime_config("phase1")
    assert (workers, db_url, redis_url) == (1, None, "")

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    with pytest.raises(ValueError):
        resolve_runtime_config("phase2")

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://matchmate:matchmate@127.0.0.1/db")
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6379/0")
    workers, db_url, redis_url = resolve_runtime_config("phase2")
    assert workers == 4
    assert db_url.startswith("postgresql+psycopg://")
    assert redis_url == "redis://127.0.0.1:6379/0"

    assert flush_redis("") is False


def test_reset_database_clears_existing_rows(db_engine):
    now = datetime(2030, 11, 1, tzinfo=timezone.utc)
    prepare_dataset(db_engine, 10, now)
    with db_engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(SessionModel)) == 30

    reset_database(db_engine)
    with db_engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(SessionModel)) == 0
