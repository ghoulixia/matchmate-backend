import random
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from itertools import combinations

from sqlalchemy.orm import Session, sessionmaker

from app.cache import NullCache, RedisCache, reset_cache
from app.cache import factory as cache_factory
from app.db.models import MatchingRequestModel, UserModel
from app.db.unit_of_work import SqlAlchemyUnitOfWork
from app.domain.enums import CloseReason, Gender, GenderPolicy, MatchingStatus, PlayType
from app.domain.errors import DatabaseBusyError
from app.features.discovery import dependencies as discovery_dependencies
from app.features.discovery.contracts import (
    CreateMatchingInput,
    MatchingCandidate,
    MatchingFilter,
    MatchingRequestRecord,
    PlayerSummary,
)
from app.features.discovery.repository import (
    SqlAlchemyDiscoveryRepository,
    SqlAlchemyMatchingRepository,
)
from app.features.discovery.service import DiscoveryService, find_group, group_is_valid
from app.main import app
from app.observability import metrics_registry


class FakeRedisClient:
    def __init__(self, *, fail: bool = False) -> None:
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.fail = fail

    def get(self, key: str) -> str | None:
        if self.fail:
            raise ConnectionError("Redis unreachable")
        return self.data.get(key)

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        if self.fail:
            raise ConnectionError("Redis unreachable")
        self.data[key] = value
        if ex is not None:
            self.ttls[key] = ex

    def incr(self, key: str) -> int:
        if self.fail:
            raise ConnectionError("Redis unreachable")
        val = int(self.data.get(key, "0")) + 1
        self.data[key] = str(val)
        return val

    def expire(self, key: str, seconds: int) -> None:
        if self.fail:
            raise ConnectionError("Redis unreachable")
        self.ttls[key] = seconds


def test_null_cache_tracks_misses() -> None:
    cache = NullCache()
    assert cache.get("k") is None
    cache.set("k", "v", 60)
    assert cache.get("k") is None
    assert cache.get_version("sessions:all") == 1
    assert cache.bump_version("venues") == 1
    assert cache.increment_window("rl", 60) is None
    assert cache.get_stats() == {"cache_hits": 0, "cache_misses": 2}


def _override_discovery_cache(
    db_session_factory: sessionmaker[Session],
    cache: RedisCache,
) -> None:
    def provide_cached_discovery() -> DiscoveryService:
        uow = SqlAlchemyUnitOfWork(db_session_factory, DatabaseBusyError)
        return DiscoveryService(
            uow=uow,
            clock=discovery_dependencies.provide_clock(),
            discovery_repo=SqlAlchemyDiscoveryRepository(uow),
            matching_repo=SqlAlchemyMatchingRepository(uow),
            cache=cache,
            venues_ttl=300,
            sessions_ttl=15,
        )

    app.dependency_overrides[discovery_dependencies.provide_discovery_service] = (
        provide_cached_discovery
    )


def test_venues_cache_hit_miss_and_invalidation(
    client,
    db_session_factory: sessionmaker[Session],
) -> None:
    cache = RedisCache(FakeRedisClient())
    _override_discovery_cache(db_session_factory, cache)

    r1 = client.get("/venues", params={"district_code": "CAU_GIAY"})
    r2 = client.get("/venues", params={"district_code": "CAU_GIAY"})
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json() == r2.json()
    assert cache.get_stats() == {"cache_hits": 1, "cache_misses": 1}

    cache.invalidate_venues()
    r3 = client.get("/venues", params={"district_code": "CAU_GIAY"})
    assert r3.status_code == 200
    assert cache.get_stats() == {"cache_hits": 1, "cache_misses": 2}


