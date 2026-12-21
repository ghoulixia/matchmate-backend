import os
import sqlite3

from sqlalchemy import Engine, create_engine, event, make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import QueuePool

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./app.db")


def create_db_engine(
    database_url: str,
    busy_timeout: int = 5000,
) -> Engine:
    """Create and configure a SQLite or PostgreSQL engine."""
    # Kiểm đúng kiểu int để loại cả True/False.
    if type(busy_timeout) is not int or busy_timeout < 0:
        raise ValueError("busy_timeout must be a non-negative integer")

    database_url_parts = make_url(database_url)

    if database_url_parts.get_backend_name() == "sqlite":
        engine = create_engine(
            database_url_parts,
            connect_args={"check_same_thread": False},
        )

        # PRAGMA áp dụng riêng cho từng connection, nên cấu hình ngay khi mở mới.
        @event.listens_for(engine, "connect")
        def configure_sqlite_connection(
            connection: sqlite3.Connection,
            _record: object,
        ) -> None:
            cursor = connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys = ON")
                # Thời gian chờ khóa ghi tính bằng mili giây, mặc định 5 giây.
                cursor.execute(f"PRAGMA busy_timeout = {busy_timeout}")
                if database_url_parts.database not in (None, "", ":memory:"):
                    cursor.execute("PRAGMA journal_mode = WAL")
            finally:
                cursor.close()

        return engine

    if database_url_parts.get_backend_name() == "postgresql":
        engine = create_engine(
            database_url_parts,
            poolclass=QueuePool,
            pool_size=5,
            max_overflow=5,
            pool_pre_ping=True,
            connect_args={"options": f"-c lock_timeout={busy_timeout}ms"},
        )

        return engine

    raise ValueError(f"Unsupported database dialect: {database_url_parts.get_backend_name()}")


engine = create_db_engine(
    DATABASE_URL, busy_timeout=int(os.getenv("SQLITE_BUSY_TIMEOUT_MS", "5000"))
)


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Tạo bộ cấp DB Session để repository sử dụng."""
    return sessionmaker(
        bind=engine,
        # Repository chủ động flush khi cần ghi dữ liệu.
        autoflush=False,
        # Giữ dữ liệu ORM đã nạp sau khi commit.
        expire_on_commit=False,
    )
