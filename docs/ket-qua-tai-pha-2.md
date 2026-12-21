# Kết quả Kiểm thử tải & Đối chiếu Before / After — Pha 2

Báo cáo này đối chiếu trực tiếp hiệu năng, độ ổn định và tính toàn vẹn dữ liệu giữa **Pha 1 (Before)** và **Pha 2 (After)** trên **cùng một cấu hình phần cứng cố định Kaggle CPU**.

---

## 1. Môi trường đo cố định & Phương pháp kiểm chứng

Mọi lượt đo đều lấy từ metadata thực tế trong `phase1/` (commit `fe71760` / `a05be09`) và `phase2/` (commit `d60aad3`):

| Thông số | Pha 1 (Before) | Pha 2 (After) |
|---|---|---|
| **Môi trường phần cứng** | Kaggle CPU (`environment=kaggle`) | Kaggle CPU (`environment=kaggle`) |
| **Giới hạn CPU / RAM (cgroup)** | 4 vCPU (`400000 100000`), 30 GiB RAM | 4 vCPU (`400000 100000`), 30 GiB RAM |
| **Python runtime** | `3.13.18` | `3.13.18` |
| **Kiến trúc triển khai** | SQLite (`BEGIN IMMEDIATE`), 1 worker, không cache | PostgreSQL 16 + Redis 7 (`256MB LRU`), 4 Uvicorn workers |
| **Quy trình mỗi lượt đo** | Barrier login → Warm-up 15s (dừng ngay nếu có lỗi) → Đo 60s → Kiểm 4 bất biến SQL | Giống hệt Pha 1; trước mỗi lượt reset sạch schema PostgreSQL + `FLUSHDB` Redis |

- **Kiểm thử tự động trên PostgreSQL 16 (Kaggle):** `python -m pytest -q` đạt **305 passed, 2 skipped, 0 failed** (2 ca skip là test riêng cú pháp `BEGIN IMMEDIATE` của SQLite).
- **Kịch bản đo (5 profile):**
  1. `read` (30 kèo): tìm kèo theo quận, xem chi tiết, xem kèo của tôi.
  2. `read_large` (**5.000 kèo**): kiểm chứng tác động của composite index + `accepted_count` + Redis cache khi bảng `sessions` lớn.
  3. `lifecycle`: luồng ghi trọn vòng đời (`POST /sessions` → `POST /participations` → `APPROVE` → `GET /sessions/{id}` → `withdraw`/`cancel`).
  4. `contention`: 10/50/100 người chơi đồng loạt tranh **5 kèo đôi** (kiểm tra khóa mức dòng và xử lý xung đột `409` hợp lệ).
  5. `matching`: 10/50/100 người dùng gửi `POST /matching/requests` tập trung vào 2 sân / 2 khung giờ có sẵn 40 ứng viên nền để ép tổ hợp $O(N^3)$.

---

## 2. Biểu đồ tổng quan Before vs After

### 2.1. Tổng hợp độ trễ p95 trên cả 5 kịch bản

![Tổng hợp p95 Before vs After](charts/p95_overview_before_after.png)

### 2.2. Luồng đọc (`read` 30 kèo & `read_large` 5.000 kèo)

![Độ trễ luồng đọc Before vs After](charts/read_latency_before_after.png)

### 2.3. Các kịch bản ghi nặng (`lifecycle`, `contention`, `matching`)

![Thông lượng bài tải ghi Before vs After](charts/write_throughput_before_after.png)

---

## 3. Bảng số liệu đối chiếu chi tiết Before vs After

> Đơn vị độ trễ: **ms**. Dấu `—` ở Pha 1 là các lượt không hoàn thành nổi cửa sổ đo 60s (dừng sớm ở login hoặc warm-up); số liệu thực tế trong log warm-up được ghi rõ ở cột Ghi chú.

### 3.1. Nhóm tải đọc (`read` và `read_large`)

