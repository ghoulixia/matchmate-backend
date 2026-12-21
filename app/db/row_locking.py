from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import SessionModel, UserModel


def lock_user_rows(session: Session, user_ids: Iterable[int]) -> None:
    for user_id in sorted(set(user_ids)):
        session.scalar(
            select(UserModel)
            .where(UserModel.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )


def lock_session_row(session: Session, session_id: int) -> None:
    session.scalar(
        select(SessionModel)
        .where(SessionModel.id == session_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
