import re

import strawberry

from app.graphql import types
from app.graphql.common import get_user_id
from app.modules.task.services.tasks.tasks_service import TasksService
from app.modules.insights.services.insights_service import InsightsService


def _snake(data: dict) -> dict:
    """focusMinutes -> focus_minutes, for the Strawberry type."""
    return {re.sub(r"(?<!^)(?=[A-Z])", "_", k).lower(): v for k, v in data.items()}


@strawberry.type
class InsightsQuery:
    @strawberry.field
    async def get_insights(
        self,
        info,
        user_id: str,
        filter: str | None = "Weekly",
        timezone_offset: int | None = 0,
        base_date: str | None = None,
    ) -> types.InsightsResponse:
        # The authenticated user's own ID is always used, regardless of what
        # user_id the client passes — otherwise any authenticated user could
        # read another user's insights (and task titles) by supplying their userId.
        user_id = get_user_id(info)
        db = info.context["db"]

        # Instantiate services needed by insights_service
        from app.modules.user.services.users_service import UsersService
        from app.modules.task.services.focus_sessions_service import (
            FocusSessionsService,
        )

        users_serv = UsersService(db)
        tasks_serv = TasksService(db)
        fs_serv = FocusSessionsService(db)

        insights_serv = InsightsService(
            db=db,
            tasks_service=tasks_serv,
            focus_sessions_service=fs_serv,
            users_service=users_serv,
        )

        res = await insights_serv.getInsights(
            user_id, filter or "Weekly", timezone_offset or 0, base_date
        )

        # Map ProductivityTrend
        trends = []
        for t in res["productivityTrends"]:
            trends.append(
                types.ProductivityTrend(
                    label=t["label"],
                    actual=float(t["actual"]),
                    planned=float(t["planned"]),
                )
            )

        # Map TimeDistribution
        dist = []
        for d in res["timeDistribution"]:
            dist.append(
                types.TimeDistribution(
                    name=d["name"], value=float(d["value"]), color=d["color"]
                )
            )

        summary = res.get("summary")
        return types.InsightsResponse(
            summary=types.InsightsSummary(**_snake(summary)) if summary else None,
            focus_hours=[types.FocusHourCell(**c) for c in res.get("focusHours", [])],
            total_focus_hours=types.StatCardValue(
                value=res["totalFocusHours"]["value"],
                change=res["totalFocusHours"]["change"],
                trend=res["totalFocusHours"]["trend"],
            ),
            task_completion=types.StatCardValue(
                value=res["taskCompletion"]["value"],
                change=res["taskCompletion"]["change"],
                trend=res["taskCompletion"]["trend"],
            ),
            energy_score=types.StatCardValue(
                value=res["energyScore"]["value"],
                change=res["energyScore"]["change"],
                trend=res["energyScore"]["trend"],
            ),
            golden_window=types.StatCardValue(
                value=res["goldenWindow"]["value"],
                change=res["goldenWindow"]["change"],
                trend=res["goldenWindow"]["trend"],
            ),
            break_hours=types.StatCardValue(
                value=res["breakHours"]["value"],
                change=res["breakHours"]["change"],
                trend=res["breakHours"]["trend"],
            ),
            productivity_trends=trends,
            time_distribution=dist,
            heatmap=res["heatmap"],
            heatmap_labels=res["heatmapLabels"],
            heatmap_cells=[
                types.HeatmapCell(
                    key=cell["key"],
                    label=cell["label"],
                    intensity=cell["intensity"],
                    count=cell["count"],
                    tasks=[
                        types.HeatmapCompletedTask(
                            id=t["id"],
                            title=t["title"],
                            completed_at=t.get("completedAt"),
                            category=t.get("category"),
                            real_timer=t.get("realTimer"),
                        )
                        for t in cell["tasks"]
                    ],
                )
                for cell in res.get("heatmapCells", [])
            ],
        )