| Profile | Users | Pha 1 Đủ 60s | Pha 2 Đủ 60s | RPS (P1 → P2) | p50 (P1 → P2) | p95 (P1 → P2) | p99 (P1 → P2) | Mức giảm p95 / p99 | Redis Cache Hit (P2) |
|---|---:|---|---|---:|---:|---:|---:|---|---:|
| `read` (30 kèo) | 10 | Có | **Có** | 6.68 → 6.65 | 11 → **7** | 19 → **15** | 26 → **21** | -21% / -19% | 86.4% |
| `read` (30 kèo) | 50 | Có | **Có** | 33.06 → 33.40 | 12 → **7** | 33 → **14** | 58 → **17** | **-58% (2.4×) / -71% (3.4×)** | 95.8% |
| `read` (30 kèo) | 100 | Có | **Có** | 65.34 → 66.49 | 27 → **7** | 120 → **15** | 170 → **20** | **-87.5% (8.0×) / -88.2% (8.5×)** | **96.8%** |
| `read_large` (5.000 kèo) | 10 | Có | **Có** | 6.56 → 6.64 | 28 → **9** | 41 → **24** | 76 → **27** | -41% / -64% | 82.4% |
| `read_large` (5.000 kèo) | 50 | Có | **Có** | 32.06 → 33.21 | 38 → **9** | 140 → **17** | 260 → **26** | **-87.9% (8.2×) / -90.0% (10.0×)** | **94.9%** |
| `read_large` (5.000 kèo) | 100 | *(không đo)* | **Có** | **66.15** | **10** | **18** | **28** | Giữ phẳng ở 100u trên 5.000 kèo | **96.2%** |

*(RPS của nhóm đọc bị chặn trên bởi `wait_time = between(1, 2)` của Locust: ~0.67 req/s mỗi user; giá trị cải thiện thể hiện rõ ở độ trễ đuôi p95/p99 giảm 8–10× và phẳng gần như tuyệt đối khi tải tăng gấp 10×.)*

### 3.2. Nhóm tải ghi nặng (`lifecycle`, `contention`, `matching`)

| Profile | Users | Pha 1 (Before) | Pha 2 Đủ 60s | Pha 2 RPS | Pha 2 p50 / p95 / p99 | Lỗi `5xx` / `503` (P2) | Xung đột `409` hợp lệ (P2) | 4 Bất biến SQL (P2) |
|---|---:|---|---|---:|---:|---:|---:|---|
| `lifecycle` | 10 | Đủ 60s: 27.49 RPS, p50=36, p95=**170**, p99=**470** | **Có** | **30.64** | **26 / 38 / 45** | **0 / 0** | 0 | **0 / 0 / 0 / 0** |
| `lifecycle` | 50 | **FAIL warm-up** (26 lỗi `503`, p95=**5.800**, max 10.280) | **Có** | **126.88** | **76 / 210 / 290** | **0 / 0** | 0 | **0 / 0 / 0 / 0** |
| `lifecycle` | 100 | **FAIL login** (6 lỗi timeout >20s, p95=**20.000**) | **Có** | **127.11** | **470 / 820 / 990** | **0 / 0** | 0 | **0 / 0 / 0 / 0** |
| `contention` | 10 | Đủ 60s: 15.30 RPS, p50=27, p95=**56**, p99=**80**, 174 `409` | **Có** | **15.97** | **22 / 34 / 42** | **0 / 0** | 210 | **0 / 0 / 0 / 0** |
| `contention` | 50 | **FAIL warm-up** (timeout `HTTP_0`, p95=**670**, max 3.348) | **Có** | **83.84** | **17 / 46 / 74** | **0 / 0** | 2.861 | **0 / 0 / 0 / 0** |
| `contention` | 100 | *(chưa vượt 50u)* | **Có** | **159.51** | **33 / 170 / 310** | **0 / 0** | **6.248** | **0 / 0 / 0 / 0** |
| `matching` | 10 | Đủ 60s: 9.51 RPS, p50=41, p95=**90**, p99=**130** | **Có** | **9.67** | **22 / 27 / 38** | **0 / 0** | 0 | **0 / 0 / 0 / 0** |
| `matching` | 50 | **FAIL warm-up** (12 lỗi `503`, p95=**4.600**, max 5.808) | **Có** | **48.90** | **26 / 39 / 55** | **0 / 0** | 0 | **0 / 0 / 0 / 0** |
| `matching` | 100 | *(chưa vượt 50u)* | **Có** | **96.19** | **37 / 82 / 120** | **0 / 0** | 0 | **0 / 0 / 0 / 0** |

