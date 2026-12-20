"""Giữ Service/domain/contracts thuần Python theo đặc tả, không quét đồ thị phụ thuộc."""

import ast
from pathlib import Path


def test_business_modules_do_not_import_web_or_database():
    forbidden = {"fastapi", "starlette", "pydantic", "sqlalchemy", "sqlite3", "psycopg", "redis"}
    paths = [
        *Path("app/domain").glob("*.py"),
        *Path("app/features").rglob("*service.py"),
        *Path("app/features").rglob("*contracts.py"),
    ]
    for path in paths:
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            for name in names:
                assert name.split(".")[0] not in forbidden, (str(path), name)
                assert not name.startswith("app.db"), (str(path), name)
