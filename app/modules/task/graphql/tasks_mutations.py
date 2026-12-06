from typing import Any

import strawberry

from app.graphql import types
from app.graphql.common import get_user_id
from app.modules.task.services.tasks.tasks_service import TasksService
from app.modules.task.services.tasks.tasks_mapper import parse_naive_dt
from app.modules.auth.services.auth_service import AuthService
from app.errors import NotFoundError, InvalidInputError


async def ensure_owned_task_links(
    db: Any, user_id: str, workspace_id: str | None, project_id: str | None
) -> None:
    """Raise unless the workspace/project a task is being linked to belongs to
    user_id — Task.workspace / Task.project would otherwise expose another
    user's workspace content and folder through the linked task.
    """
    from app.modules.workspace.services.workspaces_service import (
        WorkspacesService,
    )
    from app.modules.workspace.services.project_groups_service import (
        ProjectGroupsService,
    )

    if workspace_id:
        await WorkspacesService(db).find_one(workspace_id, user_id)
    if project_id:
        await ProjectGroupsService(db).find_one(project_id, user_id)


def _link_id_or_none(value: str | None) -> str | None:
    """An explicit null, an empty string or the strings "null"/"none" (older
    clients) all mean "unlink"."""
    if value is None:
        return None
    val = str(value).strip()
    return val if val and val.lower() not in ("null", "none") else None


def _deadline_or_none(value: str | None, field: str = "deadline"):
    """null or "" removes the task's date. Anything else must be a real date:
    a typo must not silently wipe the deadline."""
    if value is None or not str(value).strip():
        return None
    parsed = parse_naive_dt(value)
    if parsed is None:
        raise InvalidInputError(f"Invalid {field}: {value!r}")
    return parsed


