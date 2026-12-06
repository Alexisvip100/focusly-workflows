"""The roadmap: which tasks fall on its dates, its own start day (never the
calendar's), and the range it accepts."""

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import strawberry

from app.errors import InvalidInputError
from app.models import Task
from app.graphql import types
from app.modules.task.graphql.tasks_mutations import _deadline_or_none
from app.modules.task.services.tasks.tasks_mapper import task_to_dict
from app.modules.task.services.tasks.tasks_service import TasksService

DEC_1 = date(2026, 12, 1)
DEC_31 = date(2026, 12, 31)


def task(task_id, start=None, deadline=None, status="Todo", project=None):
    return {
        "id": task_id,
        "title": task_id,
        "status": status,
        "start_date": start,
        "deadline": deadline,
        "projectId": project,
    }


def ids(result):
    return [t["id"] for t in result["tasks"]]


class TestRoadmapSelect:
    select = staticmethod(TasksService.roadmap_select)

    def test_a_span_that_touches_the_month_is_shown(self):
        result = self.select(
            [
                task("inside", "2026-12-03T00:00:00", "2026-12-10T00:00:00"),
                task("from-before", "2026-11-20T00:00:00", "2026-12-02T00:00:00"),
                task("past-the-end", "2026-12-28T00:00:00", "2027-01-15T00:00:00"),
                task("all-of-november", "2026-11-01T00:00:00", "2026-11-25T00:00:00"),
            ],
            DEC_1,
            DEC_31,
        )
        assert ids(result) == ["from-before", "inside", "past-the-end"]

    def test_one_date_alone_is_a_single_day(self):
        result = self.select(
            [
                task("deadline-only", deadline="2026-12-15T00:00:00"),
                task("start-only", start="2026-12-04T00:00:00"),
            ],
            DEC_1,
            DEC_31,
        )
        assert ids(result) == ["start-only", "deadline-only"]

    def test_no_date_is_counted_not_shown_and_done_ones_not_counted(self):
        result = self.select(
            [task("open"), task("finished", status="Done"), task("old", status="Archived")],
            DEC_1,
            DEC_31,
        )
        assert result == {"tasks": [], "undatedCount": 1}

    def test_archived_tasks_stay_off(self):
        result = self.select(
            [task("gone", deadline="2026-12-15T00:00:00", status="Archived")],
            DEC_1,
            DEC_31,
        )
        assert ids(result) == []

    def test_a_project_shows_only_its_tasks(self):
        result = self.select(
            [
                task("mine", deadline="2026-12-15T00:00:00", project="p1"),
                task("other", deadline="2026-12-15T00:00:00", project="p2"),
                task("loose", deadline="2026-12-15T00:00:00"),
            ],
            DEC_1,
            DEC_31,
            "p1",
        )
        assert ids(result) == ["mine"]

    def test_a_day_of_slack_for_dates_stored_without_their_zone(self):
        # 30 Nov 23:00 UTC can be 1 Dec for the user: the client decides
        result = self.select(
            [task("edge", deadline="2026-11-30T23:00:00")], DEC_1, DEC_31
        )
        assert ids(result) == ["edge"]

    def test_dates_given_backwards_still_make_a_span(self):
        result = self.select(
            [task("swapped", "2026-12-20T00:00:00", "2026-12-05T00:00:00")],
            DEC_1,
            DEC_31,
        )
        assert ids(result) == ["swapped"]


class TestRoadmapRange:
    def service(self, tasks=()):
        serv = TasksService(MagicMock())
        serv.repository = SimpleNamespace(
            get_all_active_by_user=AsyncMock(return_value=list(tasks))
        )
        return serv

    @pytest.mark.anyio
    async def test_a_bad_or_huge_range_is_refused(self):
        with pytest.raises(InvalidInputError):
            await self.service().roadmap("u1", "diciembre", "2026-12-31")
        with pytest.raises(InvalidInputError):
            await self.service().roadmap("u1", "2026-12-31", "2026-12-01")
        with pytest.raises(InvalidInputError):
            await self.service().roadmap("u1", "2025-01-01", "2026-12-31")

    @pytest.mark.anyio
    async def test_reads_the_users_tasks(self):
        row = Task(
            id="t1",
            userId="u1",
            title="Beta",
            notes="",
            status="Todo",
            deadline=datetime(2026, 12, 15),
            start_date=datetime(2026, 12, 8),
            projectId="p1",
        )
        serv = self.service([row])
        result = await serv.roadmap("u1", "2026-12-01", "2026-12-31")
        assert ids(result) == ["t1"]
        assert result["tasks"][0]["start_date"] == "2026-12-08T00:00:00"
        serv.repository.get_all_active_by_user.assert_awaited_once_with("u1")


class TestStartDate:
    def test_reaches_the_graphql_task(self):
        task_type = types.map_dict_to_strawberry_task(
            {
                "id": "t1",
                "userId": "u1",
                "title": "Beta",
                "notes": "",
                "priorityLevel": 2,
                "status": "Todo",
                "start_date": "2026-12-08T00:00:00",
                "deadline": "2026-12-15T00:00:00",
            }
        )
        assert task_type.start_date == datetime(2026, 12, 8, tzinfo=timezone.utc)
        # The calendar's start is a different field and stays empty
        assert task_type.estimated_start_date is None

    def test_is_serialized_from_the_row(self):
        row = Task(id="t1", userId="u1", title="Beta", notes="", status="Todo",
                   start_date=datetime(2026, 12, 8))
        assert task_to_dict(row)["start_date"] == "2026-12-08T00:00:00"

    def test_empty_clears_it_and_nonsense_is_refused(self):
        assert _deadline_or_none(None, "start date") is None
        assert _deadline_or_none("", "start date") is None
        assert _deadline_or_none("2026-12-08", "start date") == datetime(2026, 12, 8)
        with pytest.raises(InvalidInputError, match="start date"):
            _deadline_or_none("mañana", "start date")

    def test_left_out_of_an_update_it_is_kept(self):
        update = types.UpdateTaskInput(id="t1")
        assert update.start_date is strawberry.UNSET
