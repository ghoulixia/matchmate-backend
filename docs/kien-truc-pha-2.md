# Kiến trúc Pha 2 — Cải tiến Hiệu năng, Đồng thời & Độ tin cậy (MatchMate Backend)

Tài liệu này mô tả tổng thể quá trình nâng cấp kiến trúc **MatchMate Backend** từ Pha 1 (Modular Monolith + SQLite + 1 worker) lên Pha 2, giữ nguyên **100% đặc tả REST API**, mã lỗi nghiệp vụ và ranh giới kiến trúc sạch ([tests/test_architecture.py](../tests/test_architecture.py)).

---

## 1. Bối cảnh & 4 nút cổ chai đo được từ Pha 1

Qua kiểm thử tải trực tiếp bản gốc Pha 1 (commit `fe71760`) trên **Kaggle CPU (4 vCPU, 30 GiB RAM)**, nhóm xác định 4 nút cổ chai cốt lõi:

1. **Khóa ghi toàn cục của SQLite + 1 Uvicorn worker:** mọi giao dịch ghi đều dùng `BEGIN IMMEDIATE`, chặn toàn bộ luồng ghi kể cả khi thao tác trên kèo và người chơi khác nhau. Hệ quả: `lifecycle` 50 users dừng sớm với **26 lỗi `503 DATABASE_BUSY`** (p95 = `5.800 ms`), `contention` 50 users timeout ngay warm-up.
2. **Truy vấn đọc tốn kém khi dữ liệu lớn:** `GET /sessions` chạy correlated subquery `COUNT(*)` lặp lại để tính chỗ trống, thiếu composite index và chưa có cache. Khi tăng dữ liệu từ 30 lên **5.000 kèo** (`read_large` 50u), p95 tăng **4.2×** (`33 → 140 ms`), p99 tăng **4.5×** (`58 → 260 ms`).
3. **Nghẽn CPU & DB ở luồng xác thực:** `Argon2` mặc định (64 MiB / 4 luồng) chạy bên trong giao dịch DB, `Settings` đọc `.env` lặp lại và `JwtMiddleware` (dùng `BaseHTTPMiddleware`) truy vấn DB ở mọi request. Ở `lifecycle` 100 users, `/auth/login` timeout quá `20 giây` (6 lỗi `HTTP_0`).
4. **Thuật toán ghép nhóm $O(N^3)$ chạy trong khóa ghi:** `POST /matching/requests` duyệt tổ hợp ứng viên trước khi `commit()`, kéo dài thời gian giữ khóa ghi. Ở `matching` 50 users, hệ thống dừng ở warm-up với **12 lỗi `503 DATABASE_BUSY`** (p95 = `4.600 ms`).

---

## 2. Sơ đồ kiến trúc AS-IS (Pha 1) vs TO-BE (Pha 2)

### AS-IS (Pha 1)

```mermaid
flowchart LR
    C["Client / Locust"] --> U["FastAPI + Uvicorn (1 worker)"]
    U --> M["BaseHTTPMiddleware JWT\n(Query DB mỗi request)"]
    M --> S["Routers / Services\n(Argon2 & Matching O(N³) trong write lock)"]
    S --> DB[("SQLite file\nBEGIN IMMEDIATE - Global Write Lock")]
```

### TO-BE (Pha 2)

```mermaid
flowchart LR
    C["Client / Locust"] --> U["FastAPI + Uvicorn (4 workers)\nDocker Compose"]
    U --> OBS["Pure ASGI MetricsMiddleware\n(/health/live, /health/ready, /metrics)"]
    OBS --> JWT["Pure ASGI JwtMiddleware\n(In-memory User Cache TTL)"]
    JWT --> AUTH["Auth Service\nArgon2 OWASP + Bulkhead\n(ngoài DB transaction) + Rate Limit"]
    JWT --> DISC["Discovery & Matching Service\nCache-Aside + accepted_count\n+ Matching 2 bước + SQL Pushdown"]
    JWT --> SESS["Session & Participation Service\nValidate trước UoW + Row Lock\n(users → sessions) + Cache Invalidation"]

    DISC <-->|"Hit ~95-97%\nCircuit Breaker 5s"| REDIS[("Redis 7\nmaxmemory 256MB LRU")]
    AUTH -->|"Rate limit counter"| REDIS
    SESS -.->|"Bump version key\nsau commit"| REDIS

    AUTH --> PG[("PostgreSQL 16\nQueuePool + Row Locking\n+ Composite Indexes")]
    DISC -->|"Fallback khi miss / Redis lỗi"| PG
    SESS --> PG
```

