import os
from threading import BoundedSemaphore, Lock

from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher

from app.config import load_settings

# Cấu hình khuyến nghị của OWASP (19 MiB, 2 lượt, 1 luồng) tránh quá tải 4 vCPU.
_password_hash = PasswordHash(
    (
        Argon2Hasher(
            memory_cost=19456,
            time_cost=2,
            parallelism=1,
        ),
    )
)
_semaphore_lock = Lock()
_semaphores: dict[int, BoundedSemaphore] = {}


def _resolve_hash_concurrency() -> int:
    try:
        return load_settings().auth_hash_concurrency
    except ValueError:
        raw = int(os.environ.get("AUTH_HASH_CONCURRENCY", "4"))
        return max(1, raw)


def _get_hash_semaphore() -> BoundedSemaphore:
    limit = _resolve_hash_concurrency()
    with _semaphore_lock:
        sem = _semaphores.get(limit)
        if sem is None:
            sem = BoundedSemaphore(limit)
            _semaphores[limit] = sem
        return sem


def hash_password(password: str) -> str:
    with _get_hash_semaphore():
        return _password_hash.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    with _get_hash_semaphore():
        return _password_hash.verify(password, password_hash)


class Argon2PasswordHasher:
    def hash(self, password: str) -> str:
        return hash_password(password)

    def verify(self, password: str, password_hash: str) -> bool:
        return verify_password(password, password_hash)