def test_sessions_cache_skips_host_me_and_invalidates_by_district(
    client,
    auth_headers,
    game_data,
    db_session_factory: sessionmaker[Session],
) -> None:
    cache = RedisCache(FakeRedisClient())
    _override_discovery_cache(db_session_factory, cache)

    s1 = client.get("/sessions", params={"district_code": "CAU_GIAY"})
    s2 = client.get("/sessions", params={"district_code": "CAU_GIAY"})
    assert s1.status_code == 200 and s2.status_code == 200
    assert s1.json() == s2.json()
    assert cache.get_stats() == {"cache_hits": 1, "cache_misses": 1}

    host_headers = auth_headers(game_data["host"])
    h1 = client.get("/sessions", params={"host_me": "true"}, headers=host_headers)
    h2 = client.get("/sessions", params={"host_me": "true"}, headers=host_headers)
    assert h1.status_code == 200 and h2.status_code == 200
    assert cache.get_stats() == {"cache_hits": 1, "cache_misses": 1}

    cache.invalidate_sessions(district_code="CAU_GIAY")
    s3 = client.get("/sessions", params={"district_code": "CAU_GIAY"})
    assert s3.status_code == 200
    assert cache.get_stats() == {"cache_hits": 1, "cache_misses": 2}


def test_redis_failure_falls_back_to_database(
    client,
    game_data,
    db_session_factory: sessionmaker[Session],
) -> None:
    redis_client = FakeRedisClient(fail=True)
    _override_discovery_cache(db_session_factory, RedisCache(redis_client))

    venues_res = client.get("/venues", params={"district_code": "CAU_GIAY"})
    sessions_res = client.get("/sessions", params={"district_code": "CAU_GIAY"})
    assert venues_res.status_code == 200 and sessions_res.status_code == 200


def test_redis_circuit_breaker_short_circuits_after_failure() -> None:
    calls = 0

    class FailingClient:
        def get(self, _key: str):
            nonlocal calls
            calls += 1
            raise ConnectionError("redis down")

        def set(self, _key: str, _value: str, ex: int | None = None):
            nonlocal calls
            calls += 1
            raise ConnectionError("redis down")

    cache = RedisCache(FailingClient(), cooldown_seconds=30.0)
    assert cache.get_version("venues") == 0
    assert cache.get("k1") is None
    cache.set("k1", "v1", 60)
    # Chỉ gọi mạng 1 lần đầu tiên; các lệnh sau trong cooldown bỏ qua ngay không chờ timeout.
    assert calls == 1


def test_metrics_endpoint_reports_cache_hits_and_misses(
    client,
    game_data,
    monkeypatch,
) -> None:
    cache = RedisCache(FakeRedisClient())
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(cache_factory, "_cached_backend", cache)
    monkeypatch.setattr(cache_factory, "_cached_url", "")
    metrics_registry.reset()
    try:
        assert client.get("/venues", params={"district_code": "CAU_GIAY"}).status_code == 200
        assert client.get("/venues", params={"district_code": "CAU_GIAY"}).status_code == 200
        assert client.get("/sessions", params={"district_code": "CAU_GIAY"}).status_code == 200
        assert client.get("/sessions", params={"district_code": "CAU_GIAY"}).status_code == 200

        metrics_res = client.get("/metrics")
        assert metrics_res.status_code == 200
        assert metrics_res.json()["cache"] == {"hits": 2, "misses": 2, "hit_rate": 0.5}
    finally:
        reset_cache()
        metrics_registry.reset()


