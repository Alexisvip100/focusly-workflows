"""The numbers behind the redesigned Statistics tab: comparisons, streaks and
focus by hour, all in the user's local time and only from real sessions."""

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.insights.services import insights_service as module
from app.modules.insights.services.insights_service import InsightsService


def service():
    return InsightsService(MagicMock())


def session(started: str, minutes: int):
    return SimpleNamespace(startedAt=started, durationMinutes=minutes)


class TestPeriods:
    def test_a_week_ends_on_sunday_night(self):
        end = InsightsService.period_end("Weekly", datetime(2026, 11, 30))
        assert end == datetime(2026, 12, 6, 23, 59, 59)

    def test_a_month_ends_on_its_last_day(self):
        assert InsightsService.period_end("Monthly", datetime(2026, 2, 1)) == (
            datetime(2026, 2, 28, 23, 59, 59)
        )
        assert InsightsService.period_end("Monthly", datetime(2026, 12, 1)) == (
            datetime(2026, 12, 31, 23, 59, 59)
        )

    def test_the_week_before_is_compared_up_to_the_same_day(self):
        start, end = InsightsService.previous_range(
            "Weekly", datetime(2026, 11, 30), datetime(2026, 12, 5, 23, 59, 59)
        )
        assert start == datetime(2026, 11, 23)
        assert end == datetime(2026, 11, 28, 23, 59, 59)

    def test_the_month_before_never_runs_into_this_one(self):
        start, end = InsightsService.previous_range(
            "Monthly", datetime(2026, 3, 1), datetime(2026, 3, 31, 23, 59, 59)
        )
        assert start == datetime(2026, 2, 1)
        assert end == datetime(2026, 2, 28, 23, 59, 59)


class TestStreak:
    def test_today_counts_once_it_has_a_session(self):
        sessions = [
            session("2026-12-03T15:00:00Z", 30),
            session("2026-12-04T15:00:00Z", 30),
            session("2026-12-05T15:00:00Z", 30),
        ]
        assert service().calculate_focus_streak(sessions, 0, date(2026, 12, 5)) == (
            3,
            3,
        )

    def test_a_day_without_focus_yet_keeps_yesterdays_run(self):
        sessions = [
            session("2026-12-03T15:00:00Z", 30),
            session("2026-12-04T15:00:00Z", 30),
        ]
        current, _ = service().calculate_focus_streak(sessions, 0, date(2026, 12, 5))
        assert current == 2

    def test_a_gap_ends_the_run_but_the_best_one_is_kept(self):
        sessions = [
            session("2026-11-20T15:00:00Z", 30),
            session("2026-11-21T15:00:00Z", 30),
            session("2026-11-22T15:00:00Z", 30),
            session("2026-12-05T15:00:00Z", 30),
        ]
        assert service().calculate_focus_streak(sessions, 0, date(2026, 12, 5)) == (
            1,
            3,
        )

    def test_the_day_is_the_users_not_utcs(self):
        # 02:00 UTC on the 5th is 20:00 on the 4th in UTC-6
        sessions = [session("2026-12-05T02:00:00Z", 30)]
        current, _ = service().calculate_focus_streak(sessions, 360, date(2026, 12, 4))
        assert current == 1


def test_focus_by_hour_splits_a_session_between_hours():
    # 15:30 UTC is 9:30 in UTC-6, a Monday
    cells = service().calculate_focus_hours(
        [session("2026-11-30T15:30:00Z", 90)],
        datetime(2026, 11, 30),
        datetime(2026, 12, 6, 23, 59, 59),
        360,
    )
    assert cells == [
        {"weekday": 0, "hour": 9, "minutes": 30},
        {"weekday": 0, "hour": 10, "minutes": 60},
    ]


class TestSummary:
    def summary(self, sessions):
        return service().build_summary(
            sessions,
            "Weekly",
            datetime(2026, 11, 30),
            datetime(2026, 12, 5, 23, 59, 59),
            0,
            completed_tasks=3,
            total_tasks=4,
        )

    def test_no_comparison_without_a_previous_week(self):
        result = self.summary([session("2026-12-01T09:00:00Z", 60)])
        assert result["focusMinutes"] == 60
        assert result["previousFocusMinutes"] is None

    def test_the_previous_week_is_compared(self):
        result = self.summary(
            [
                session("2026-12-01T09:00:00Z", 60),
                session("2026-11-24T09:00:00Z", 45),
                # Sunday of last week is past "the same day", so it's left out
                session("2026-11-29T09:00:00Z", 500),
            ]
        )
        assert result["previousFocusMinutes"] == 45

    def test_the_golden_window_and_its_share(self):
        result = self.summary(
            [
                session("2026-12-01T09:00:00Z", 60),
                session("2026-12-02T10:00:00Z", 60),
                session("2026-12-03T16:00:00Z", 40),
            ]
        )
        assert result["goldenWindowStart"] == 9
        assert result["goldenWindowShare"] == 75

    def test_no_golden_window_without_focus(self):
        result = self.summary([])
        assert result["goldenWindowStart"] is None
        assert result["goldenWindowShare"] is None
        assert result["completedTasks"] == 3
        assert result["totalTasks"] == 4


