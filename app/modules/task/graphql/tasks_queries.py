from typing import Any

import strawberry

from app.graphql import types
from app.graphql.common import get_user_id
from app.modules.task.services.tasks.tasks_service import TasksService
from app.errors import NotFoundError


@strawberry.type
class TaskQuery:
    @strawberry.field
    async def get_tasks_by_user(
        self,
        info,
        user_id: str,
        limit: int = 24,
        offset: int = 0,
        filters: types.TaskFilterInput | None = None,
        sort: types.TaskSortInput | None = None,
        search: str = "",
    ) -> list[types.Task]:
        # The authenticated user's own ID is always used, regardless of what
        # user_id the client passes — otherwise any authenticated user could
        # read another user's tasks by supplying their userId.
        user_id = get_user_id(info)
        db = info.context["db"]
        tasks_serv = TasksService(db)

        # Convert filters input to dict
        filters_dict: dict[str, Any] = {}
        if filters:
            if filters.status is not None:
                filters_dict["status"] = filters.status
            if filters.priorityLevel is not None:
                filters_dict["priorityLevel"] = filters.priorityLevel
            if filters.category is not None:
                filters_dict["category"] = filters.category
            if filters.startDate is not None:
                filters_dict["startDate"] = filters.startDate
            if filters.endDate is not None:
                filters_dict["endDate"] = filters.endDate
            if filters.searchTerm is not None:
                filters_dict["searchTerm"] = filters.searchTerm
            if filters.tags is not None:
                filters_dict["tags"] = filters.tags
            ws = filters.workspace_id or filters.workspaceId
            if ws is not None:
                filters_dict["workspace_id"] = ws
            prj = filters.project_id or filters.projectId
            if prj is not None:
                filters_dict["project_id"] = prj
            has_prj = (
                filters.has_project
                if filters.has_project is not None
                else filters.hasProject
            )
            if has_prj is not None:
                filters_dict["has_project"] = has_prj

        if (
            "project_id" not in filters_dict
            and "has_project" not in filters_dict
            and "workspace_id" not in filters_dict
        ):
            filters_dict["has_project"] = False

        sort_dict = None
        if sort:
            sort_dict = {"sort": sort.sort, "order": sort.order or "asc"}

        res = await tasks_serv.find_all_by_user(
            user_id, filters_dict, sort_dict, limit=limit, offset=offset, search=search
        )
        items = res["items"] if isinstance(res, dict) else res
        return [types.map_dict_to_strawberry_task(t) for t in items]

    @strawberry.field
    async def roadmap_tasks(
        self,
        info,
        start: str,
        end: str,
        project_id: str | None = None,
    ) -> types.RoadmapTasks:
        """Tasks from start to end (YYYY-MM-DD), projects' included; with
        project_id, only that project's."""
        user_id = get_user_id(info)
        tasks_serv = TasksService(info.context["db"])
        res = await tasks_serv.roadmap(user_id, start, end, project_id)
        return types.RoadmapTasks(
            tasks=[types.map_dict_to_strawberry_task(t) for t in res["tasks"]],
            undated_count=res["undatedCount"],
        )

    @strawberry.field
    async def get_tasks_by_user_paginated(
        self,
        info,
        user_id: str,
        filters: types.TaskFilterInput | None = None,
        sort: types.TaskSortInput | None = None,
        offset: int = 0,
        limit: int = 24,
        search: str = "",
    ) -> types.PaginatedTasks:
        # See get_tasks_by_user: always scope to the authenticated user.
        user_id = get_user_id(info)
        db = info.context["db"]
        tasks_serv = TasksService(db)

        filters_dict: dict[str, Any] = {}
        if filters:
            if filters.status is not None:
                filters_dict["status"] = filters.status
            if filters.priorityLevel is not None:
                filters_dict["priorityLevel"] = filters.priorityLevel
            if filters.category is not None:
                filters_dict["category"] = filters.category
            if filters.startDate is not None:
                filters_dict["startDate"] = filters.startDate
            if filters.endDate is not None:
                filters_dict["endDate"] = filters.endDate
            if filters.searchTerm is not None:
                filters_dict["searchTerm"] = filters.searchTerm
            if filters.tags is not None:
                filters_dict["tags"] = filters.tags
            ws = filters.workspace_id or filters.workspaceId
            if ws is not None:
                filters_dict["workspace_id"] = ws
            prj = filters.project_id or filters.projectId
            if prj is not None:
                filters_dict["project_id"] = prj
            has_prj = (
                filters.has_project
                if filters.has_project is not None
                else filters.hasProject
            )
            if has_prj is not None:
                filters_dict["has_project"] = has_prj

        if (
            "project_id" not in filters_dict
            and "has_project" not in filters_dict
            and "workspace_id" not in filters_dict
        ):
            filters_dict["has_project"] = False

        sort_dict = None
        if sort:
            sort_dict = {"sort": sort.sort, "order": sort.order or "asc"}

        paginated_res, total = await tasks_serv.find_paginated_by_user(
            user_id=user_id,
            filters=filters_dict,
            sort=sort_dict,
            offset=offset or 0,
            limit=limit,
            search=search,
        )

        return types.PaginatedTasks(
            tasks=[types.map_dict_to_strawberry_task(t) for t in paginated_res],
            totalCount=total,
        )

    @strawberry.field
    async def get_task(self, info, id: str) -> types.Task:
        user_id = get_user_id(info)
        db = info.context["db"]
        tasks_serv = TasksService(db)
        res = await tasks_serv.find_one(id)
        # Same "not found" for a missing task and one owned by someone else,
        # so the response doesn't reveal whether the ID exists.
        if res.get("userId") != user_id:
            raise NotFoundError(f"Task with ID {id} not found")
        return types.map_dict_to_strawberry_task(res)