def test_matching_commits_write_before_reading_candidates() -> None:
    events: list[str] = []
    now = datetime(2030, 11, 1, 10, tzinfo=timezone.utc)
    starts = now + timedelta(hours=3)
    ends = starts + timedelta(hours=2)

    class FakeUow:
        @contextmanager
        def write(self):
            events.append("write_enter")
            yield self
            events.append("write_exit")

        @contextmanager
        def read(self):
            events.append("read_enter")
            yield self
            events.append("read_exit")

        def commit(self) -> None:
            events.append("commit")

    class FakeMatchingRepo:
        def get_user(self, user_id: int) -> PlayerSummary:
            return PlayerSummary(
                id=user_id, display_name="Caller", skill_level=9, gender=Gender.MALE
            )

        def get_venue(self, venue_id: int):
            from app.features.discovery.contracts import VenueRecord

            return VenueRecord(
                id=venue_id, name="San A", address="HN", district_code="CAU_GIAY", is_active=True
            )

        def has_accepted_overlap(self, user_id: int, starts_at, ends_at) -> bool:
            return False

        def close_active_for_user(self, user_id: int, reason: CloseReason, closed_at) -> None:
            events.append("close_active")

        def create(
            self, data: CreateMatchingInput, user_id: int, created_at
        ) -> MatchingRequestRecord:
            events.append("create")
            return MatchingRequestRecord(
                id=10,
                user_id=user_id,
                venue_id=data.venue_id,
                starts_at=data.starts_at,
                ends_at=data.ends_at,
                play_type=data.play_type,
                proposed_fee_male_vnd=data.proposed_fee_male_vnd,
                proposed_fee_female_vnd=data.proposed_fee_female_vnd,
                budget_max_vnd=data.budget_max_vnd,
                gender_policy=data.gender_policy,
                status=MatchingStatus.ACTIVE,
                closed_reason=None,
                created_at=created_at,
                closed_at=None,
            )

        def candidates(self, matching_filter: MatchingFilter) -> list[MatchingCandidate]:
            events.append("candidates")
            assert matching_filter.caller_skill_level == 9
            assert matching_filter.max_candidates == 200
            return []

    class FakeClock:
        def now(self) -> datetime:
            return now

    class DummyDiscoveryRepo:
        def find_venues(self, filter):
            raise NotImplementedError

        def find_sessions(self, filter):
            raise NotImplementedError

    service = DiscoveryService(FakeUow(), FakeClock(), DummyDiscoveryRepo(), FakeMatchingRepo())
    result = service.create_matching_request(
        1,
        CreateMatchingInput(
            venue_id=1,
            starts_at=starts,
            ends_at=ends,
            play_type=PlayType.DOUBLES,
            proposed_fee_male_vnd=50000,
            proposed_fee_female_vnd=40000,
            budget_max_vnd=60000,
        ),
    )
    assert result.suggestion is None
    assert events == [
        "write_enter",
        "close_active",
        "create",
        "commit",
        "write_exit",
        "read_enter",
        "candidates",
        "read_exit",
    ]


def test_sql_pushdown_filters_incompatible_matching_candidates(
    db_session_factory: sessionmaker[Session],
    game_data: dict[str, int],
) -> None:
    now = datetime(2030, 11, 1, 10, tzinfo=timezone.utc)
    starts = now + timedelta(days=2)
    ends = starts + timedelta(hours=2)

    with db_session_factory() as db:
        caller = db.get(UserModel, game_data["host"])
        assert caller is not None
        caller.skill_level = 9
        caller.gender = "MALE"

        extra_specs = [
            ("good@example.com", 10, "FEMALE", "ANY", 60000),
            ("far_rank@example.com", 14, "FEMALE", "ANY", 90000),
            ("low_budget@example.com", 9, "FEMALE", "ANY", 30000),
            ("wrong_policy@example.com", 9, "FEMALE", "FEMALE_ONLY", 90000),
        ]
        for email, rank, gender, policy, budget in extra_specs:
            user = UserModel(
                email=email,
                password_hash="hash",
                display_name=email,
                skill_level=rank,
                gender=gender,
                created_at=now,
                updated_at=now,
            )
            db.add(user)
            db.flush()
            db.add(
                MatchingRequestModel(
                    user_id=user.id,
                    venue_id=game_data["venue"],
                    starts_at=starts,
                    ends_at=ends,
                    play_type="DOUBLES",
                    proposed_fee_male_vnd=60000,
                    proposed_fee_female_vnd=40000,
                    budget_max_vnd=budget,
                    gender_policy=policy,
                    status="ACTIVE",
                    created_at=now,
                )
            )
        db.commit()

    uow = SqlAlchemyUnitOfWork(db_session_factory, DatabaseBusyError)
    repo = SqlAlchemyMatchingRepository(uow)
    with uow.read():
        candidates = repo.candidates(
            MatchingFilter(
                venue_id=game_data["venue"],
                play_type=PlayType.DOUBLES,
                starts_at=starts,
                ends_at=ends,
                exclude_user_id=game_data["host"],
                now=now,
                caller_skill_level=9,
                caller_gender=Gender.MALE,
                caller_gender_policy=GenderPolicy.ANY,
                proposed_fee_male_vnd=60000,
                proposed_fee_female_vnd=40000,
                max_candidates=200,
            )
        )
    assert [c.player.display_name for c in candidates] == ["good@example.com"]