@pytest.mark.anyio
async def test_a_past_week_shows_all_its_days(monkeypatch):
    tasks_repo = MagicMock()
    tasks_repo.get_all_active_by_user = AsyncMock(return_value=[])
    tasks_repo.get_deleted_done_by_user = AsyncMock(return_value=[])
    sunday = session("2026-11-08T12:00:00Z", 50)
    sessions = SimpleNamespace(get_all_by_user=AsyncMock(return_value=[sunday]))
    users = SimpleNamespace(get_by_id=AsyncMock(return_value=None))
    monkeypatch.setattr(module, "TasksRepository", lambda db: tasks_repo)
    monkeypatch.setattr(module, "FocusSessionsRepository", lambda db: sessions)
    monkeypatch.setattr(module, "UsersRepository", lambda db: users)

    # The client sends the Monday of the week it navigates to
    insights = await service().getInsights("u1", "Weekly", 0, "2026-11-02")

    assert insights["summary"]["focusMinutes"] == 50
    assert insights["summary"]["periodEnd"] == "2026-11-08"
    assert insights["focusHours"] == [{"weekday": 6, "hour": 12, "minutes": 50}]
    # A week long gone: nothing today, this week or this month
    assert insights["summary"]["hasActivity"] is False


@pytest.mark.anyio
async def test_without_any_activity_the_client_is_told(monkeypatch):
    tasks_repo = MagicMock()
    tasks_repo.get_all_active_by_user = AsyncMock(return_value=[])
    tasks_repo.get_deleted_done_by_user = AsyncMock(return_value=[])
    sessions = SimpleNamespace(get_all_by_user=AsyncMock(return_value=[]))
    users = SimpleNamespace(get_by_id=AsyncMock(return_value=None))
    monkeypatch.setattr(module, "TasksRepository", lambda db: tasks_repo)
    monkeypatch.setattr(module, "FocusSessionsRepository", lambda db: sessions)
    monkeypatch.setattr(module, "UsersRepository", lambda db: users)

    insights = await service().getInsights("u1", "Weekly")

    assert insights["summary"]["hasActivity"] is False


class TestRecentActivity:
    """The period buttons reach today, this week and this month."""

    today = datetime(2026, 12, 5, 23, 59, 59)  # a Saturday

    def check(self, tasks=(), sessions=(), offset=0):
        return service().has_recent_activity(
            list(tasks), list(sessions), offset, self.today
        )

    def test_nothing_at_all(self):
        assert self.check() is False

    def test_only_older_history_does_not_count(self):
        assert (
            self.check(
                sessions=[session("2026-10-10T12:00:00Z", 30)],
                tasks=[{"status": "Done", "completedAt": "2026-11-02T10:00:00Z"}],
            )
            is False
        )

    def test_this_month_before_this_week_counts(self):
        assert self.check(sessions=[session("2026-12-01T12:00:00Z", 30)]) is True

    def test_this_week_in_last_month_counts(self):
        # Monday 30 Nov belongs to this week even though it's November
        assert self.check(sessions=[session("2026-11-30T12:00:00Z", 30)]) is True

    def test_a_task_finished_this_week_counts(self):
        tasks = [{"status": "Done", "completedAt": "2026-12-03T10:00:00Z"}]
        assert self.check(tasks=tasks) is True

    def test_unfinished_tasks_and_empty_sessions_do_not(self):
        assert (
            self.check(
                tasks=[{"status": "Todo", "updatedAt": "2026-12-03T10:00:00Z"}],
                sessions=[session("2026-12-03T12:00:00Z", 0)],
            )
            is False
        )

    def test_the_month_starts_in_the_users_time(self):
        # 03:00 UTC on 1 Dec is still 30 Nov 21:00 in UTC-6: inside this week
        assert (
            self.check(sessions=[session("2026-12-01T03:00:00Z", 30)], offset=360)
            is True
        )