---

## 3. Mục tiêu thuộc tính chất lượng (Quality Attributes)

| Thuộc tính | Mục tiêu Pha 2 | Cách kiểm chứng |
|---|---|---|
| **Concurrency & Integrity** | Ghi đồng thời không khóa toàn cục; giữ **4 bất biến SQL = 0** (`over_capacity`, `accepted_overlap`, `active_in_cancelled`, `open_without_host`). | 305/305 `pytest` trên PostgreSQL 16 (gồm concurrency tests) + `contention`/`lifecycle` 100u trên Kaggle. |
| **Latency & Throughput** | Giảm sâu p95/p99 luồng đọc cả trên 5.000 kèo; `lifecycle`, `contention`, `matching` chạy trọn 60s ở 50–100u với **0 lỗi `5xx`/`503`**. | Benchmark Kaggle CPU Before vs After cùng phần cứng ([ket-qua-tai-pha-2.md](ket-qua-tai-pha-2.md)). |
| **Resilience & Availability** | Redis lỗi không làm chết API (tự hạ cấp xuống DB); cô lập tải CPU Argon2; sẵn sàng readiness probe. | Diễn tập `docker compose stop redis` + unit test Circuit Breaker + `/health/ready`. |
| **Maintainability** | Giữ nguyên cấu trúc 3 tầng & Ports/Adapters; domain/service không phụ thuộc FastAPI, SQLAlchemy, psycopg hay Redis. | `tests/test_architecture.py` + `ruff check` + `ruff format`. |

---

## 4. Các quyết định kiến trúc (ADRs) & Phân tích đánh đổi

### ADR-1: Chuyển sang PostgreSQL 16 + Khóa mức dòng theo thứ tự cố định (`users → sessions`) + `accepted_count`

- **Lý do chọn:** Giữ mô hình Modular Monolith (không tách Microservices gây phức tạp giao dịch phân tán), giải quyết tận gốc khóa ghi toàn cục bằng MVCC + `SELECT ... FOR UPDATE` đúng các bản ghi liên quan.
- **Chi tiết cài đặt:**
  - [app/db/session.py](../app/db/session.py): hỗ trợ song song SQLite (unit test cục bộ nhanh, bật `WAL`) và PostgreSQL (`QueuePool`, `pool_pre_ping=True`, `lock_timeout`).
  - [app/db/row_locking.py](../app/db/row_locking.py): mọi thao tác ghi liên quan đến kèo/lượt tham gia khóa theo **thứ tự cố định `users` (sắp xếp theo ID tăng dần) trước, `sessions` sau** để loại trừ deadlock vòng tròn khi 2 host duyệt cùng 1 người chơi vào 2 kèo chồng giờ.
  - [app/db/models.py](../app/db/models.py): bổ sung cột phi chuẩn hóa `sessions.accepted_count` (`CHECK >= 0`, cập nhật nguyên tử trong cùng transaction), 2 partial unique index `postgresql_where`, và 3 composite index (`sessions(status, starts_at, venue_id)`, `sessions(host_user_id, starts_at)`, `venues(is_active, district_code)`).
  - [app/db/errors.py](../app/db/errors.py) & [app/features/sessions/participation_repository.py](../app/features/sessions/participation_repository.py): map chuẩn lỗi PostgreSQL `55P03`/`40P01` → `503 DATABASE_BUSY` và `23505` (`uq_participations_active`) → `409 PARTICIPATION_ALREADY_EXISTS`.
  - [app/features/sessions/session_router.py](../app/features/sessions/session_router.py): chuyển mở transaction vào `SessionService` để request sai body trả `422` ngay mà không chạm khóa DB.
