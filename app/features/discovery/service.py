import hashlib
import json
from dataclasses import replace
from datetime import datetime
from typing import Any

from app.domain.enums import (
    CloseReason,
    DisplayStatus,
    Gender,
    GenderPolicy,
    PlayType,
    SessionStatus,
)
from app.domain.errors import DomainError
from app.domain.ports import CacheBackend, Clock, UnitOfWork
from app.domain.time_rules import is_valid_time_window
from app.features.discovery.contracts import (
    CreateMatchingInput,
    DiscoveryRepository,
    MatchingCandidate,
    MatchingFilter,
    MatchingRepository,
    MatchingRequestRecord,
    MatchingResult,
    MatchingSuggestion,
    Page,
    PlayerSummary,
    SessionFilter,
    SessionRecord,
    SuggestedMember,
    VenueFilter,
    VenueRecord,
)

CAPACITY = {PlayType.SINGLES: 2, PlayType.DOUBLES: 4}
MAX_RANK_SPREAD = 2
MAX_MATCHING_CANDIDATES = 200


def policy_allows(policy: GenderPolicy, gender: Gender) -> bool:
    if policy == GenderPolicy.ANY:
        return True
    if policy == GenderPolicy.MALE_ONLY:
        return gender == Gender.MALE
    return gender == Gender.FEMALE


def fee_for(gender: Gender, fee_male_vnd: int, fee_female_vnd: int) -> int:
    return fee_male_vnd if gender == Gender.MALE else fee_female_vnd


def group_is_valid(
    members: list[tuple[PlayerSummary, MatchingRequestRecord]],
    caller_request: MatchingRequestRecord,
) -> bool:
    if not members:
        return False

    users = [user for user, _ in members]

    for user in users:
        if user.gender not in (Gender.MALE, Gender.FEMALE):
            return False

    ranks = [user.skill_level for user in users]
    if max(ranks) - min(ranks) > MAX_RANK_SPREAD:
        return False

    requests = [request for _, request in members]
    for request in requests:
        for user in users:
            if not policy_allows(request.gender_policy, user.gender):
                return False

    for user, request in members:
        fee = fee_for(
            user.gender,
            caller_request.proposed_fee_male_vnd,
            caller_request.proposed_fee_female_vnd,
        )
        if fee > request.budget_max_vnd:
            return False

    return True