@strawberry.type
class TaskMutation:
    @strawberry.mutation
    async def create_task(
        self, info, create_task_input: types.CreateTaskInput
    ) -> types.Task:
        user_id = get_user_id(info)
        db = info.context["db"]

        from app.modules.google_calendar.services.google_calendar_service import (
            GoogleCalendarService,
        )
        from app.modules.task.services.scheduler_service import SchedulerService
        from app.sockets.realtime import realtime_gateway

        auth_serv = AuthService(db)
        tasks_serv = TasksService(db, socket_server=realtime_gateway)
        sched_serv = SchedulerService()
        gc_service = GoogleCalendarService(db, auth_serv, tasks_serv, sched_serv)
        tasks_serv.google_calendar_service = gc_service

        # Convert input
        task_data = {
            # Always owned by the authenticated caller — never trust a
            # client-supplied user_id, or one user could create tasks that
            # appear to belong to someone else.
            "userId": user_id,
            "title": create_task_input.title,
            "notes": create_task_input.notes,
            "estimateTimer": create_task_input.estimate_timer,
            "realTimer": create_task_input.real_timer,
            "duration": create_task_input.duration,
            "priorityLevel": create_task_input.priority_level,
            "deadline": create_task_input.deadline,
            "start_date": _deadline_or_none(create_task_input.start_date, "start date"),
            "category": create_task_input.category,
            "color": create_task_input.color,
            "workspaceId": create_task_input.workspace_id,
            "projectId": create_task_input.project_id,
            "status": create_task_input.status,
            "tags": [{"name": t} for t in create_task_input.tags]
            if create_task_input.tags
            else [],
            "links": [{"title": l.title, "url": l.url} for l in create_task_input.links]
            if create_task_input.links
            else [],
            "task_type": create_task_input.task_type or "PlatformTask",
            "google_event_id": create_task_input.google_event_id,
            "estimated_start_date": create_task_input.estimated_start_date,
            "estimated_end_date": create_task_input.estimated_end_date,
            "source": create_task_input.source,
            "sync_status": create_task_input.sync_status,
            "collaborators": [
                {
                    "name": c.name,
                    "email": c.email,
                    "avatar": c.avatar,
                    "responseStatus": c.responseStatus,
                }
                for c in create_task_input.collaborators
            ]
            if create_task_input.collaborators
            else [],
            "time_logs": [
                {"date": l.date, "minutes": l.minutes}
                for l in create_task_input.time_logs
            ]
            if create_task_input.time_logs
            else [],
            "subtasks": [
                {
                    "id": s.id,
                    "title": s.title,
                    "completed": s.completed,
                    "completed_at": s.completed_at,
                    "estimate_timer": s.estimate_timer,
                }
                for s in create_task_input.subtasks
            ]
            if create_task_input.subtasks
            else [],
            "use_ai": create_task_input.use_ai,
        }

        await ensure_owned_task_links(
            db, user_id, create_task_input.workspace_id, create_task_input.project_id
        )

        res = await tasks_serv.create(
            task_data, skip_scheduling=bool(create_task_input.skip_scheduling)
        )
        return types.map_dict_to_strawberry_task(res)

    @strawberry.mutation
    async def update_task(
        self, info, update_task_input: types.UpdateTaskInput
    ) -> types.Task:
        user_id = get_user_id(info)
        db = info.context["db"]

        from app.modules.google_calendar.services.google_calendar_service import (
            GoogleCalendarService,
        )
        from app.modules.task.services.scheduler_service import SchedulerService
        from app.sockets.realtime import realtime_gateway

        auth_serv = AuthService(db)
        tasks_serv = TasksService(db, socket_server=realtime_gateway)
        sched_serv = SchedulerService()
        gc_service = GoogleCalendarService(db, auth_serv, tasks_serv, sched_serv)
        tasks_serv.google_calendar_service = gc_service

        # Only the owner may update a task; use the same "not found" message
        # for both a missing task and one owned by someone else so the
        # response doesn't reveal whether the ID exists.
        existing = await tasks_serv.find_one(str(update_task_input.id))
        if existing.get("userId") != user_id:
            raise NotFoundError(f"Task with ID {update_task_input.id} not found")

        # userId is never client-settable — ownership doesn't change via update.
        update_data: dict[str, Any] = {}
        if update_task_input.title is not None:
            update_data["title"] = update_task_input.title
        if update_task_input.notes is not None:
            update_data["notes"] = update_task_input.notes
        if update_task_input.estimate_timer is not strawberry.UNSET:
            update_data["estimateTimer"] = update_task_input.estimate_timer
        if update_task_input.real_timer is not None:
            update_data["realTimer"] = update_task_input.real_timer
        if update_task_input.duration is not None:
            update_data["duration"] = update_task_input.duration
        if update_task_input.priority_level is not None:
            update_data["priorityLevel"] = update_task_input.priority_level
        if update_task_input.deadline is not strawberry.UNSET:
            update_data["deadline"] = _deadline_or_none(update_task_input.deadline)
        if update_task_input.start_date is not strawberry.UNSET:
            update_data["start_date"] = _deadline_or_none(
                update_task_input.start_date, "start date"
            )
        if update_task_input.category is not None:
            update_data["category"] = update_task_input.category
        if update_task_input.color is not None:
            update_data["color"] = update_task_input.color
        if update_task_input.status is not None:
            update_data["status"] = update_task_input.status
        if update_task_input.tags is not None:
            update_data["tags"] = [{"name": t} for t in update_task_input.tags]
        if update_task_input.links is not None:
            update_data["links"] = [
                {"title": l.title, "url": l.url} for l in update_task_input.links
            ]
        if update_task_input.task_type is not None:
            update_data["task_type"] = update_task_input.task_type
        if update_task_input.google_event_id is not None:
            update_data["google_event_id"] = update_task_input.google_event_id
        if update_task_input.estimated_start_date is not None:
            update_data["estimated_start_date"] = update_task_input.estimated_start_date
        if update_task_input.estimated_end_date is not None:
            update_data["estimated_end_date"] = update_task_input.estimated_end_date
        if update_task_input.source is not None:
            update_data["source"] = update_task_input.source
        if update_task_input.sync_status is not None:
            update_data["sync_status"] = update_task_input.sync_status
        if update_task_input.collaborators is not None:
            update_data["collaborators"] = [
                {
                    "name": c.name,
                    "email": c.email,
                    "avatar": c.avatar,
                    "responseStatus": c.responseStatus,
                }
                for c in update_task_input.collaborators
            ]
        if update_task_input.time_logs is not None:
            update_data["time_logs"] = [
                {"date": l.date, "minutes": l.minutes}
                for l in update_task_input.time_logs
            ]
        if update_task_input.subtasks is not None:
            update_data["subtasks"] = [
                {
                    "id": s.id,
                    "title": s.title,
                    "completed": s.completed,
                    "completed_at": s.completed_at,
                    "estimate_timer": s.estimate_timer,
                }
                for s in update_task_input.subtasks
            ]
        if update_task_input.use_ai is not None:
            update_data["use_ai"] = update_task_input.use_ai
        if update_task_input.workspace_id is not strawberry.UNSET:
            update_data["workspaceId"] = _link_id_or_none(
                update_task_input.workspace_id
            )
        if update_task_input.project_id is not strawberry.UNSET:
            update_data["projectId"] = _link_id_or_none(update_task_input.project_id)

        # Only newly set links need checking; re-sending the current value
        # (e.g. a since-deleted workspace) must not start failing updates.
        new_workspace_id = update_data.get("workspaceId")
        new_project_id = update_data.get("projectId")
        await ensure_owned_task_links(
            db,
            user_id,
            new_workspace_id
            if new_workspace_id != existing.get("workspaceId")
            else None,
            new_project_id if new_project_id != existing.get("projectId") else None,
        )

        res = await tasks_serv.update(str(update_task_input.id), update_data)
        return types.map_dict_to_strawberry_task(res)

    @strawberry.mutation
    async def delete_task(self, info, id: str) -> bool:
        user_id = get_user_id(info)
        db = info.context["db"]

        from app.modules.google_calendar.services.google_calendar_service import (
            GoogleCalendarService,
        )
        from app.modules.task.services.scheduler_service import SchedulerService
        from app.sockets.realtime import realtime_gateway

        auth_serv = AuthService(db)
        tasks_serv = TasksService(db, socket_server=realtime_gateway)
        sched_serv = SchedulerService()
        gc_service = GoogleCalendarService(db, auth_serv, tasks_serv, sched_serv)
        tasks_serv.google_calendar_service = gc_service

        existing = await tasks_serv.find_one(id)
        if existing.get("userId") != user_id:
            raise NotFoundError(f"Task with ID {id} not found")

        await tasks_serv.delete(id)
        return True

    @strawberry.mutation
    async def delete_tasks(self, info, ids: list[str]) -> bool:
        user_id = get_user_id(info)
        db = info.context["db"]

        from app.modules.google_calendar.services.google_calendar_service import (
            GoogleCalendarService,
        )
        from app.modules.task.services.scheduler_service import SchedulerService
        from app.sockets.realtime import realtime_gateway

        auth_serv = AuthService(db)
        tasks_serv = TasksService(db, socket_server=realtime_gateway)
        sched_serv = SchedulerService()
        gc_service = GoogleCalendarService(db, auth_serv, tasks_serv, sched_serv)
        tasks_serv.google_calendar_service = gc_service

        for task_id in ids:
            existing = await tasks_serv.find_one(task_id)
            if existing.get("userId") != user_id:
                raise NotFoundError(f"Task with ID {task_id} not found")

        await tasks_serv.delete_many(ids)
        return True

    @strawberry.mutation
    async def delete_workspace_tasks(self, info, workspace_id: str) -> bool:
        user_id = get_user_id(info)
        db = info.context["db"]

        from app.modules.google_calendar.services.google_calendar_service import (
            GoogleCalendarService,
        )
        from app.modules.task.services.scheduler_service import SchedulerService
        from app.modules.workspace.services.workspaces_service import (
            WorkspacesService,
        )
        from app.sockets.realtime import realtime_gateway

        auth_serv = AuthService(db)
        tasks_serv = TasksService(db, socket_server=realtime_gateway)
        sched_serv = SchedulerService()
        gc_service = GoogleCalendarService(db, auth_serv, tasks_serv, sched_serv)
        tasks_serv.google_calendar_service = gc_service

        # Raises if the workspace doesn't exist or belongs to another user.
        await WorkspacesService(db).find_one(workspace_id, user_id)

        await tasks_serv.delete_workspace_tasks(workspace_id)
        return True
