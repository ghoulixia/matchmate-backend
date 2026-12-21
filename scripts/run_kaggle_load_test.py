"""Runner kiểm thử tải trên Kaggle CPU (hỗ trợ cả chế độ Pha 1 và Pha 2)."""

import argparse
import csv
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

REQUIRED_ROUTES = {
    ("post", "/auth/register"),
    ("post", "/auth/login"),
    ("get", "/venues"),
    ("get", "/sessions"),
    ("post", "/sessions"),
    ("get", "/sessions/{session_id}"),
    ("delete", "/sessions/{session_id}"),
    ("post", "/participations"),
    ("post", "/participations/{participation_id}/decision"),
    ("delete", "/participations/{participation_id}"),
    ("post", "/matching/requests"),
}
SPAWN_RATES = {10: 2, 50: 5, 100: 10, 200: 20}
DEFAULT_LARGE_SESSIONS = 5000
CONTENTION_SESSIONS = 5
MATCHING_POOL_SIZE = 40
PROFILE_CONFIG = {
    "read": ("tests/load/locust_read.py", "ReadUser"),
    "read_large": ("tests/load/locust_read.py", "ReadUser"),
    "lifecycle": ("tests/load/locust_lifecycle.py", "LifecycleUser"),
    "contention": ("tests/load/locust_contention.py", "ContentionUser"),
    "matching": ("tests/load/locust_matching.py", "MatchingUser"),
}


def missing_routes(schema):
    paths = schema["paths"]
    return sorted(
        (method, path) for method, path in REQUIRED_ROUTES if method not in paths.get(path, {})
    )