def _brute_force_find_group(caller, caller_req, candidates):
    need = (2 if caller_req.play_type == PlayType.SINGLES else 4) - 1
    members = [(c.player, c.request) for c in candidates]
    members.sort(key=lambda m: (m[1].created_at, m[1].id))
    for combo in combinations(members, need):
        group = [(caller, caller_req), *combo]
        if group_is_valid(group, caller_req):
            return [player.id for player, _ in group]
    return None


def _make_candidate(
    idx: int,
    rank: int,
    gender: Gender,
    policy: GenderPolicy,
    starts: datetime,
    ends: datetime,
    now: datetime,
) -> MatchingCandidate:
    return MatchingCandidate(
        player=PlayerSummary(idx, f"U{idx}", rank, gender),
        request=MatchingRequestRecord(
            id=idx,
            user_id=idx,
            venue_id=1,
            starts_at=starts,
            ends_at=ends,
            play_type=PlayType.DOUBLES,
            proposed_fee_male_vnd=50000,
            proposed_fee_female_vnd=40000,
            budget_max_vnd=60000,
            gender_policy=policy,
            status=MatchingStatus.ACTIVE,
            closed_reason=None,
            created_at=now + timedelta(milliseconds=idx),
            closed_at=None,
        ),
    )


def _sample_caller(
    starts: datetime,
    ends: datetime,
    now: datetime,
) -> tuple[PlayerSummary, MatchingRequestRecord]:
    caller = PlayerSummary(1, "Caller", 10, Gender.MALE)
    caller_req = MatchingRequestRecord(
        id=1,
        user_id=1,
        venue_id=1,
        starts_at=starts,
        ends_at=ends,
        play_type=PlayType.DOUBLES,
        proposed_fee_male_vnd=50000,
        proposed_fee_female_vnd=40000,
        budget_max_vnd=60000,
        gender_policy=GenderPolicy.ANY,
        status=MatchingStatus.ACTIVE,
        closed_reason=None,
        created_at=now,
        closed_at=None,
    )
    return caller, caller_req


def _unsolvable_candidates(
    starts: datetime,
    ends: datetime,
    now: datetime,
    *,
    count: int = 200,
) -> list[MatchingCandidate]:
    # Nhóm 8 người đầu xung đột chéo giữa chênh lệch rank (8 vs 12) và giới tính
    # (MALE_ONLY vs FEMALE) nên không ghép đủ 4 người; phần còn lại lệch rank quá biên.
    conflict_prefix = [
        _make_candidate(2, 8, Gender.MALE, GenderPolicy.MALE_ONLY, starts, ends, now),
        _make_candidate(3, 8, Gender.MALE, GenderPolicy.MALE_ONLY, starts, ends, now),
        _make_candidate(4, 8, Gender.FEMALE, GenderPolicy.ANY, starts, ends, now),
        _make_candidate(5, 8, Gender.FEMALE, GenderPolicy.ANY, starts, ends, now),
        _make_candidate(6, 12, Gender.MALE, GenderPolicy.MALE_ONLY, starts, ends, now),
        _make_candidate(7, 12, Gender.MALE, GenderPolicy.MALE_ONLY, starts, ends, now),
        _make_candidate(8, 12, Gender.FEMALE, GenderPolicy.ANY, starts, ends, now),
        _make_candidate(9, 12, Gender.FEMALE, GenderPolicy.ANY, starts, ends, now),
    ]
    tail = [
        _make_candidate(i, 15, Gender.MALE, GenderPolicy.ANY, starts, ends, now)
        for i in range(10, 2 + count)
    ]
    return (conflict_prefix + tail)[:count]


