#!/usr/bin/env bash
# Chuẩn bị PostgreSQL và Redis cục bộ trên Kaggle CPU Notebook để đo tải Pha 2.
set -euo pipefail

PG_USER="${POSTGRES_USER:-matchmate}"
PG_PASS="${POSTGRES_PASSWORD:-matchmate}"
PG_DB="${POSTGRES_DB:-matchmate}"

echo "=== 1. Cài đặt PostgreSQL và Redis (nếu chưa có) ==="
if ! command -v psql >/dev/null 2>&1 || ! command -v redis-server >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq postgresql postgresql-contrib redis-server >/dev/null
fi

echo "=== 2. Khởi động dịch vụ PostgreSQL và Redis ==="
service postgresql start
service redis-server start

echo "=== 3. Tạo user và database PostgreSQL (${PG_DB}) ==="
su - postgres -c "psql -v ON_ERROR_STOP=1" <<SQL
DO \$\$
BEGIN
   IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = '${PG_USER}') THEN
      CREATE ROLE ${PG_USER} LOGIN PASSWORD '${PG_PASS}';
   END IF;
END
\$\$;
SQL

if ! su - postgres -c "psql -tAc \"SELECT 1 FROM pg_database WHERE datname='${PG_DB}'\"" | grep -q 1; then
  su - postgres -c "createdb -O ${PG_USER} ${PG_DB}"
fi
su - postgres -c "psql -v ON_ERROR_STOP=1 -d ${PG_DB} -c \"ALTER SCHEMA public OWNER TO ${PG_USER};\""

echo "=== 4. Cấu hình giới hạn bộ nhớ Redis ==="
redis-cli CONFIG SET maxmemory 256mb >/dev/null
redis-cli CONFIG SET maxmemory-policy allkeys-lru >/dev/null

echo "=== 5. Kiểm tra kết nối ==="
pg_isready -h 127.0.0.1 -p 5432 -U "${PG_USER}" -d "${PG_DB}"
redis-cli ping

echo ""
echo "Sẵn sàng đo tải Pha 2 trên Kaggle CPU. Dùng các biến môi trường sau:"
echo "  export DATABASE_URL=postgresql+psycopg://${PG_USER}:${PG_PASS}@127.0.0.1:5432/${PG_DB}"
echo "  export REDIS_URL=redis://127.0.0.1:6379/0"
