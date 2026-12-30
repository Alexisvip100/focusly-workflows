import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import get_db
from app.modules.feedback.models.models import Feedback
from app.modules.feedback.router import router
from app.routes.common import get_current_user_id


@pytest.fixture
def app(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/test.db")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def db():
        async with engine.begin() as conn:
            await conn.run_sync(Feedback.__table__.create, checkfirst=True)
        async with sessions() as session:
            yield session
        await engine.dispose()

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = db
    return app


@pytest.fixture
def client(app):
    app.dependency_overrides[get_current_user_id] = lambda: "user-1"
    return TestClient(app)


def test_creates_feedback_for_the_session_user(client):
    response = client.post(
        "/feedback",
        json={"score": 5, "comment": "Great", "category": "praise", "userId": "user-2"},
    )

    assert response.status_code == 201
    data = response.json()
    assert data["id"] and data["createdAt"]
    assert data["userId"] == "user-1"
    assert data["score"] == 5
    assert data["comment"] == "Great"
    assert data["source"] == "manual"


@pytest.mark.parametrize(
    "body", [{}, {"score": 0}, {"score": 6}, {"score": 3, "category": "unknown"}]
)
def test_rejects_invalid_feedback(client, body):
    assert client.post("/feedback", json=body).status_code == 422


@pytest.mark.parametrize("source", ["manual", "after_focus_session", "after_task", "lumina"])
def test_keeps_where_the_feedback_came_from(client, source):
    response = client.post("/feedback", json={"score": 4, "source": source})
    assert response.status_code == 201
    assert response.json()["source"] == source


def test_requires_authentication(app):
    assert TestClient(app).post("/feedback", json={"score": 5}).status_code == 401


def test_lists_only_the_session_users_feedback(app, client):
    client.post("/feedback", json={"score": 4, "comment": "mine"})
    app.dependency_overrides[get_current_user_id] = lambda: "user-2"
    client.post("/feedback", json={"score": 1, "comment": "theirs"})

    response = client.get("/feedback")

    assert response.status_code == 200
    assert [f["comment"] for f in response.json()] == ["theirs"]