def find_group(
    caller: PlayerSummary,
    caller_request: MatchingRequestRecord,
    candidates: list[MatchingCandidate],
) -> MatchingSuggestion | None:
    if caller.gender not in (Gender.MALE, Gender.FEMALE):
        return None
    if not policy_allows(caller_request.gender_policy, caller.gender):
        return None
    caller_fee = fee_for(
        caller.gender,
        caller_request.proposed_fee_male_vnd,
        caller_request.proposed_fee_female_vnd,
    )
    if caller_fee > caller_request.budget_max_vnd:
        return None

    capacity = CAPACITY[caller_request.play_type]
    need = capacity - 1

    # Lọc trước các ứng viên tương thích trực tiếp với caller để giảm kích thước tìm kiếm.
    compatible: list[tuple[PlayerSummary, MatchingRequestRecord]] = []
    for candidate in candidates:
        player = candidate.player
        req = candidate.request
        if player.gender not in (Gender.MALE, Gender.FEMALE):
            continue
        if abs(player.skill_level - caller.skill_level) > MAX_RANK_SPREAD:
            continue
        if not policy_allows(caller_request.gender_policy, player.gender):
            continue
        if not policy_allows(req.gender_policy, caller.gender):
            continue
        fee = fee_for(
            player.gender,
            caller_request.proposed_fee_male_vnd,
            caller_request.proposed_fee_female_vnd,
        )
        if fee > req.budget_max_vnd:
            continue
        compatible.append((player, req))

    compatible.sort(key=lambda item: (item[1].created_at, item[1].id))
    if len(compatible) < need:
        return None

    caller_member = (caller, caller_request)
    if need == 1:
        return build_suggestion([caller_member, compatible[0]], caller_request, capacity)

    caller_has_male = caller.gender == Gender.MALE
    caller_has_female = caller.gender == Gender.FEMALE
    if caller_request.gender_policy == GenderPolicy.MALE_ONLY:
        caller_required_gender: Gender | None = Gender.MALE
    elif caller_request.gender_policy == GenderPolicy.FEMALE_ONLY:
        caller_required_gender = Gender.FEMALE
    else:
        caller_required_gender = None

    dead_states: set[tuple[int, int, int, int, bool, bool, Gender | None]] = set()
    chosen: list[tuple[PlayerSummary, MatchingRequestRecord]] = []

    def dfs(
        start: int,
        remaining: int,
        min_rank: int,
        max_rank: int,
        has_male: bool,
        has_female: bool,
        required_gender: Gender | None,
    ) -> bool:
        if remaining == 0:
            return True
        if len(compatible) - start < remaining:
            return False
        state = (start, remaining, min_rank, max_rank, has_male, has_female, required_gender)
        if state in dead_states:
            return False

        for idx in range(start, len(compatible) - remaining + 1):
            player, req = compatible[idx]
            new_min = min(min_rank, player.skill_level)
            new_max = max(max_rank, player.skill_level)
            if new_max - new_min > MAX_RANK_SPREAD:
                continue

            if required_gender is not None and player.gender != required_gender:
                continue

            next_has_male = has_male or player.gender == Gender.MALE
            next_has_female = has_female or player.gender == Gender.FEMALE
            if req.gender_policy == GenderPolicy.MALE_ONLY:
                if next_has_female or required_gender == Gender.FEMALE:
                    continue
                next_required: Gender | None = Gender.MALE
            elif req.gender_policy == GenderPolicy.FEMALE_ONLY:
                if next_has_male or required_gender == Gender.MALE:
                    continue
                next_required = Gender.FEMALE
            else:
                next_required = required_gender

            chosen.append((player, req))
            if dfs(
                idx + 1,
                remaining - 1,
                new_min,
                new_max,
                next_has_male,
                next_has_female,
                next_required,
            ):
                return True
            chosen.pop()

        dead_states.add(state)
        return False

    if dfs(
        0,
        need,
        caller.skill_level,
        caller.skill_level,
        caller_has_male,
        caller_has_female,
        caller_required_gender,
    ):
        return build_suggestion([caller_member, *chosen], caller_request, capacity)
    return None


def build_suggestion(
    group: list[tuple[PlayerSummary, MatchingRequestRecord]],
    caller_request: MatchingRequestRecord,
    capacity: int,
) -> MatchingSuggestion:
    members = [
        SuggestedMember(
            id=player.id,
            display_name=player.display_name,
            skill_level=player.skill_level,
            gender=player.gender,
            estimated_fee_vnd=fee_for(
                player.gender,
                caller_request.proposed_fee_male_vnd,
                caller_request.proposed_fee_female_vnd,
            ),
        )
        for player, _ in group
    ]
    return MatchingSuggestion(
        venue_id=caller_request.venue_id,
        play_type=caller_request.play_type,
        capacity=capacity,
        starts_at=caller_request.starts_at,
        ends_at=caller_request.ends_at,
        proposed_fee_male_vnd=caller_request.proposed_fee_male_vnd,
        proposed_fee_female_vnd=caller_request.proposed_fee_female_vnd,
        members=members,
        requires_confirmation=True,
    )


def _venue_to_dict(venue: VenueRecord) -> dict[str, Any]:
    return {
        "id": venue.id,
        "name": venue.name,
        "address": venue.address,
        "district_code": venue.district_code,
        "is_active": venue.is_active,
    }


def _venue_from_dict(data: dict[str, Any]) -> VenueRecord:
    return VenueRecord(
        id=data["id"],
        name=data["name"],
        address=data["address"],
        district_code=data["district_code"],
        is_active=data["is_active"],
    )


def _player_to_dict(player: PlayerSummary) -> dict[str, Any]:
    return {
        "id": player.id,
        "display_name": player.display_name,
        "skill_level": player.skill_level,
        "gender": player.gender.value,
    }


def _player_from_dict(data: dict[str, Any]) -> PlayerSummary:
    return PlayerSummary(
        id=data["id"],
        display_name=data["display_name"],
        skill_level=data["skill_level"],
        gender=Gender(data["gender"]),
    )


