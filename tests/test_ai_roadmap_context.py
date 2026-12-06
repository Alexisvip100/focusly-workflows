"""Lumina knows the roadmap: each task's span in the index, the "Roadmap"
context of the chat, and how to move a task on it."""

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models import ProjectGroup, Task
from app.modules.ai.services import context_builder as cb
from app.modules.ai.services.prompts import SYSTEM_PROMPT

NOW = datetime(2026, 12, 5, 12, 0)
TODAY = date(2026, 12, 5)


def make_task(**kwargs):
    defaults = dict(
        id="t1",
        title="Beta privada",
        status="Todo",
        priorityLevel=2,
        estimated_start_date=None,
        estimated_end_date=None,
        deadline=datetime(2026, 12, 15, 6, 0),
        start_date=None,
        source=None,
        google_event_id=None,
        notes="",
        projectId=None,
        workspaceId=None,
        subtasks=[],
    )
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


class TestTaskIndex:
    def test_a_roadmap_span_is_listed_in_the_users_days(self):
        # 06:00 UTC is midnight in UTC-6: the user's 8 and 15 December
        line = cb.format_task_index(
            make_task(start_date=datetime(2026, 12, 8, 6, 0)),
            cb.user_zone("America/Mexico_City"),
        )
        assert "roadmap 2026-12-08 → 2026-12-15" in line

    def test_no_start_no_roadmap_span(self):
        assert "roadmap" not in cb.format_task_index(make_task())

    def test_the_details_say_the_roadmap_start(self):
        text = cb.format_task(make_task(start_date=datetime(2026, 12, 8)))
        assert "Roadmap start: 2026-12-08" in text
        assert "Roadmap start: None" in cb.format_task(make_task())


class TestFormatRoadmap:
    def task(self, task_id, start, due, status="Todo", project=None, subtasks=()):
        return {
            "id": task_id,
            "title": task_id,
            "status": status,
            "start_date": start,
            "deadline": due,
            "projectId": project,
            "subtasks": list(subtasks),
        }

    def test_groups_by_project_and_flags_what_is_late(self):
        text = cb.format_roadmap(
            [
                self.task(
                    "diseño",
                    "2026-11-20T00:00:00",
                    "2026-12-01T00:00:00",
                    project="p1",
                    subtasks=[{"completed": True}, {"completed": False}],
                ),
                self.task("beta", None, "2026-12-15T00:00:00", project="p1"),
                self.task("hecho", None, "2026-12-01T00:00:00", status="Done"),
            ],
            {"p1": "Focusly App"},
            undated=3,
            today=TODAY,
            first_day=date(2026, 11, 28),
            last_day=date(2027, 1, 30),
        )
        assert "## Focusly App" in text
        assert "## Sin proyecto" in text
        assert "diseño | Todo | 2026-11-20 → 2026-12-01 | 1/2 subtasks | OVERDUE" in text
        # One date alone is a single day
        assert "beta | Todo | 2026-12-15\n" in text
        # Done is never late
        assert "hecho | Done | 2026-12-01\n" in text
        assert "Open tasks with no date (not on the roadmap): 3" in text

    def test_says_when_there_is_nothing(self):
        text = cb.format_roadmap(
            [], {}, 0, TODAY, date(2026, 11, 28), date(2027, 1, 30)
        )
        assert "No tasks with dates" in text


@pytest.mark.anyio
async def test_the_roadmap_block_reads_the_users_tasks_and_projects():
    tasks = [
        Task(
            id="t1",
            userId="u1",
            title="Beta privada",
            notes="",
            status="Todo",
            start_date=datetime(2026, 12, 8),
            deadline=datetime(2026, 12, 15),
            projectId="p1",
        ),
        Task(id="t2", userId="u1", title="Sin fecha", notes="", status="Todo"),
    ]
    groups = [ProjectGroup(id="p1", userId="u1", name="Focusly App")]

    def result(rows):
        res = MagicMock()
        res.scalars.return_value.all.return_value = rows
        return res

    db = SimpleNamespace(execute=AsyncMock(side_effect=[result(tasks), result(groups)]))
    text = await cb.roadmap_block(db, "u1", "UTC")

    assert "## Focusly App" in text
    assert "Beta privada | Todo | 2026-12-08 → 2026-12-15" in text
    assert "Open tasks with no date (not on the roadmap): 1" in text


class TestPrompt:
    def test_explains_the_roadmap_and_its_start_day(self):
        assert "ROADMAP (PLANNING OVER WEEKS)" in SYSTEM_PROMPT
        assert '"start_date"' in SYSTEM_PROMPT
        # Not to be confused with the calendar block
        assert "It is NOT the calendar" in SYSTEM_PROMPT

    def test_shows_how_to_move_a_task_on_it(self):
        assert (
            '[ACTION: UPDATE_TASK {"id": "exact-id-copied-from-list", '
            '"start_date": "YYYY-MM-DD"' in SYSTEM_PROMPT
        )