- **Đánh đổi (Trade-offs):**
  - Thêm dịch vụ PostgreSQL để vận hành thay vì 1 file SQLite đơn lẻ.
  - Phi chuẩn hóa `accepted_count` buộc mọi luồng ghi (`create`, `approve`, `withdraw`, `cancel`) phải duy trì đồng bộ cột này (đã được bảo vệ bởi `CHECK` constraint, unit test và kiểm tra bất biến sau mọi lượt tải).

---

### ADR-2: Redis Cache-Aside theo Version Key + Graceful Degradation với Circuit Breaker

- **Lý do chọn:** Luồng tìm sân (`GET /venues`) và tìm kèo công khai (`GET /sessions?host_me=false`) có tỉ lệ đọc lặp lại cao; cần giảm tải DB nhưng không được làm hệ thống phụ thuộc cứng vào Redis.
- **Chi tiết cài đặt:**
  - [app/cache/redis_cache.py](../app/cache/redis_cache.py), [app/cache/null_cache.py](../app/cache/null_cache.py), [app/cache/factory.py](../app/cache/factory.py): tự động dùng `NullCache` khi `REDIS_URL` trống; cấu hình Redis với `--maxmemory 256mb --maxmemory-policy allkeys-lru`.
  - **Version-based invalidation:** thay vì quét `KEYS`/`SCAN` để xóa cache khi dữ liệu đổi, mỗi namespace (`venues`, `sessions:all`, `sessions:d:{district}`) giữ 1 khóa phiên bản `mm:v:*`. Sau khi `uow.commit()` thành công ở tầng sessions ([session_router.py](../app/features/sessions/session_router.py), [participation_dependencies.py](../app/features/sessions/participation_dependencies.py)), hệ thống gọi `CacheInvalidator.invalidate_sessions()` tăng version trong $O(1)$. Không cache truy vấn cá nhân `host_me=true`.
  - **Circuit Breaker (cooldown 5s, timeout 0.3s):** phát hiện trong quá trình diễn tập rút Redis — nếu không ngắt mạch, mỗi request gọi 3–4 lệnh Redis sẽ chờ timeout nhiều giây. Khi Redis lỗi 1 lần, `RedisCache` mở mạch 5 giây và rơi thẳng xuống PostgreSQL trong vài mili giây, sau đó tự hồi phục khi Redis bật lại.
- **Đánh đổi (Trade-offs):**
  - Tăng độ phức tạp nhất quán (eventual consistency ngắn trong cửa sổ TTL `15s` nếu có ghi ngoài luồng ứng dụng).
  - Redis chết sẽ đẩy toàn bộ tải đọc về PostgreSQL (vẫn chịu tải tốt nhờ composite index + `accepted_count`).

---

### ADR-3: Tối ưu Xác thực (Pure ASGI JWT + Argon2 OWASP Bulkhead) & Tách Matching 2 bước

- **Lý do chọn:** Tách hoàn toàn tác vụ nặng CPU khỏi DB transaction và giảm chi phí xử lý trên từng HTTP request.
- **Chi tiết cài đặt:**
  - [app/features/auth/middleware.py](../app/features/auth/middleware.py) & [app/config.py](../app/config.py): cache `Settings` trong RAM; viết lại `JwtMiddleware` bằng **Pure ASGI** (loại bỏ chi phí `BaseHTTPMiddleware`) kèm cache user theo TTL ngắn để tránh query DB trên mọi request đã đăng nhập.
  - [app/features/auth/security.py](../app/features/auth/security.py), [app/features/auth/service.py](../app/features/auth/service.py), [app/features/auth/rate_limiter.py](../app/features/auth/rate_limiter.py): điều chỉnh Argon2 theo khuyến nghị tối thiểu OWASP (`memory_cost=19456` ~19 MiB, `time_cost=2`, `parallelism=1`) thay cho 64 MiB / 4 luồng; chạy `hash()`/`verify()` **bên ngoài DB transaction** và giới hạn đồng thời bằng `BoundedSemaphore` (`AUTH_HASH_CONCURRENCY=4` — Bulkhead pattern); bổ sung `LoginRateLimiter` qua Redis/memory.
  - [app/features/discovery/service.py](../app/features/discovery/service.py) & [app/features/discovery/repository.py](../app/features/discovery/repository.py): tách `POST /matching/requests` thành **2 bước** — Bước 1 (`uow.write()` ngắn) đóng yêu cầu cũ, lưu yêu cầu mới và `commit()` ngay; Bước 2 (`uow.read()`) lọc ứng viên ngay từ SQL (`|skill_level - caller| <= 2`, tương thích giới tính, giới hạn ứng viên) rồi chạy `find_group()` ngoài khóa ghi.