def prepare_dataset(
    engine,
    users,
    now,
    *,
    session_count=30,
    include_contention=False,
    include_matching=False,
):
    from sqlalchemy import select

    from app.db.base import Base
    from app.db.models import (
        MatchingRequestModel,
        ParticipationModel,
        SessionModel,
        UserModel,
    )
    from app.db.session import create_session_factory
    from scripts.seed import seed_venue
    from scripts.seed_load_data import (
        N_SESSIONS,
        TEST_PASSWORD,
        build_session_specs,
        build_user_specs,
        create_sessions,
        get_venues,
        make_start_time,
        make_users,
    )

    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    has_accepted_count = hasattr(SessionModel, "accepted_count")
    with factory() as db:
        seed_venue(db)
        db.flush()
        venues = get_venues(db)
        host_count = N_SESSIONS if session_count == N_SESSIONS else max(N_SESSIONS, 100)
        specs = build_user_specs(
            extra_users=max(10, users - host_count),
            host_count=host_count,
        )
        readers = make_users(db, specs, now)
        session_specs = build_session_specs(specs, now, session_count=session_count)
        create_sessions(db, session_specs, venues, readers, now)
        shared_hash = readers[0].password_hash
        pairs = []
        for index in range(users):
            credentials = {}
            for role, gender in (("host", "MALE"), ("player", "FEMALE")):
                email = f"lifecycle_{index}_{role}@example.com"
                db.add(
                    UserModel(
                        email=email,
                        display_name=f"Load {index} {role}",
                        password_hash=shared_hash,
                        skill_level=9,
                        gender=gender,
                        created_at=now,
                        updated_at=now,
                    )
                )
                credentials[role] = {"email": email, "password": TEST_PASSWORD}
            pairs.append(credentials)

        contention_manifest = None
        if include_contention:
            contention_hosts = []
            for idx in range(CONTENTION_SESSIONS):
                host_email = f"contention_host_{idx}@example.com"
                host_model = UserModel(
                    email=host_email,
                    display_name=f"Contention Host {idx}",
                    password_hash=shared_hash,
                    skill_level=9,
                    gender="MALE",
                    created_at=now,
                    updated_at=now,
                )
                db.add(host_model)
                contention_hosts.append((host_model, host_email))
            db.flush()

            contention_sessions = []
            for idx, (host_model, host_email) in enumerate(contention_hosts):
                # Kèo 0 và 1 cố ý trùng khung giờ để kiểm khóa chồng lịch; kèo 2..4 lệch ngày.
                day_offset = 2 if idx < 2 else idx + 1
                starts_at = make_start_time(day_offset, 19, 30, now)
                ends_at = starts_at + timedelta(minutes=120)
                session_kwargs = {
                    "host_user_id": host_model.id,
                    "venue_id": venues[idx % len(venues)].id,
                    "title": f"[CONTENTION] Kèo tranh chấp {idx + 1}",
                    "notes": "Kèo dùng chung cho kịch bản tranh chấp cao",
                    "starts_at": starts_at,
                    "ends_at": ends_at,
                    "play_type": "DOUBLES",
                    "fee_male_vnd": 60_000,
                    "fee_female_vnd": 40_000,
                    "min_level": 1,
                    "max_level": 19,
                    "gender_policy": "ANY",
                    "status": "OPEN",
                    "created_at": now,
                    "cancelled_at": None,
                }
                if has_accepted_count:
                    session_kwargs["accepted_count"] = 1
                game = SessionModel(**session_kwargs)
                db.add(game)
                db.flush()
                db.add(
                    ParticipationModel(
                        user_id=host_model.id,
                        session_id=game.id,
                        status="ACCEPTED",
                        gender_at_join="MALE",
                        quoted_fee_vnd=60_000,
                        created_at=now,
                        decided_at=now,
                        cancelled_at=None,
                    )
                )
                contention_sessions.append(
                    {
                        "session_id": game.id,
                        "host": {"email": host_email, "password": TEST_PASSWORD},
                    }
                )

            contention_players = []
            for idx in range(users):
                player_email = f"contention_player_{idx}@example.com"
                db.add(
                    UserModel(
                        email=player_email,
                        display_name=f"Contention Player {idx}",
                        password_hash=shared_hash,
                        skill_level=9,
                        gender="FEMALE",
                        created_at=now,
                        updated_at=now,
                    )
                )
                contention_players.append({"email": player_email, "password": TEST_PASSWORD})

            contention_manifest = {
                "sessions": contention_sessions,
                "players": contention_players,
            }

        matching_manifest = None
        if include_matching:
            slot_starts = [
                make_start_time(2, 19, 30, now),
                make_start_time(3, 19, 30, now),
            ]
            slots = [
                {"starts_at": s.isoformat(), "ends_at": (s + timedelta(minutes=120)).isoformat()}
                for s in slot_starts
            ]
            target_venues = [venue.id for venue in venues[:2]]

            # Tạo sẵn nhóm ứng viên ACTIVE ở sân/khung giờ nóng để ép bài toán tổ hợp.
            pool_budgets = (30_000, 50_000, 60_000, 75_000)
            pool_users = []
            for idx in range(MATCHING_POOL_SIZE):
                pool_user = UserModel(
                    email=f"matching_pool_{idx}@example.com",
                    display_name=f"Match Pool {idx}",
                    password_hash=shared_hash,
                    skill_level=1 + (idx * 5) % 19,
                    gender="MALE" if idx % 2 == 0 else "FEMALE",
                    created_at=now,
                    updated_at=now,
                )
                db.add(pool_user)
                pool_users.append(pool_user)
            db.flush()

            for idx, pool_user in enumerate(pool_users):
                budget = pool_budgets[idx % len(pool_budgets)]
                db.add(
                    MatchingRequestModel(
                        user_id=pool_user.id,
                        venue_id=target_venues[0],
                        starts_at=slot_starts[0],
                        ends_at=slot_starts[0] + timedelta(minutes=120),
                        play_type="DOUBLES",
                        proposed_fee_male_vnd=min(60_000, budget),
                        proposed_fee_female_vnd=min(40_000, budget),
                        budget_max_vnd=budget,
                        gender_policy="ANY",
                        status="ACTIVE",
                        closed_reason=None,
                        created_at=now + timedelta(seconds=idx),
                        closed_at=None,
                    )
                )

            matching_actors = []
            for idx in range(users):
                actor_email = f"matching_actor_{idx}@example.com"
                gender = "MALE" if idx % 2 == 0 else "FEMALE"
                db.add(
                    UserModel(
                        email=actor_email,
                        display_name=f"Match Actor {idx}",
                        password_hash=shared_hash,
                        skill_level=1 + (idx * 3) % 19,
                        gender=gender,
                        created_at=now,
                        updated_at=now,
                    )
                )
                matching_actors.append(
                    {"email": actor_email, "password": TEST_PASSWORD, "gender": gender}
                )

            matching_manifest = {
                "actors": matching_actors,
                "venue_ids": target_venues,
                "slots": slots,
            }

        db.commit()
        manifest = {
            "read": [{"email": user.email, "password": TEST_PASSWORD} for user in readers[:users]],
            "pairs": pairs,
            "venue_ids": [venue.id for venue in venues],
            "district_codes": [venue.district_code for venue in venues],
            "session_ids": list(db.scalars(select(SessionModel.id).order_by(SessionModel.id))),
            "base_time": now.isoformat(),
            "seed_hash": hashlib.sha256(
                json.dumps(
                    {"users": specs, "sessions": session_specs}, default=str, sort_keys=True
                ).encode()
            ).hexdigest(),
        }
        if contention_manifest is not None:
            manifest["contention"] = contention_manifest
        if matching_manifest is not None:
            manifest["matching"] = matching_manifest
        return manifest