def test_find_group_matches_brute_force_on_random_inputs() -> None:
    now = datetime(2030, 11, 1, 10, tzinfo=timezone.utc)
    starts = now + timedelta(hours=4)
    ends = starts + timedelta(hours=2)

    rng = random.Random(42)
    policies = [GenderPolicy.ANY, GenderPolicy.MALE_ONLY, GenderPolicy.FEMALE_ONLY]
    genders = [Gender.MALE, Gender.FEMALE]

    for trial in range(40):
        caller = PlayerSummary(1, "Caller", rng.randint(5, 13), rng.choice(genders))
        caller_req = MatchingRequestRecord(
            id=1,
            user_id=1,
            venue_id=1,
            starts_at=starts,
            ends_at=ends,
            play_type=PlayType.DOUBLES,
            proposed_fee_male_vnd=50000,
            proposed_fee_female_vnd=40000,
            budget_max_vnd=60000,
            gender_policy=rng.choice(policies),
            status=MatchingStatus.ACTIVE,
            closed_reason=None,
            created_at=now,
            closed_at=None,
        )
        candidates = []
        for idx in range(2, 16):
            candidates.append(
                MatchingCandidate(
                    player=PlayerSummary(idx, f"P{idx}", rng.randint(5, 13), rng.choice(genders)),
                    request=MatchingRequestRecord(
                        id=idx,
                        user_id=idx,
                        venue_id=1,
                        starts_at=starts,
                        ends_at=ends,
                        play_type=PlayType.DOUBLES,
                        proposed_fee_male_vnd=50000,
                        proposed_fee_female_vnd=40000,
                        budget_max_vnd=rng.choice([30000, 50000, 70000]),
                        gender_policy=rng.choice(policies),
                        status=MatchingStatus.ACTIVE,
                        closed_reason=None,
                        created_at=now + timedelta(seconds=trial + idx),
                        closed_at=None,
                    ),
                )
            )
        expected = _brute_force_find_group(caller, caller_req, candidates)
        actual = find_group(caller, caller_req, candidates)
        assert ([m.id for m in actual.members] if actual else None) == expected


def test_find_group_finds_valid_group_at_end_of_200_candidates() -> None:
    now = datetime(2030, 11, 1, 10, tzinfo=timezone.utc)
    starts = now + timedelta(hours=4)
    ends = starts + timedelta(hours=2)
    caller, caller_req = _sample_caller(starts, ends, now)

    prefix = [
        _make_candidate(2, 8, Gender.MALE, GenderPolicy.MALE_ONLY, starts, ends, now),
        _make_candidate(3, 8, Gender.MALE, GenderPolicy.MALE_ONLY, starts, ends, now),
        _make_candidate(4, 8, Gender.FEMALE, GenderPolicy.ANY, starts, ends, now),
        _make_candidate(5, 8, Gender.FEMALE, GenderPolicy.ANY, starts, ends, now),
        *[
            _make_candidate(i, 15, Gender.MALE, GenderPolicy.ANY, starts, ends, now)
            for i in range(6, 199)
        ],
    ]
    # Nhóm hợp lệ duy nhất là 3 ứng viên rank 11 cuối danh sách (không ghép được với rank 8 đầu).
    candidates = prefix + [
        _make_candidate(idx, 11, Gender.MALE, GenderPolicy.ANY, starts, ends, now)
        for idx in (199, 200, 201)
    ]

    t0 = time.perf_counter()
    result = find_group(caller, caller_req, candidates)
    assert result is not None
    assert [member.id for member in result.members] == [1, 199, 200, 201]
    assert (time.perf_counter() - t0) < 0.2


def test_find_group_returns_none_fast_on_200_unsolvable_candidates() -> None:
    now = datetime(2030, 11, 1, 10, tzinfo=timezone.utc)
    starts = now + timedelta(hours=4)
    ends = starts + timedelta(hours=2)
    caller, caller_req = _sample_caller(starts, ends, now)

    unsolvable = _unsolvable_candidates(starts, ends, now, count=200)

    t0 = time.perf_counter()
    assert find_group(caller, caller_req, unsolvable) is None
    assert (time.perf_counter() - t0) < 0.2