---

## 4. Kiểm chứng khả năng chịu lỗi (Resilience — Docker Compose)

Ngoài 15 lượt tải trên Kaggle, hệ thống đã được diễn tập trực tiếp trên Docker Compose (`api` 4 workers + `postgres:16-alpine` + `redis:7-alpine`):

1. **Khi `redis` hoạt động bình thường:** `GET /health/ready` trả `200 {"status": "ready", "checks": {"database": "ok", "redis": "ok"}}`; 9 bước nghiệp vụ trong `scripts/demo.py` pass 100%; Redis tự tăng khóa phiên bản `mm:v:sessions:all` sau mỗi thao tác ghi (`create`, `approve`, `withdraw`, `cancel`).
2. **Khi ngắt đột ngột container `redis` (`docker compose stop redis`):**
   - `GET /health/ready` trả `200` với `"redis": "degraded"` (báo hiệu cảnh báo nhưng giữ dịch vụ phục vụ vì DB vẫn khỏe).
   - Sau 1 lần thất bại kích hoạt **Circuit Breaker (cooldown 5s)**, các request `GET /venues` và `GET /sessions` rơi thẳng về PostgreSQL và vẫn trả **`200 OK` trong `7.9 ms` – `30.7 ms`** (không bị treo timeout).
3. **Khi bật lại container `redis` (`docker compose start redis`):** `GET /health/ready` tự động trở về `"redis": "ok"` sau khi hết cửa sổ cooldown.

---

## 5. Phân tích nguyên nhân cải thiện (nối với các ADR)

1. **Luồng đọc giảm 8–10× p95/p99 (`120→15ms` ở `read 100u`, `140→17ms` ở `read_large 50u`):** nhờ **ADR-2** (Redis Cache-Aside đạt 95–97% hit rate) kết hợp **ADR-1** (bỏ correlated subquery `COUNT(*)` bằng cột `accepted_count` + composite index khi cache miss) và **ADR-3** (Pure ASGI JWT + user cache TTL giảm query thừa mỗi request).
2. **`lifecycle` vượt mốc 50u và 100u với 0 lỗi (từ sập hoàn toàn ở Pha 1):** nhờ **ADR-1** (PostgreSQL row locking thay global lock SQLite) + **ADR-3** (đưa Argon2 OWASP + Bulkhead ra ngoài DB transaction nên 200 tài khoản đăng nhập ở `lifecycle 100u` không bị timeout >20s) + **ADR-4** (4 workers tận dụng đủ 4 vCPU).
   - *Nhận xét về giới hạn phần cứng:* từ `lifecycle` 50u → 100u, thông lượng giữ mức bão hòa **~127 RPS** (p50 tăng `76 → 470 ms`) vì cả 4 Uvicorn workers + PostgreSQL + Redis + Locust cùng chia sẻ 4 vCPU trên 1 máy Kaggle — hệ thống đạt trần CPU nhưng vẫn ổn định 0 lỗi và 0 vi phạm bất biến.
3. **`contention` 100u đạt 159.5 RPS với 6.248 phản hồi `409` hợp lệ và 0 lỗi `5xx`/deadlock:** chứng minh trực tiếp **ADR-1** — khóa theo thứ tự cố định `users → sessions` trên PostgreSQL giữ tuyệt đối 4 bất biến (`over_capacity=0`, `accepted_overlap=0`, `active_in_cancelled=0`, `open_without_host=0`) ngay cả khi 100 người cùng chen vào 5 kèo đôi.
4. **`matching` 50u giảm p95 hơn 117× (`4.600ms` warm-up sập → `39ms` ổn định 60s) và lên tới 100u (`96.2 RPS`, p95 `82ms`):** nhờ **ADR-3** tách việc ghi yêu cầu (commit ngay) khỏi bước đọc & tìm nhóm $O(N^3)$, kết hợp đẩy điều kiện lọc `skill_level`/`gender` xuống SQL.
