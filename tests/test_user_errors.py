"""What an error tells the client: a code it can translate, never internals."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import strawberry
from fastapi import FastAPI
from fastapi.testclient import TestClient
from graphql import GraphQLError

from app.errors import (
    INTERNAL_ERROR,
    InvalidInputError,
    NotFoundError,
    UserError,
    stream_error,
    without_stream_errors,
)
from app.graphql import FocuslySchema
from app.graphql.user_errors import UserErrors
from app.main import global_exception_handler, user_error_handler
from app.modules.task.services.tasks.tasks_sync_service import TasksSyncService


@strawberry.type
class Query:
    @strawberry.field
    def missing(self) -> str:
        raise NotFoundError("Task with ID t-1 not found")

    @strawberry.field
    def too_big(self) -> str:
        raise UserError("Canvas data is too large", code="canvas_too_large", limit_mb=5)

    @strawberry.field
    def broken(self) -> str:
        raise RuntimeError("(psycopg) relation tasks password=secret")

    @strawberry.field
    def refused(self) -> str:
        raise GraphQLError("Free limit", extensions={"code": "free_limit_reached"})


schema = FocuslySchema(query=Query, extensions=[UserErrors])


def first_error(query: str):
    result = schema.execute_sync(query)
    return result.errors[0]


class TestGraphQL:
    def test_a_user_error_carries_its_code(self):
        error = first_error("{ missing }")
        assert error.extensions == {"code": "not_found"}
        assert error.message == "Task with ID t-1 not found"

    def test_its_data_goes_with_the_code(self):
        error = first_error("{ tooBig }")
        assert error.extensions == {"code": "canvas_too_large", "limit_mb": 5}

    def test_an_unexpected_error_never_shows_its_text(self):
        error = first_error("{ broken }")
        assert error.message == "Unexpected error."
        assert error.extensions == {"code": "internal"}
        assert "secret" not in str(error.formatted)

    def test_errors_raised_as_graphql_errors_pass_as_they_are(self):
        error = first_error("{ refused }")
        assert error.extensions == {"code": "free_limit_reached"}

    def test_a_bad_query_still_says_what_is_wrong(self):
        error = first_error("{ nope }")
        assert "nope" in error.message


def rest_client() -> TestClient:
    app = FastAPI()
    app.add_exception_handler(UserError, user_error_handler)
    app.add_exception_handler(Exception, global_exception_handler)

    @app.get("/missing")
    async def missing():
        raise NotFoundError("Task with ID t-1 not found")

    @app.get("/invalid")
    async def invalid():
        raise InvalidInputError("Invalid deadline: 'x'")

    @app.get("/broken")
    async def broken():
        raise RuntimeError("SELECT * FROM users -- token=abc")

    return TestClient(app, raise_server_exceptions=False)


class TestRest:
    def test_a_user_error_answers_with_its_status_and_code(self):
        response = rest_client().get("/missing")
        assert response.status_code == 404
        assert response.json() == {
            "detail": "Task with ID t-1 not found",
            "code": "not_found",
        }

    def test_invalid_input_is_a_400(self):
        response = rest_client().get("/invalid")
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_input"

    def test_an_unexpected_error_answers_only_internal(self):
        response = rest_client().get("/broken")
        assert response.status_code == 500
        assert response.json() == INTERNAL_ERROR
        assert "token" not in response.text

    def test_a_user_error_works_without_the_handler_too(self):
        # Routers mounted in their own app (tests, scripts) still answer it
        app = FastAPI()

        @app.get("/missing")
        async def missing():
            raise NotFoundError("Task with ID t-1 not found")

        response = TestClient(app).get("/missing")
        assert response.status_code == 404
        assert response.json()["detail"] == "Task with ID t-1 not found"

    def test_it_is_still_a_value_error(self):
        assert isinstance(NotFoundError("x"), ValueError)
        assert str(NotFoundError("Task with ID t-1 not found")) == (
            "Task with ID t-1 not found"
        )


class TestStreamErrors:
    def test_markers_stay_out_of_the_history(self):
        reply = "Here is your plan" + stream_error("incomplete")
        assert without_stream_errors(reply) == "Here is your plan"

    def test_a_reply_that_was_only_an_error_is_empty(self):
        assert without_stream_errors(stream_error("overloaded")) == ""


@pytest.mark.anyio
async def test_a_failed_google_sync_warns_the_user():
    google = MagicMock()
    google.patch_event = AsyncMock(side_effect=RuntimeError("Google said no"))
    socket = MagicMock()
    socket.emit = AsyncMock()
    sync = TasksSyncService(
        MagicMock(), google_calendar_service=google, socket_server=socket
    )
    task = SimpleNamespace(
        id="task-1",
        userId="user_1",
        google_event_id="evt-1",
        task_type="GoogleTask",
    )

    with (
        patch(
            "app.modules.task.services.tasks.tasks_sync_service.task_to_dict",
            return_value={"id": "task-1", "deadline": "2026-12-10T10:00:00"},
        ),
        patch(
            "app.modules.task.services.tasks.tasks_sync_service._has_calendar_time",
            return_value=True,
        ),
        patch(
            "app.modules.task.services.tasks.tasks_sync_service.map_task_to_google_event",
            return_value={},
        ),
    ):
        await sync.sync_update_to_google(task)

    assert task.sync_status == "sync_error"
    event, payload = socket.emit.await_args.args
    assert event == "google_sync_failed"
    assert socket.emit.await_args.kwargs["room"] == "user_user_1"