- **Đánh đổi (Trade-offs):**
  - User cache theo TTL ngắn khiến thay đổi hồ sơ người dùng ở middleware có độ trễ tối đa bằng TTL (nhưng các luồng ghi nhạy cảm như tạo kèo/duyệt lượt luôn đọc lại `users` trực tiếp từ DB trong transaction nên vẫn tuyệt đối chính xác).
  - Giảm tham số Argon2 xuống ngưỡng OWASP tiêu chuẩn đánh đổi một phần độ cứng brute-force ngoại tuyến để hệ thống không bị tự DoS khi 100 người đăng nhập đồng thời trên máy 4 vCPU.
  - Tách matching 2 bước nghĩa là nếu bước gợi ý gặp lỗi sau khi bước 1 đã commit thì yêu cầu mới vẫn được lưu (đúng nghiệp vụ vì gợi ý là kết quả tức thời không bắt buộc có ngay).

---

### ADR-4: Đa tiến trình Uvicorn (4 workers), Docker Compose 3 dịch vụ & Observability

- **Lý do chọn:** 1 worker Python không khai thác được 4 vCPU do GIL; đồng thời cần endpoint giám sát tách biệt liveness/readiness và đo lường latency/cache ngay trong ứng dụng.
- **Chi tiết cài đặt:**
  - [Dockerfile](../Dockerfile) & [compose.yaml](../compose.yaml): chạy Uvicorn với `${UVICORN_WORKERS:-4}`; đóng gói 3 container `api`, `postgres`, `redis` có healthcheck (`pg_isready`, `redis-cli ping`, `/health`) và thứ tự khởi động `condition: service_healthy`.
  - [app/observability/](../app/observability/): Pure ASGI `MetricsMiddleware` + ring buffer 1.000 mẫu tính `p50`/`p95`/`p99` theo route; giữ nguyên `GET /health` (`{"status": "ok"}`), bổ sung `GET /health/live`, `GET /health/ready` (`SELECT 1` trên DB + `PING` trên Redis; DB lỗi trả `503`, Redis lỗi đánh dấu `"degraded"` nhưng vẫn `200`) và `GET /metrics` (gồm `cache.hits`, `cache.misses`, `cache.hit_rate`).
- **Đánh đổi (Trade-offs):**
  - Bộ đếm `/metrics` lưu trong bộ nhớ riêng từng worker (trong môi trường 4 workers, mỗi worker báo cáo số liệu của tiến trình mình). Muốn tổng hợp xuyên worker trong production sẽ nâng cấp lên Prometheus multiprocess hoặc OpenTelemetry Collector.

---

## 5. Hướng mở rộng tiếp theo (ngoài phạm vi 2 tuần Pha 2)

- **Schema Migration (Alembic):** thay `Base.metadata.create_all()` bằng versioned migration khi triển khai lâu dài có dữ liệu thật.
- **Reverse Proxy & TLS (Nginx/Caddy):** chấm dứt HTTPS, giới hạn kích thước body, chặn `/metrics` từ mạng công cộng và chia tải ngang nhiều bản sao API.
- **Distributed Tracing & Centralized Metrics:** đẩy metrics/trace ra Prometheus + Grafana thay cho in-memory per-worker.