def check_invariants(engine):
    statements = {
        "over_capacity": """SELECT COUNT(*) FROM (
            SELECT s.id FROM sessions s JOIN participations p ON p.session_id=s.id
            WHERE p.status='ACCEPTED' GROUP BY s.id,s.play_type
            HAVING COUNT(*) > CASE s.play_type WHEN 'SINGLES' THEN 2 ELSE 4 END) AS over_cap""",
        "accepted_overlap": """SELECT COUNT(*) FROM participations p
            JOIN participations q ON p.user_id=q.user_id AND p.id<q.id
            JOIN sessions s ON s.id=p.session_id JOIN sessions t ON t.id=q.session_id
            WHERE p.status='ACCEPTED' AND q.status='ACCEPTED'
            AND s.starts_at<t.ends_at AND t.starts_at<s.ends_at""",
        "active_in_cancelled": """SELECT COUNT(*) FROM sessions s
            JOIN participations p ON p.session_id=s.id WHERE s.status='CANCELLED'
            AND p.status IN ('PENDING','ACCEPTED')""",
        "open_without_host": """SELECT COUNT(*) FROM sessions s WHERE s.status='OPEN'
            AND NOT EXISTS (SELECT 1 FROM participations p WHERE p.session_id=s.id
            AND p.user_id=s.host_user_id AND p.status='ACCEPTED')""",
    }
    with engine.connect() as connection:
        return {
            key: connection.exec_driver_sql(sql).scalar_one() for key, sql in statements.items()
        }


def infer_db_backend(database_url: str) -> str:
    if database_url.startswith("sqlite"):
        return "sqlite"
    if database_url.startswith("postgresql"):
        return "postgresql"
    return "other"


def resolve_runtime_config(
    mode: str,
    *,
    workers: int | None = None,
    database_url: str | None = None,
    redis_url: str | None = None,
) -> tuple[int, str | None, str]:
    """Xác định số worker, DATABASE_URL và REDIS_URL theo chế độ đo."""
    if mode not in ("phase1", "phase2"):
        raise ValueError(f"mode không hợp lệ: {mode}")

    default_workers = 1 if mode == "phase1" else 4
    resolved_workers = workers if workers is not None else default_workers
    if resolved_workers <= 0:
        raise ValueError("workers phải lớn hơn 0")

    if mode == "phase1":
        return resolved_workers, database_url, ""

    resolved_db = (
        database_url if database_url is not None else os.getenv("DATABASE_URL", "").strip()
    )
    if not resolved_db:
        raise ValueError(
            "Chế độ phase2 cần DATABASE_URL (ví dụ postgresql+psycopg://...) qua --database-url "
            "hoặc biến môi trường DATABASE_URL."
        )
    resolved_redis = redis_url if redis_url is not None else os.getenv("REDIS_URL", "").strip()
    return resolved_workers, resolved_db, resolved_redis


def reset_database(engine) -> None:
    """Xóa và tạo lại toàn bộ bảng để mỗi lượt đo PostgreSQL bắt đầu sạch."""
    from app.db.base import Base

    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)


def flush_redis(redis_url: str) -> bool:
    """Xóa sạch Redis DB trước mỗi lượt đo để tránh nhiễu cache từ lượt trước."""
    if not redis_url:
        return False
    import redis  # type: ignore[import-not-found]

    client = redis.Redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
    try:
        client.flushdb()
        return True
    finally:
        client.close()


def fetch_metrics_snapshot(base_url: str) -> dict | None:
    """Đọc /metrics trước khi tắt server; bỏ qua nếu bản Pha 1 chưa có endpoint này."""
    try:
        with urlopen(base_url + "/metrics", timeout=2) as response:
            if response.status == 200:
                return json.loads(response.read().decode("utf-8"))
    except (URLError, TimeoutError, ValueError):
        return None
    return None