def _session_to_dict(record: SessionRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "host": _player_to_dict(record.host),
        "venue": _venue_to_dict(record.venue),
        "title": record.title,
        "notes": record.notes,
        "starts_at": record.starts_at.isoformat(),
        "ends_at": record.ends_at.isoformat(),
        "play_type": record.play_type.value,
        "fee_male_vnd": record.fee_male_vnd,
        "fee_female_vnd": record.fee_female_vnd,
        "min_level": record.min_level,
        "max_level": record.max_level,
        "gender_policy": record.gender_policy.value,
        "status": record.status.value,
        "capacity": record.capacity,
        "accepted_count": record.accepted_count,
        "remaining_capacity": record.remaining_capacity,
        "display_status": record.display_status.value,
    }


def _session_from_dict(data: dict[str, Any]) -> SessionRecord:
    return SessionRecord(
        id=data["id"],
        host=_player_from_dict(data["host"]),
        venue=_venue_from_dict(data["venue"]),
        title=data["title"],
        notes=data["notes"],
        starts_at=datetime.fromisoformat(data["starts_at"]),
        ends_at=datetime.fromisoformat(data["ends_at"]),
        play_type=PlayType(data["play_type"]),
        fee_male_vnd=data["fee_male_vnd"],
        fee_female_vnd=data["fee_female_vnd"],
        min_level=data["min_level"],
        max_level=data["max_level"],
        gender_policy=GenderPolicy(data["gender_policy"]),
        status=SessionStatus(data["status"]),
        capacity=data["capacity"],
        accepted_count=data["accepted_count"],
        remaining_capacity=data["remaining_capacity"],
        display_status=DisplayStatus(data["display_status"]),
    )


def _session_filter_hash(filt: SessionFilter) -> str:
    payload = {
        "district_code": filt.district_code,
        "venue_id": filt.venue_id,
        "play_type": filt.play_type.value if filt.play_type is not None else None,
        "available_from": filt.available_from.isoformat() if filt.available_from else None,
        "available_to": filt.available_to.isoformat() if filt.available_to else None,
        "skill_level": filt.skill_level,
        "gender": filt.gender.value if filt.gender is not None else None,
        "max_fee_vnd": filt.max_fee_vnd,
        "only_available": filt.only_available,
        "only_listable": filt.only_listable,
        "limit": filt.limit,
        "offset": filt.offset,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:32]


