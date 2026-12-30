"""transaction_scope on the real Postgres, each result checked from another
session. A lookup opens a transaction on its own; the scope used to take it
for a caller's and only make a savepoint, so the writes answered success and
were lost. Mocks can't show it.

Opt-in, it writes temporary rows to the database in DATABASE_URL:
    RUN_DB_TESTS=1 .venv/bin/python -m pytest tests/integration/test_transaction_scope.py
"""

import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.database import transaction_scope
from app.graphql import schema
from app.models import ProjectGroup, Tag, Task, TimeBlock, User
from app.modules.task.services.tasks.tasks_service import TasksService
from app.modules.task.services.time_blocks_service import TimeBlocksService
from app.modules.user.services.users_service import UsersService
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
    """A session factory on fresh connections and a temporary user. No cache:
    every lookup reads the database, as when an entry has expired."""
    monkeypatch.setattr(cache, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(cache, "set", AsyncMock(return_value=True))
    monkeypatch.setattr(cache, "delete", AsyncMock(return_value=True))

    engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    user_id = f"scope-test-{uuid.uuid4()}"
    async with factory() as session:
        session.add(User(id=user_id, email=f"{user_id}@example.com", name="Before"))
        await session.commit()
    yield SimpleNamespace(factory=factory, user_id=user_id)
    async with factory() as session:
        for model in (Tag, Task, TimeBlock, ProjectGroup):
            await session.execute(delete(model).where(model.userId == user_id))
        await session.execute(delete(User).where(User.email.like(f"%{user_id}@example.com")))
        await session.commit()
    await engine.dispose()


async def saved(world, column, condition) -> list:
    async with world.factory() as session:
        return list((await session.execute(select(column).where(condition))).scalars())


async def tags(world) -> set[str]:
    return set(await saved(world, Tag.name, Tag.userId == world.user_id))


def tag(world, name: str) -> Tag:
    return Tag(id=str(uuid.uuid4()), userId=world.user_id, name=name)


async def read(session, world) -> None:
    await session.execute(select(User.id).where(User.id == world.user_id))


async def test_a_scope_after_a_lookup_is_saved(world):
    async with world.factory() as session:
        await read(session, world)
        async with transaction_scope(session):
            session.add(tag(world, "one"))
        assert await tags(world) == {"one"}

        # And again on the same session
        await read(session, world)
        async with transaction_scope(session):
            session.add(tag(world, "two"))
    assert await tags(world) == {"one", "two"}


@pytest.mark.parametrize("lookup_first", [True, False])
async def test_an_inner_scope_is_saved_only_with_the_outer_one(world, lookup_first):
    async with world.factory() as session:
        if lookup_first:
            await read(session, world)
        with pytest.raises(RuntimeError):
            async with transaction_scope(session):
                async with transaction_scope(session):
                    session.add(tag(world, "inner"))
                assert await tags(world) == set()
                raise RuntimeError("outer fails")
    assert await tags(world) == set()


async def test_a_scope_in_an_explicit_transaction_leaves_the_commit_to_it(world):
    async with world.factory() as session:
        transaction = await session.begin()
        async with transaction_scope(session):
            session.add(tag(world, "one"))
        assert await tags(world) == set()
        await transaction.rollback()
    assert await tags(world) == set()


async def test_a_failed_scope_saves_nothing_and_the_next_one_works(world):
    async with world.factory() as session:
        await read(session, world)
        with pytest.raises(RuntimeError):
            async with transaction_scope(session):
                session.add(tag(world, "lost"))
                await session.flush()
                raise RuntimeError("fails")
        async with transaction_scope(session):
            session.add(tag(world, "kept"))
    assert await tags(world) == {"kept"}


async def test_editing_a_profile_is_saved(world):
    async with world.factory() as session:
        service = UsersService(session)
        await service.findOne(world.user_id)  # what PATCH /users/{id} does first
        await service.update(world.user_id, {"name": "After"})
    assert await saved(world, User.name, User.id == world.user_id) == ["After"]


async def test_a_user_created_by_an_admin_is_saved(world):
    new_id = str(uuid.uuid4())
    async with world.factory() as session:
        service = UsersService(session)
        await service.findOne(world.user_id)
        await service.create({"id": new_id, "email": f"new-{world.user_id}@example.com"})
    assert await saved(world, User.id, User.id == new_id) == [new_id]


async def test_a_time_block_is_saved(world):
    async with world.factory() as session:
        block_id = await TimeBlocksService(session).create(
            {
                "userId": world.user_id,
                "title": "Focus",
                "startTime": "2027-01-04T09:00:00Z",
                "endTime": "2027-01-04T10:00:00Z",
                "blockType": "focus",
                "source": "manual",
            }
        )
    assert await saved(world, TimeBlock.id, TimeBlock.userId == world.user_id) == [block_id]


async def test_tasks_changed_outside_graphql_are_saved(world):
    """As the Google Calendar sync does: its own session, no outer scope."""
    async with world.factory() as session:
        await read(session, world)
        service = TasksService(session)
        ids = [
            (await service.create({"userId": world.user_id, "title": t, "notes": ""}))["id"]
            for t in ("keep", "remove")
        ]
        await service.update(ids[0], {"title": "kept"})
        await service.delete(ids[1])
    assert await saved(world, Task.title, Task.userId == world.user_id) == ["kept"]


@pytest.mark.parametrize("fails", [False, True])
async def test_a_graphql_mutation_is_all_or_nothing(world, fails):
    second = 'b: removeProjectGroup(id: "missing")' if fails else ""
    async with world.factory() as session:
        result = await schema.execute(
            'mutation { a: createProjectGroup(input: {name: "G"}) { id } ' + second + " }",
            context_value={"db": session, "db_lock": None, "user_id": world.user_id},
        )
    assert bool(result.errors) is fails
    names = await saved(world, ProjectGroup.name, ProjectGroup.userId == world.user_id)
    assert names == ([] if fails else ["G"])
