"""Kịch bản tải ghép nhóm: nhiều người gửi nhu cầu trùng sân và khung giờ."""

import os
import random

from locust import between, task
from locust_read import AuthenticatedUser

FEE_SCENARIOS = (
    (60_000, 40_000),
    (70_000, 50_000),
    (90_000, 90_000),
)


def validate_matching_response(data: dict) -> str | None:
    """Kiểm tra contract phản hồi của POST /matching/requests."""
    req = data.get("request")
    if not isinstance(req, dict) or req.get("status") != "ACTIVE":
        return "request thiếu hoặc không ở trạng thái ACTIVE"

    suggestion = data.get("suggestion")
    if suggestion is not None:
        if not isinstance(suggestion, dict):
            return "suggestion sai kiểu dữ liệu"
        if suggestion.get("requires_confirmation") is not True:
            return "suggestion thiếu requires_confirmation=true"
        members = suggestion.get("members")
        capacity = suggestion.get("capacity")
        if not isinstance(members, list) or len(members) != capacity:
            return "số lượng members trong suggestion không khớp capacity"

    return None


class MatchingUser(AuthenticatedUser):
    wait_time = between(0.5, 1.5)

    def on_start(self):
        state = self.environment.matchmate
        self.manifest = state["manifest"]
        index = next(state["index"])
        self.rng = random.Random(int(os.environ["MM_LOAD_SEED"]) + index)

        actor = self.manifest["matching"]["actors"][index]
        self.headers = self.login({"email": actor["email"], "password": actor["password"]})

        state["ready"] += 1
        if state["ready"] == int(os.environ["MM_LOAD_USERS"]):
            state["all_ready"].set()
        state["release"].wait()

    @task
    def submit_matching_request(self):
        matching = self.manifest["matching"]
        # Tập trung 75% lưu lượng vào sân/khung giờ nóng đầu tiên để tạo nhóm ứng viên đông.
        venue_id = (
            matching["venue_ids"][0]
            if self.rng.random() < 0.75 or len(matching["venue_ids"]) == 1
            else self.rng.choice(matching["venue_ids"][1:])
        )
        slot = (
            matching["slots"][0]
            if self.rng.random() < 0.75 or len(matching["slots"]) == 1
            else self.rng.choice(matching["slots"][1:])
        )
        fee_male, fee_female = self.rng.choice(FEE_SCENARIOS)
        budget = max(fee_male, fee_female)

        payload = {
            "venue_id": venue_id,
            "starts_at": slot["starts_at"],
            "ends_at": slot["ends_at"],
            "play_type": "DOUBLES",
            "proposed_fee_male_vnd": fee_male,
            "proposed_fee_female_vnd": fee_female,
            "budget_max_vnd": budget,
            "gender_policy": "ANY",
        }

        with self.client.request(
            "POST",
            "/matching/requests",
            name="/matching/requests",
            headers=self.headers,
            json=payload,
            catch_response=True,
            timeout=20,
        ) as response:
            if response.status_code != 201:
                response.failure(f"HTTP_{response.status_code}")
                return
            try:
                data = response.json()
            except ValueError:
                response.failure("Response không phải JSON")
                return
            if not isinstance(data, dict) or "request" not in data or "suggestion" not in data:
                response.failure("Response thiếu field theo contract")
                return
            error = validate_matching_response(data)
            if error is not None:
                response.failure(error)
