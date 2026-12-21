# MatchMate Backend (Pha 2 — Cải tiến Kiến trúc)

Backend REST API cho người chơi cầu lông: tìm sân và kèo theo quận, xin vào kèo và chờ host duyệt, hoặc gửi nhu cầu để nhận gợi ý ghép nhóm 2/4 người.

**Pha 2** (bài tập lớn môn Kiến trúc phần mềm — UET) cải tiến kiến trúc từ bản Pha 1 (SQLite + 1 worker) lên **PostgreSQL 16 + Redis 7 + 4 Uvicorn workers + Observability**, giữ nguyên 100% đặc tả API và luật kiến trúc sạch (`tests/test_architecture.py`).

## Tóm tắt cải tiến Pha 2 & Kết quả Kaggle CPU (4 vCPU, 30 GiB RAM)

| Hạng mục | Pha 1 (Before) | Pha 2 (After) | Tài liệu chi tiết |
|---|---|---|---|
| **CSDL & Đồng thời** | SQLite `BEGIN IMMEDIATE` (khóa ghi toàn cục) | PostgreSQL 16 + row lock `users → sessions` + `accepted_count` + composite indexes | [docs/kien-truc-pha-2.md](docs/kien-truc-pha-2.md) |
| **Tối ưu đọc & Cache** | Subquery `COUNT(*)`, không cache | Redis Cache-Aside (version key) + Circuit Breaker 5s fallback DB | [docs/kien-truc-pha-2.md](docs/kien-truc-pha-2.md) |
| **Xác thực & Ghép nhóm** | `BaseHTTPMiddleware`, Argon2 & matching $O(N^3)$ trong write lock | Pure ASGI JWT + user cache TTL, Argon2 OWASP Bulkhead ngoài UoW, matching 2 bước + SQL pushdown | [docs/kien-truc-pha-2.md](docs/kien-truc-pha-2.md) |
| **Luồng đọc (`read` 100u / `read_large` 5k kèo 50u)** | p95 `120 ms` / `140 ms` (p99 `260 ms`) | p95 **`15 ms` (8×)** / **`17 ms` (8.2×)**, Redis hit **95–97%** | [docs/ket-qua-tai-pha-2.md](docs/ket-qua-tai-pha-2.md) |
| **Luồng ghi nặng (`lifecycle` / `contention` / `matching` 50–100u)** | **FAIL toàn bộ ở 50–100u** (`503 DATABASE_BUSY`, login >20s, p95 4.6–5.8s) | **15/15 lượt đủ 60s, 0 lỗi `5xx`/`503`**, 4 bất biến SQL = `0` (`contention` 100u đạt **159.5 RPS** với 6.248 `409` hợp lệ) | [docs/ket-qua-tai-pha-2.md](docs/ket-qua-tai-pha-2.md) |

## API

Đặc tả đầy đủ ở [docs/openapi.json](docs/openapi.json) hoặc `/docs` (Swagger) khi chạy ứng dụng. Quy tắc nghiệp vụ và mã lỗi từng endpoint ở [docs/dac-ta.md](docs/dac-ta.md).

| Endpoint | Chức năng | Quyền |
|---|---|---|
| `POST /auth/register` | Đăng ký | Công khai |
| `POST /auth/login` | Đăng nhập, nhận JWT (có rate limit) | Công khai |
| `GET /venues` | Tìm sân (Cache-Aside) | Công khai |
| `GET /sessions` | Tìm kèo (`host_me=true` cần JWT; công khai có Cache-Aside) | Công khai |
| `POST /sessions` | Tạo kèo | JWT |
| `GET /sessions/{session_id}` | Xem chi tiết kèo | JWT |
| `DELETE /sessions/{session_id}` | Hủy kèo | Host |
| `POST /participations` | Xin tham gia | JWT |
| `POST /participations/{participation_id}/decision` | Duyệt hoặc từ chối | Host |
| `DELETE /participations/{participation_id}` | Rút lượt của mình | Chủ lượt |
| `POST /matching/requests` | Gợi ý ghép nhóm | JWT |
| `GET /health` | Kiểm tra tiến trình (tương thích Pha 1) | Công khai |
| `GET /health/live` | Liveness probe | Công khai |
| `GET /health/ready` | Readiness probe (kiểm `SELECT 1` DB & `PING` Redis) | Công khai |
| `GET /metrics` | Số liệu request, lỗi, p50/p95/p99 latency & tỉ lệ cache hit/miss | Công khai |

## Kiến trúc

Ba tầng: router (API), service (nghiệp vụ), repository (truy cập dữ liệu), chia thành các module `auth`, `discovery`, `sessions`, `cache`, `observability`.

- Service, domain và contracts không import `fastapi`, `starlette`, `pydantic`, `sqlalchemy`, `sqlite3`, `psycopg` hay `redis` (`tests/test_architecture.py` kiểm tự động).
- Chi tiết kiến trúc Pha 1 ở [docs/kien-truc.md](docs/kien-truc.md); kiến trúc nâng cấp, 4 ADR và đánh đổi Pha 2 ở [docs/kien-truc-pha-2.md](docs/kien-truc-pha-2.md).

## Chạy bằng Docker Compose (API 4 workers + PostgreSQL 16 + Redis 7)

Cần Docker, Docker Compose và Python 3 (để tạo file `.env`):

```bash
python3 -m scripts.init_env
docker compose build
docker compose run --rm api python -m scripts.seed
docker compose up -d
```

- Swagger UI: http://localhost:8000/docs
- Readiness & Metrics: http://localhost:8000/health/ready và http://localhost:8000/metrics
- Hướng dẫn chạy không dùng Docker, demo và kiểm thử tải ở [docs/cai-dat-va-tai.md](docs/cai-dat-va-tai.md).

```bash
python -m scripts.demo --step   # demo toàn luồng bằng HTTP thật
python -m pytest -q             # chạy toàn bộ unit & integration tests
```
