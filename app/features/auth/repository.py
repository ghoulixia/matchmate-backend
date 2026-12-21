import sqlite3
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import UserModel
from app.domain.enums import Gender, rank_to_skill, skill_to_rank
from app.features.auth.contracts import (
    EmailAlreadyExistsError,
    NewUser,
    User,
    UserCredentials,
)


def to_user(model: UserModel) -> User:
    return User(
        id=model.id,
        email=model.email,
        display_name=model.display_name,
        skill_level=rank_to_skill(model.skill_level),
        gender=Gender(model.gender),
        created_at=model.created_at,
        updated_at=model.updated_at,
    )


def _is_duplicate_email_error(exc: IntegrityError) -> bool:
    orig = exc.orig
    if (
        getattr(orig, "sqlite_errorcode", None) == sqlite3.SQLITE_CONSTRAINT_UNIQUE
        and str(orig) == "UNIQUE constraint failed: users.email"
    ):
        return True

    if getattr(orig, "sqlstate", None) == "23505":
        diag = getattr(orig, "diag", None)
        constraint = getattr(diag, "constraint_name", None) or ""
        return "email" in constraint.lower() or "email" in str(orig).lower()

    return False


class SqlAlchemyUserRepository:
    def __init__(self, session_or_provider: Session | Callable[[], Session]) -> None:
        self._session_or_provider = session_or_provider

    @property
    def session(self) -> Session:
        if callable(self._session_or_provider):
            return self._session_or_provider()
        return self._session_or_provider

    def get_by_email(self, email: str) -> User | None:
        statement = select(UserModel).where(UserModel.email == email)
        model = self.session.scalar(statement)

        if model is None:
            return None

        return to_user(model)

    def get_credentials_by_email(
        self,
        email: str,
    ) -> UserCredentials | None:
        statement = select(UserModel).where(UserModel.email == email)
        model = self.session.scalar(statement)

        if model is None:
            return None

        return UserCredentials(
            user_id=model.id,
            password_hash=model.password_hash,
        )

    def create(self, data: NewUser) -> User:
        model = UserModel(
            email=data.email,
            password_hash=data.password_hash,
            display_name=data.display_name,
            skill_level=skill_to_rank(data.skill_level),
            gender=data.gender.value,
            created_at=data.created_at,
            updated_at=data.created_at,
        )

        session = self.session
        session.add(model)

        try:
            session.flush()
        except IntegrityError as exc:
            if _is_duplicate_email_error(exc):
                raise EmailAlreadyExistsError() from exc
            raise

        return to_user(model)

    def get_by_id(self, user_id: int) -> User | None:
        model = self.session.get(UserModel, user_id)
        if model is None:
            return None

        return to_user(model)