def run_case(
    profile,
    users,
    output,
    seed,
    *,
    sessions_count=None,
    mode="phase1",
    workers=None,
    database_url=None,
    redis_url=None,
):
    from app.db.session import create_db_engine

    resolved_workers, configured_db_url, resolved_redis_url = resolve_runtime_config(
        mode,
        workers=workers,
        database_url=database_url,
        redis_url=redis_url,
    )
    resolved_sessions = (
        sessions_count
        if sessions_count is not None
        else (DEFAULT_LARGE_SESSIONS if profile == "read_large" else 30)
    )
    prefix = output / f"locust-{profile}-{users}u"
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory(prefix="matchmate-load-") as temporary:
        temporary = Path(temporary)
        active_db_url = configured_db_url or f"sqlite:///{temporary / 'load.db'}"
        db_backend = infer_db_backend(active_db_url)
        engine = create_db_engine(active_db_url)
        if db_backend != "sqlite":
            reset_database(engine)
        if resolved_redis_url:
            flush_redis(resolved_redis_url)
        manifest = prepare_dataset(
            engine,
            users,
            now,
            session_count=resolved_sessions,
            include_contention=(profile == "contention"),
            include_matching=(profile == "matching"),
        )
        encoded = json.dumps(manifest, sort_keys=True)
        manifest_path = temporary / "actors.json"
        manifest_path.write_text(encoded)
        manifest_path.chmod(0o600)
        timing_path = temporary / "timing.json"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"
        env = os.environ | {
            "DATABASE_URL": active_db_url,
            "REDIS_URL": resolved_redis_url,
            "UVICORN_WORKERS": str(resolved_workers),
            "LOGIN_RATE_LIMIT_PER_MIN": os.environ.get("LOGIN_RATE_LIMIT_PER_MIN", "0"),
            "JWT_SECRET_KEY": secrets.token_urlsafe(48),
            "MM_LOAD_MANIFEST": str(manifest_path),
            "MM_LOAD_TIMING": str(timing_path),
            "MM_LOAD_USERS": str(users),
            "MM_LOAD_SEED": str(seed),
        }
        workload, user_class = PROFILE_CONFIG[profile]
        runtime_metrics = None
        with prefix.with_suffix(".log").open("w") as log:
            server = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--workers",
                    str(resolved_workers),
                    "--no-access-log",
                ],
                env=env,
                stdout=log,
                stderr=log,
            )
            exit_code = 124
            try:
                deadline = time.monotonic() + 20
                while True:
                    try:
                        with urlopen(base_url + "/health", timeout=1) as response:
                            if response.status == 200:
                                break
                    except (URLError, TimeoutError):
                        if server.poll() is not None or time.monotonic() >= deadline:
                            raise RuntimeError(
                                f"Server không khởi động; xem {prefix}.log"
                            ) from None
                        time.sleep(0.1)
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "locust",
                        "-f",
                        workload,
                        "--headless",
                        "--host",
                        base_url,
                        "--users",
                        str(users),
                        "--spawn-rate",
                        str(SPAWN_RATES.get(users, max(1, users // 10))),
                        "--html",
                        f"{prefix}-report.html",
                        "--csv",
                        str(prefix),
                        user_class,
                    ],
                    env=env,
                    stdout=log,
                    stderr=log,
                    timeout=220,
                )
                exit_code = result.returncode
                runtime_metrics = fetch_metrics_snapshot(base_url)
            except subprocess.TimeoutExpired:
                pass  # metadata giữ exit_code=124 và không công nhận cửa sổ đo chưa hoàn tất
            finally:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
                engine.dispose()
        metadata = (
            json.loads(timing_path.read_text())
            if timing_path.exists()
            else {
                "measurement_complete": False,
                "errors": {},
            }
        )
        actor_accounts = (
            users * 2
            if profile == "lifecycle"
            else (users + CONTENTION_SESSIONS if profile == "contention" else users)
        )
        metadata.update(
            mode=mode,
            profile=profile,
            virtual_users=users,
            actor_accounts=actor_accounts,
            sessions_count=resolved_sessions,
            spawn_rate=SPAWN_RATES.get(users, max(1, users // 10)),
            workers=resolved_workers,
            db_backend=db_backend,
            cache_enabled=bool(resolved_redis_url),
            runtime_metrics=runtime_metrics,
            exit_code=exit_code,
            sqlite_busy_timeout_ms=int(env.get("SQLITE_BUSY_TIMEOUT_MS", "5000")),
            commit=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
            python=sys.version,
            sqlite=sqlite3.sqlite_version,
            cpu_count=os.cpu_count(),
            environment="kaggle" if Path("/kaggle/working").exists() else "local",
            resource_limits={
                name: Path(path).read_text().strip() if Path(path).exists() else None
                for name, path in {
                    "cpu_max": "/sys/fs/cgroup/cpu.max",
                    "memory_max": "/sys/fs/cgroup/memory.max",
                }.items()
            },
            dependencies={
                name: importlib.metadata.version(name)
                for name in ("fastapi", "SQLAlchemy", "locust", "uvicorn", "pydantic", "PyJWT")
            },
            dataset_sha256=hashlib.sha256(encoded.encode()).hexdigest(),
            base_time=manifest["base_time"],
            random_seed=seed,
            invariants=check_invariants(engine),
        )
        engine.dispose()
        stats = Path(f"{prefix}_stats.csv")
        metadata["aggregate"] = {}
        if stats.exists() and metadata["measurement_complete"]:
            with stats.open() as stream:
                metadata["aggregate"] = next(
                    (row for row in csv.DictReader(stream) if row["Name"] == "Aggregated"), {}
                )
        Path(f"{prefix}-metadata.json").write_text(json.dumps(metadata, indent=2))
        return metadata


def resolve_profiles(profile: str) -> tuple[str, ...]:
    if profile == "full":
        return ("read", "lifecycle")
    if profile == "phase2_extra":
        return ("read_large", "contention", "matching")
    if profile == "all":
        return ("read", "lifecycle", "read_large", "contention", "matching")
    return (profile,)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--profile",
        choices=(
            "full",
            "read",
            "lifecycle",
            "read_large",
            "contention",
            "matching",
            "phase2_extra",
            "all",
        ),
        default="full",
    )
    parser.add_argument(
        "--users", type=int, nargs="+", choices=(10, 50, 100, 200), default=[10, 50, 100]
    )
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--mode", choices=("phase1", "phase2"), default="phase1")
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--sessions-count", type=int, default=None)
    parser.add_argument("--database-url", type=str, default=None)
    parser.add_argument("--redis-url", type=str, default=None)
    args = parser.parse_args()
    from app.main import app

    missing = missing_routes(app.openapi())
    if missing:
        print(
            "Chưa chạy tải nghiệp vụ; còn thiếu: "
            + ", ".join(f"{m.upper()} {p}" for m, p in missing)
        )
        return 2
    if importlib.util.find_spec("locust") is None:
        print("Cần cài: python -m pip install -r requirements-load.txt")
        return 2
    output = Path("artifacts").resolve()
    output.mkdir(exist_ok=True)
    profiles = resolve_profiles(args.profile)
    use_extra_kwargs = (
        args.mode != "phase1"
        or args.sessions_count is not None
        or args.workers is not None
        or args.database_url is not None
        or args.redis_url is not None
    )
    results = []
    for profile in profiles:
        for users in args.users:
            print(f"Chạy {profile} ({args.mode}): {users} virtual users", flush=True)
            if not use_extra_kwargs:
                results.append(run_case(profile, users, output, args.seed))
            else:
                results.append(
                    run_case(
                        profile,
                        users,
                        output,
                        args.seed,
                        sessions_count=args.sessions_count,
                        mode=args.mode,
                        workers=args.workers,
                        database_url=args.database_url,
                        redis_url=args.redis_url,
                    )
                )
    rows = [
        "# Kết quả tải",
        "",
        "Số đo lấy từ artifacts của từng lượt; latency tính bằng ms.",
        "Nghiệm thu Kaggle CPU dùng các lượt environment=kaggle trong metadata.",
        "",
        "| Profile | Môi trường | Users | Đủ 60s | RPS | p50 | p95 | p99 | "
        "5xx | BUSY | 409 | Invariant |",
        "|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for item in results:
        stats, errors = item["aggregate"], item["errors"]
        error_counts = [
            errors.get(code, 0) if item["measurement_complete"] else "n/a"
            for code in ("5xx", "DATABASE_BUSY", "409")
        ]
        rows.append(
            f"| {item['profile']} | {item['environment']} | {item['virtual_users']} | "
            f"{item['measurement_complete']} | "
            f"{stats.get('Requests/s', 'n/a')} | {stats.get('50%', 'n/a')} | "
            f"{stats.get('95%', 'n/a')} | {stats.get('99%', 'n/a')} | "
            f"{' | '.join(map(str, error_counts))} | {item['invariants']} |"
        )
    (output / "summary.md").write_text("\n".join(rows) + "\n", encoding="utf-8")
    return int(
        any(
            not item["measurement_complete"]
            or item["exit_code"]
            or any(item["invariants"].values())
            for item in results
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
