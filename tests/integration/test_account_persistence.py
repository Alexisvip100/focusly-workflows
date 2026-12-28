"""Signing up and deleting an account on the real Postgres, each checked from
another session: both used to answer success without committing, which mocks
can't show.

Opt-in, it writes temporary users to the database in DATABASE_URL:
    RUN_DB_TESTS=1 .venv/bin/python -m pytest tests/integration/test_account_persistence.py
"""

import os
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.models import Feedback, User
from app.modules.auth.services import auth_service as auth_module
from app.modules.auth.services.auth_service import AuthService
from app.modules.user.repository import UsersRepository
from app.modules.user.services.account_deletion_service import AccountDeletionService
from app.redis import cache

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(
        os.environ.get("RUN_DB_TESTS") != "1",
        reason="writes to the database: set RUN_DB_TESTS=1",
    ),
]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def world(monkeypatch):
    """A session factory on fresh connections, an unused email, and no cache:
    only what reached the database counts."""
    monkeypatch.setattr(cache, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(cache, "set", AsyncMock(return_value=True))
    monkeypatch.setattr(cache, "delete", AsyncMock(return_value=True))

    engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    email = f"persistence-test-{uuid.uuid4()}@example.com"
    yield factory, email
    async with factory() as session:
        ids = select(User.id).where(User.email == email)
        await session.execute(delete(Feedback).where(Feedback.userId.in_(ids)))
        await session.execute(delete(User).where(User.email == email))
        await session.commit()
    await engine.dispose()


async def saved_user(factory, email) -> User | None:
    async with factory() as session:
        result = await session.execute(select(User).where(User.email == email))
        return result.scalars().first()


def fake_google(monkeypatch, email, refresh_token):
    tokens = MagicMock(status_code=200)
    tokens.json.return_value = {"access_token": "at", "refresh_token": refresh_token}
    info = MagicMock(status_code=200)
    info.json.return_value = {"email": email, "name": "Test", "picture": None}
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.post = AsyncMock(return_value=tokens)
    client.get = AsyncMock(return_value=info)
    monkeypatch.setattr(auth_module.httpx, "AsyncClient", lambda **_: client)


async def test_magic_link_sign_up_is_saved(world):
    factory, email = world
    async with factory() as session:
        service = AuthService(session)
        result = await service.verify_magic_link_token(
            service.generate_magic_link_token(email)
        )

    user = await saved_user(factory, email)
    assert user is not None
    assert user.id == result["user"]["id"]


async def test_google_sign_up_and_new_refresh_token_are_saved(world, monkeypatch):
    factory, email = world
    for refresh_token in ("first", "second"):
        fake_google(monkeypatch, email, refresh_token)
        async with factory() as session:
            await AuthService(session).validate_google_token("code")

        user = await saved_user(factory, email)
        assert user is not None
        assert user.googleRefreshToken == refresh_token


async def add_account(factory, email) -> str:
    user_id = str(uuid.uuid4())
    async with factory() as session:
        session.add(User(id=user_id, email=email, name="Test"))
        session.add(Feedback(id=str(uuid.uuid4()), userId=user_id, score=5))
        await session.commit()
    return user_id


async def feedback_ids(factory, user_id) -> list[str]:
    async with factory() as session:
        result = await session.execute(
            select(Feedback.id).where(Feedback.userId == user_id)
        )
        return list(result.scalars().all())


def deletion_service(session) -> AccountDeletionService:
    service = AccountDeletionService(session)
    service._stop_calendar_sync = AsyncMock()
    service._delete_avatars = MagicMock()
    return service


async def test_deleted_account_is_gone_with_its_data(world):
    factory, email = world
    user_id = await add_account(factory, email)

    async with factory() as session:
        user = await UsersRepository(session).get_by_id(user_id)
        await deletion_service(session).delete_account(user)

    assert await saved_user(factory, email) is None
    assert await feedback_ids(factory, user_id) == []


async def test_failed_deletion_deletes_nothing(world, monkeypatch):
    factory, email = world
    user_id = await add_account(factory, email)
    monkeypatch.setattr(
        UsersRepository, "delete", AsyncMock(side_effect=RuntimeError("db down"))
    )

    async with factory() as session:
        user = await UsersRepository(session).get_by_id(user_id)
        with pytest.raises(RuntimeError):
            await deletion_service(session).delete_account(user)

    assert await saved_user(factory, email) is not None
    assert len(await feedback_ids(factory, user_id)) == 1
