"""Kịch bản tranh chấp cao: nhiều người cùng xin, duyệt và rút trên cùng một nhóm nhỏ kèo."""

import os
import random

from locust import between, task
from locust_read import AuthenticatedUser

JOIN_CONFLICT_CODES = frozenset(
    {
        "SESSION_FULL",
        "PARTICIPATION_ALREADY_EXISTS",
        "TIME_CONFLICT",
        "SESSION_CANCELLED",
    }
)
DECISION_CONFLICT_CODES = frozenset(
    {
        "SESSION_FULL",
        "INVALID_STATE",
        "TIME_CONFLICT",
        "SESSION_CANCELLED",
    }
)
WITHDRAW_CONFLICT_CODES = frozenset(
    {
        "INVALID_STATE",
        "SESSION_CANCELLED",
    }
)


def classify_contention_response(
    status_code: int,
    data: dict | None,
    *,
    expected_status: int,
    allowed_409_codes: frozenset[str],
    required_fields: tuple[str, ...] = (),
) -> tuple[bool, str | None]:
    """Tách 409 nghiệp vụ hợp lệ khỏi lỗi hệ thống (503/5xx/contract sai)."""
    if status_code == 409:
        code = None
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            code = data["error"].get("code")
        if code in allowed_409_codes:
            return True, None
        return False, f"Unexpected_409_{code}"

    if status_code != expected_status:
        return False, f"HTTP_{status_code}"

    if not isinstance(data, dict) or any(field not in data for field in required_fields):
        return False, "Response thiếu field theo contract"

    return True, None


class ContentionUser(AuthenticatedUser):
    wait_time = between(0.5, 1.0)

    def on_start(self):
        state = self.environment.matchmate
        self.manifest = state["manifest"]
        index = next(state["index"])
        self.rng = random.Random(int(os.environ["MM_LOAD_SEED"]) + index)
        self.active_participations: dict[int, int] = {}

        contention = self.manifest["contention"]
        self.headers = self.login(contention["players"][index])

        host_map = state.setdefault("contention_hosts", {})
        sessions = contention["sessions"]
        if index < len(sessions):
            entry = sessions[index]
            host_map[entry["session_id"]] = self.login(entry["host"])

        state["ready"] += 1
        if state["ready"] == int(os.environ["MM_LOAD_USERS"]):
            state["all_ready"].set()
        state["release"].wait()

    def _request_contention(
        self,
        method: str,
        path: str,
        *,
        expected_status: int,
        allowed_409_codes: frozenset[str],
        required_fields: tuple[str, ...] = (),
        **kwargs,
    ) -> tuple[int, dict | None]:
        with self.client.request(
            method, path, catch_response=True, timeout=20, **kwargs
        ) as response:
            try:
                data = response.json()
            except ValueError:
                data = None

            ok, error_message = classify_contention_response(
                response.status_code,
                data,
                expected_status=expected_status,
                allowed_409_codes=allowed_409_codes,
                required_fields=required_fields,
            )
            if ok:
                if response.status_code == 409:
                    response.success()
                return response.status_code, data

            response.failure(error_message or f"HTTP_{response.status_code}")
            return response.status_code, None

    def _host_headers_for(self, session_id: int) -> dict[str, str] | None:
        state = getattr(self.environment, "matchmate", None)
        if state is not None:
            return state.get("contention_hosts", {}).get(session_id)
        return getattr(self, "host_headers", None)

    @task(4)
    def compete_join_or_withdraw(self):
        sessions = self.manifest["contention"]["sessions"]
        session_id = self.rng.choice(sessions)["session_id"]

        if session_id in self.active_participations:
            part_id = self.active_participations.pop(session_id)
            self._request_contention(
                "DELETE",
                f"/participations/{part_id}",
                name="/participations/{id}",
                headers=self.headers,
                expected_status=200,
                allowed_409_codes=WITHDRAW_CONFLICT_CODES,
                required_fields=("id", "status", "session"),
            )
            return

        status_code, data = self._request_contention(
            "POST",
            "/participations",
            name="/participations",
            headers=self.headers,
            json={"session_id": session_id},
            expected_status=201,
            allowed_409_codes=JOIN_CONFLICT_CODES,
            required_fields=("id", "status", "session"),
        )
        if status_code == 201 and data is not None:
            self.active_participations[session_id] = data["id"]

    @task(2)
    def host_approve_pending(self):
        sessions = self.manifest["contention"]["sessions"]
        session_id = self.rng.choice(sessions)["session_id"]
        host_headers = self._host_headers_for(session_id)
        if not host_headers:
            return

        detail = self.request_json(
            "GET",
            f"/sessions/{session_id}",
            name="/sessions/{id}",
            headers=host_headers,
            required_fields=("id", "management"),
        )
        if detail is None or not detail.get("management"):
            return

        pending = [
            item["id"]
            for item in detail["management"].get("participations", [])
            if item.get("status") == "PENDING"
        ]
        if not pending:
            return

        part_id = self.rng.choice(pending)
        self._request_contention(
            "POST",
            f"/participations/{part_id}/decision",
            name="/participations/{id}/decision",
            headers=host_headers,
            json={"decision": "APPROVE"},
            expected_status=200,
            allowed_409_codes=DECISION_CONFLICT_CODES,
            required_fields=("id", "status", "session"),
        )
