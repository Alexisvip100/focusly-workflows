import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.database import transaction_scope
from app.models import ProjectGroup
from app.modules.workspace.schemas.project_groups import ProjectGroupCreateSchema
from app.modules.workspace.repository import ProjectGroupsRepository
from app.modules.canvas.repository import CanvasRepository
from app.modules.canvas.services.canvas_files import delete_canvas_files
from app.errors import NotFoundError


class ProjectGroupsService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repository = ProjectGroupsRepository(db)
        self.canvases = CanvasRepository(db)

    async def create(self, create_input: dict[str, Any], user_id: str) -> ProjectGroup:
        group_id = str(uuid.uuid4())
        group_data = ProjectGroupCreateSchema(**create_input)

        group = ProjectGroup(id=group_id, userId=user_id, **group_data.model_dump())
        async with transaction_scope(self.db):
            return await self.repository.create(group)

    async def find_all(self, user_id: str, limit, offset) -> list[ProjectGroup]:
        return await self.repository.get_all_by_user(user_id, limit, offset)

    async def find_all_paginated(
        self, user_id: str, limit: int = 8, offset: int = 0, search: str = ""
    ) -> dict[str, Any]:
        res = await self.repository.find_all_paginated(user_id, limit, offset, search)
        total = res["total"]
        return {
            "items": res["items"],
            "total": total,
            "hasMore": (offset + limit) < total,
        }

    async def find_one(self, id: str, user_id: str) -> ProjectGroup:
        group = await self.repository.get_by_id_and_user(id, user_id)
        if not group:
            raise NotFoundError(f"ProjectGroup with ID {id} not found")
        return group

    async def update(
        self, id: str, update_input: dict[str, Any], user_id: str
    ) -> ProjectGroup:
        async with transaction_scope(self.db):
            group = await self.repository.get_by_id_and_user(id, user_id)
            if not group:
                raise NotFoundError(f"ProjectGroup with ID {id} not found")

            if "name" in update_input:
                group.name = update_input["name"]
            if "color" in update_input:
                group.color = update_input["color"]
            if "emoji" in update_input:
                group.emoji = update_input["emoji"]

            group.updatedAt = datetime.now(timezone.utc).replace(tzinfo=None)
            return await self.repository.save(group)

    async def remove(self, id: str, user_id: str) -> bool:
        async with transaction_scope(self.db):
            group = await self.repository.get_by_id_and_user(id, user_id)
            if not group:
                raise NotFoundError(f"ProjectGroup with ID {id} not found")

            canvas_ids = await self.canvases.ids_in_group(id)
            # Delete workspaces belonging to this group atomically
            await self.repository.delete_workspaces_by_group_id(id)
            await self.repository.delete(group)
        # Their canvases' images go too (best effort: storage isn't transactional)
        for canvas_id in canvas_ids:
            await asyncio.to_thread(delete_canvas_files, user_id, canvas_id)
        return True

    async def get_total(self, user_id: str) -> int:
        return await self.repository.get_total(user_id)
