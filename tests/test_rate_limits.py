"""Request limits beyond sign-in: GraphQL per user (or IP), queries that are
too deep, wide or long, page sizes, and bursts of AI requests."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from fastapi import Response
from fastapi.testclient import TestClient

from app.config import settings
from app.errors import RateLimitedError
from app.graphql import MAX_QUERY_ALIASES, MAX_QUERY_DEPTH, schema
from app.graphql.common import MAX_PAGE_SIZE, page_size
from app.main import fastapi_app, user_error_handler
from app.modules.ai.routes import ai as ai_routes
from app.modules.ai.routes import planner as planner_routes
from app.modules.auth.tokens import ACCESS, session_claims
from app.modules.billing.services import usage_service
from app.routes import rate_limit
from tests.test_ai_optimization import chat  # noqa: F401 (fixture)


def counts(n):
    """Redis says this is the n-th request of the window."""
    return AsyncMock(return_value=n)


def access_token(user_id):
    now = time.time()
    claims = session_claims(ACCESS, {"sub": user_id, "iat": int(now)}, now)
    return jwt.encode(claims, settings.JWT_SECRET, algorithm="HS256")


# ── The limiter for signed-in requests ───────────────────────────────────────


@pytest.mark.anyio
async def test_a_user_over_the_limit_is_told_to_wait(monkeypatch):
    monkeypatch.setattr(rate_limit.cache, "count_in_window", counts(11))
    with pytest.raises(RateLimitedError) as refused:
        await rate_limit.limit_user("ai", "u1", 10, 60)
    assert refused.value.status == 429
    assert refused.value.payload()["code"] == "rate_limited"
    assert refused.value.payload()["retryAfter"] == 60
    assert refused.value.headers == {"Retry-After": "60"}


@pytest.mark.anyio
async def test_up_to_the_limit_goes_through(monkeypatch):
    monkeypatch.setattr(rate_limit.cache, "count_in_window", counts(10))
    await rate_limit.limit_user("ai", "u1", 10, 60)


@pytest.mark.anyio
async def test_a_redis_outage_never_blocks_anyone(monkeypatch):
    monkeypatch.setattr(rate_limit.cache, "count_in_window", counts(None))
    await rate_limit.limit_user("ai", "u1", 1, 60)
    assert not await rate_limit.over("graphql", "ip:1.2.3.4", 1, 60)


@pytest.mark.anyio
async def test_the_answer_says_when_to_retry():
    response = await user_error_handler(
        SimpleNamespace(headers={"origin": "http://localhost:5173"}),
        RateLimitedError(retry_after=60),
    )
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    assert response.headers["Access-Control-Allow-Origin"] == "http://localhost:5173"


# ── GraphQL: requests per user ───────────────────────────────────────────────


@pytest.fixture
def graphql():
    return TestClient(fastapi_app)


def test_graphql_over_the_limit_is_refused_before_touching_the_database(
    graphql, monkeypatch
):
    monkeypatch.setattr(rate_limit.cache, "count_in_window", counts(301))
    with patch("app.main.async_session_local") as sessions:
        response = graphql.post(
            "/graphql",
            json={"query": "{ __typename }"},
            headers={"Origin": "http://localhost:5173"},
        )
    sessions.assert_not_called()
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    # The browser lets the app read it, and Apollo finds the code in it
    assert response.headers["Access-Control-Allow-Origin"] == "http://localhost:5173"
    error = response.json()["errors"][0]
    assert error["extensions"] == {"code": "rate_limited", "retryAfter": 60}


def test_graphql_counts_per_user_when_signed_in(graphql, monkeypatch):
    counter = counts(301)
    monkeypatch.setattr(rate_limit.cache, "count_in_window", counter)
    graphql.post(
        "/graphql",
        json={"query": "{ __typename }"},
        headers={"Authorization": f"Bearer {access_token('u1')}"},
    )
    key, window = counter.await_args.args
    assert key == rate_limit._key("graphql", "user:u1")
    assert window == 60


def test_graphql_counts_per_ip_without_a_session(graphql, monkeypatch):
    counter = counts(301)
    monkeypatch.setattr(rate_limit.cache, "count_in_window", counter)
    graphql.post(
        "/graphql",
        json={"query": "{ __typename }"},
        headers={"X-Forwarded-For": "203.0.113.7"},
    )
    assert counter.await_args.args[0] == rate_limit._key("graphql", "ip:203.0.113.7")


def test_a_preflight_is_not_counted(graphql, monkeypatch):
    counter = counts(301)
    monkeypatch.setattr(rate_limit.cache, "count_in_window", counter)
    response = graphql.options(
        "/graphql",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
        },
    )
    counter.assert_not_called()
    assert response.status_code == 200


def test_other_endpoints_are_not_counted_as_graphql(graphql, monkeypatch):
    counter = counts(301)
    monkeypatch.setattr(rate_limit.cache, "count_in_window", counter)
    assert graphql.get("/").status_code == 200
    counter.assert_not_called()


# ── GraphQL: queries too deep, too wide or too long ──────────────────────────


def errors_of(result):
    return " ".join(str(e) for e in result.errors or [])


@pytest.mark.anyio
async def test_an_ordinary_query_passes():
    result = await schema.execute("{ __typename }", context_value={})
    assert result.errors is None


@pytest.mark.anyio
async def test_a_query_too_deep_is_refused():
    deep = "{ " + "a { " * (MAX_QUERY_DEPTH + 1) + "id" + " }" * (MAX_QUERY_DEPTH + 2)
    result = await schema.execute(deep, context_value={})
    assert "exceeds maximum operation depth" in errors_of(result)


@pytest.mark.anyio
async def test_a_query_with_too_many_aliases_is_refused():
    fields = " ".join(f"a{i}: __typename" for i in range(MAX_QUERY_ALIASES + 1))
    result = await schema.execute("{ " + fields + " }", context_value={})
    assert result.data is None
    assert "alias" in errors_of(result).lower()


@pytest.mark.anyio
async def test_a_huge_query_is_refused_before_it_is_parsed():
    # ~6000 tokens: well under the alias and depth limits, but too long
    variables = ", ".join(f"$a{i}: Int" for i in range(1500))
    result = await schema.execute(
        f"query Q({variables}) {{ __typename }}", context_value={}
    )
    assert result.data is None
    assert len(result.errors) == 1
    assert "more than 5000 tokens" in errors_of(result)


@pytest.mark.anyio
async def test_a_long_but_ordinary_query_still_parses():
    variables = ", ".join(f"$a{i}: Int" for i in range(10))
    result = await schema.execute(
        f"query Q({variables}) {{ __typename }}", context_value={}
    )
    # Refused only for its unused variables, not for its length
    assert "tokens" not in errors_of(result)


def test_sign_in_through_graphql_no_longer_exists():
    # It skipped the sign-in limit of /auth/google
    assert "googleLogin" not in str(schema)


# ── Page sizes ───────────────────────────────────────────────────────────────


def test_a_page_is_at_most_the_cap():
    assert page_size(24) == 24
    assert page_size(MAX_PAGE_SIZE) == MAX_PAGE_SIZE
    assert page_size(100_000) == MAX_PAGE_SIZE
    assert page_size(0) == 1
    assert page_size(-5) == 1


def test_the_cap_fits_what_the_app_asks_for():
    # The Tasks page asks for 500
    assert MAX_PAGE_SIZE >= 500


@pytest.mark.anyio
async def test_asking_for_every_task_gets_one_page():
    service = MagicMock()
    service.find_all_by_user = AsyncMock(return_value={"items": []})
    with patch(
        "app.modules.task.graphql.tasks_queries.TasksService",
        MagicMock(return_value=service),
    ):
        result = await schema.execute(
            '{ getTasksByUser(userId: "u1", limit: 100000) { id } }',
            context_value={"db": MagicMock(), "user_id": "u1"},
        )
    assert result.errors is None
    assert service.find_all_by_user.await_args.kwargs["limit"] == MAX_PAGE_SIZE


# ── AI: bursts ───────────────────────────────────────────────────────────────


def test_a_burst_of_messages_is_refused_without_spending_the_plan(chat, monkeypatch):  # noqa: F811
    client, _ = chat
    spent = AsyncMock(return_value=1)
    monkeypatch.setattr(usage_service, "consume_daily_ai_use", spent)
    monkeypatch.setattr(rate_limit.cache, "count_in_window", counts(11))

    response = client.post(
        "/ai/chat", json={"messages": [{"role": "user", "content": "hola"}]}
    )

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    spent.assert_not_called()


def test_messages_within_the_minute_go_through(chat, monkeypatch):  # noqa: F811
    client, _ = chat
    monkeypatch.setattr(rate_limit.cache, "count_in_window", counts(10))
    response = client.post(
        "/ai/chat", json={"messages": [{"role": "user", "content": "hola"}]}
    )
    assert response.status_code == 200


def test_a_burst_of_pattern_analyses_is_refused(chat, monkeypatch):  # noqa: F811
    client, _ = chat
    take = AsyncMock()
    monkeypatch.setattr(ai_routes, "take_ai_use", take)
    monkeypatch.setattr(rate_limit.cache, "count_in_window", counts(11))
    assert client.post("/ai/analyze-patterns").status_code == 429
    take.assert_not_called()


@pytest.mark.anyio
async def test_a_burst_of_planner_requests_is_refused(monkeypatch):
    take = AsyncMock()
    monkeypatch.setattr(planner_routes, "take_ai_use", take)
    monkeypatch.setattr(rate_limit.cache, "count_in_window", counts(11))
    with pytest.raises(RateLimitedError):
        await planner_routes._delegate(
            "organize",
            {},
            what="organize",
            user_id="u1",
            db=MagicMock(),
            response=Response(),
        )
    take.assert_not_called()
