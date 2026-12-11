"""Kiểm thử /health/live, /health/ready, /metrics và MetricsRegistry."""

import app.db.session as db_session
from app.observability import MetricsRegistry, metrics_registry
from app.observability import router as observability_router


def test_metrics_registry_records_counts_percentiles_and_cache() -> None:
    registry = MetricsRegistry(window_size=5)
    for ms in (10.0, 20.0, 30.0, 40.0, 100.0):
        registry.record("GET", "/venues", 200, ms)
    registry.record("POST", "/sessions", 503, 5000.0)
    registry.record("POST", "/auth/login", 401, 15.0)
    registry.register_cache_stats_provider(lambda: (3, 1))

    snap = registry.snapshot()
    assert snap["total_requests"] == 7
    assert snap["errors"] == {"4xx": 1, "5xx": 1, "503": 1}
    assert snap["cache"] == {"hits": 3, "misses": 1, "hit_rate": 0.75}

    venues = snap["routes"]["GET /venues"]
    assert venues["count"] == 5
    assert venues["2xx"] == 5
    assert venues["p50_ms"] == 30.0
    assert venues["p95_ms"] == 100.0
    assert venues["p99_ms"] == 100.0
    assert venues["avg_ms"] == 40.0

    sessions = snap["routes"]["POST /sessions"]
    assert sessions["5xx"] == 1 and sessions["503"] == 1

    # Lỗi từ provider cache không được làm hỏng /metrics.
    def broken_provider() -> tuple[int, int]:
        raise RuntimeError("cache broken")

    registry.register_cache_stats_provider(broken_provider)
    assert registry.snapshot()["cache"] == {"hits": 0, "misses": 0, "hit_rate": 0.0}


def test_health_live_and_legacy_health(client) -> None:
    assert client.get("/health").json() == {"status": "ok"}
    response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "alive"}


def test_health_ready_ok_and_redis_disabled(client, db_engine, monkeypatch) -> None:
    monkeypatch.setattr(db_session, "engine", db_engine)
    monkeypatch.delenv("REDIS_URL", raising=False)

    response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"database": "ok", "redis": "disabled"},
    }


def test_health_ready_returns_200_when_redis_degraded(client, db_engine, monkeypatch) -> None:
    monkeypatch.setattr(db_session, "engine", db_engine)
    monkeypatch.setattr(observability_router, "default_redis_checker", lambda: "degraded")

    response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"database": "ok", "redis": "degraded"},
    }


def test_health_ready_returns_503_when_db_down(client, monkeypatch) -> None:
    monkeypatch.setattr(observability_router, "default_db_checker", lambda: False)
    monkeypatch.delenv("REDIS_URL", raising=False)

    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {"database": "error", "redis": "disabled"},
    }


def test_metrics_endpoint_tracks_api_traffic_and_normalizes_routes(
    client, db_engine, game_data, auth_headers, monkeypatch
) -> None:
    monkeypatch.setattr(db_session, "engine", db_engine)
    metrics_registry.reset()

    # Các endpoint kỹ thuật không làm nhiễu số liệu nghiệp vụ.
    assert client.get("/health").status_code == 200
    assert client.get("/health/live").status_code == 200
    assert client.get("/health/ready").status_code == 200

    assert client.get("/venues").status_code == 200
    detail = client.get(
        f"/sessions/{game_data['first']}",
        headers=auth_headers(game_data["host"]),
    )
    assert detail.status_code == 200

    metrics_response = client.get("/metrics")
    assert metrics_response.status_code == 200
    data = metrics_response.json()

    assert data["total_requests"] == 2
    assert "GET /venues" in data["routes"]
    assert "GET /sessions/{session_id}" in data["routes"]
    assert data["routes"]["GET /sessions/{session_id}"]["count"] == 1
    assert "/health" not in data["routes"]
    assert "/metrics" not in data["routes"]