class DiscoveryService:
    def __init__(
        self,
        uow: UnitOfWork,
        clock: Clock,
        discovery_repo: DiscoveryRepository,
        matching_repo: MatchingRepository,
        cache: CacheBackend | None = None,
        venues_ttl: int = 300,
        sessions_ttl: int = 15,
    ) -> None:
        self._uow = uow
        self._clock = clock
        self._discovery = discovery_repo
        self._matching = matching_repo
        self._cache = cache
        self._venues_ttl = venues_ttl
        self._sessions_ttl = sessions_ttl

    def search_venues(self, filt: VenueFilter) -> Page[VenueRecord]:
        if self._cache is not None and self._venues_ttl > 0:
            version = self._cache.get_version("venues")
            district = filt.district_code or "*"
            cache_key = f"mm:venues:v{version}:{district}:{filt.limit}:{filt.offset}"
            raw = self._cache.get(cache_key)
            if raw is not None:
                try:
                    data = json.loads(raw)
                    return Page(
                        items=[_venue_from_dict(item) for item in data["items"]],
                        total=data["total"],
                        limit=data["limit"],
                        offset=data["offset"],
                    )
                except (KeyError, TypeError, ValueError):
                    pass

            with self._uow.read():
                page = self._discovery.find_venues(filt)

            serialized = json.dumps(
                {
                    "items": [_venue_to_dict(item) for item in page.items],
                    "total": page.total,
                    "limit": page.limit,
                    "offset": page.offset,
                },
                separators=(",", ":"),
            )
            self._cache.set(cache_key, serialized, self._venues_ttl)
            return page

        with self._uow.read():
            return self._discovery.find_venues(filt)

    def search_sessions(self, filt: SessionFilter, viewer_id: int | None) -> Page[SessionRecord]:
        if filt.host_me and viewer_id is None:
            raise DomainError(
                "UNAUTHORIZED",
                "Đăng nhập để xem các kèo của bạn.",
            )

        # Không cache truy vấn cá nhân host_me=true để chủ kèo luôn thấy thay đổi ngay.
        if not filt.host_me and self._cache is not None and self._sessions_ttl > 0:
            global_ver = self._cache.get_version("sessions:all")
            district_ver = (
                self._cache.get_version(f"sessions:d:{filt.district_code}")
                if filt.district_code
                else 0
            )
            cache_key = f"mm:sessions:v{global_ver}.{district_ver}:{_session_filter_hash(filt)}"
            raw = self._cache.get(cache_key)
            if raw is not None:
                try:
                    data = json.loads(raw)
                    return Page(
                        items=[_session_from_dict(item) for item in data["items"]],
                        total=data["total"],
                        limit=data["limit"],
                        offset=data["offset"],
                    )
                except (KeyError, TypeError, ValueError):
                    pass

            with self._uow.read():
                now = self._clock.now()
                page = self._discovery.find_sessions(replace(filt, now=now, host_user_id=None))

            serialized = json.dumps(
                {
                    "items": [_session_to_dict(item) for item in page.items],
                    "total": page.total,
                    "limit": page.limit,
                    "offset": page.offset,
                },
                separators=(",", ":"),
            )
            self._cache.set(cache_key, serialized, self._sessions_ttl)
            return page

        with self._uow.read():
            now = self._clock.now()

            if filt.host_me:
                filt = replace(
                    filt,
                    now=now,
                    host_user_id=viewer_id,
                    only_listable=False,
                    only_available=False,
                )
            else:
                filt = replace(filt, now=now, host_user_id=None)
            return self._discovery.find_sessions(filt)

    def create_matching_request(
        self, actor_user_id: int, data: CreateMatchingInput
    ) -> MatchingResult:
        with self._uow.write():
            now = self._clock.now()
            caller = self._matching.get_user(actor_user_id)

            if caller is None:
                raise DomainError("UNAUTHORIZED", "Tài khoản không tồn tại")

            if caller.gender not in (Gender.MALE, Gender.FEMALE):
                raise DomainError("PROFILE_INCOMPLETE", "Hồ sơ chưa có giới tính")

            venue = self._matching.get_venue(data.venue_id)
            if venue is None:
                raise DomainError("VENUE_NOT_FOUND", "Không tìm thấy sân")

            if not venue.is_active:
                raise DomainError("VENUE_INACTIVE", "Sân không hoạt động")

            if not is_valid_time_window(data.starts_at, data.ends_at, now):
                raise DomainError("INVALID_TIME_WINDOW", "Thời gian không hợp lệ")

            if not policy_allows(data.gender_policy, caller.gender):
                raise DomainError("ELIGIBILITY_MISMATCH", "Hồ sơ không đáp ứng policy giới tính")

            my_fee = fee_for(
                caller.gender,
                data.proposed_fee_male_vnd,
                data.proposed_fee_female_vnd,
            )
            if my_fee > data.budget_max_vnd:
                raise DomainError("VALIDATION_ERROR", "Phí đề xuất vượt ngân sách của bạn")

            if self._matching.has_accepted_overlap(actor_user_id, data.starts_at, data.ends_at):
                raise DomainError("TIME_CONFLICT", "Đã có lịch ACCEPTED chồng giờ")

            self._matching.close_active_for_user(actor_user_id, CloseReason.REPLACED, now)
            created = self._matching.create(data, actor_user_id, now)
            self._uow.commit()

        # Truy vấn ứng viên và tìm tổ hợp ngoài khóa ghi để không giữ lock trong lúc tính toán.
        with self._uow.read():
            read_now = self._clock.now()
            candidates = self._matching.candidates(
                MatchingFilter(
                    venue_id=data.venue_id,
                    play_type=data.play_type,
                    starts_at=data.starts_at,
                    ends_at=data.ends_at,
                    exclude_user_id=actor_user_id,
                    now=read_now,
                    caller_skill_level=caller.skill_level,
                    caller_gender=caller.gender,
                    caller_gender_policy=data.gender_policy,
                    proposed_fee_male_vnd=data.proposed_fee_male_vnd,
                    proposed_fee_female_vnd=data.proposed_fee_female_vnd,
                    max_candidates=MAX_MATCHING_CANDIDATES,
                )
            )
        suggestion = find_group(caller, created, candidates)
        return MatchingResult(request=created, suggestion=suggestion)
