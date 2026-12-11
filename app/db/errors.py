import sqlite3

from sqlalchemy.exc import DBAPIError


def is_database_busy(error: DBAPIError) -> bool:
    """Recognize SQLite busy and PostgreSQL lock/deadlock errors."""
    original_error = error.orig
    code = getattr(original_error, "sqlite_errorcode", None)

    if isinstance(code, int):
        # Mã mở rộng giữ mã nhóm ở 8 bit thấp.
        primary_code = code & 0xFF
        if primary_code == sqlite3.SQLITE_BUSY:
            return True

    sqlstate = getattr(original_error, "sqlstate", None)
    if sqlstate is None:
        # psycopg2 exposes SQLSTATE as pgcode.
        sqlstate = getattr(original_error, "pgcode", None)

    return sqlstate in {"55P03", "40P01"}
