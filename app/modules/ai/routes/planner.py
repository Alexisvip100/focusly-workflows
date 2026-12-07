import logging
import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from typing import Any
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.modules.ai.services.focusly_ai import focusly_ai_headers
from app.modules.billing.services.usage_service import give_back_ai_use, take_ai_use
from app.routes import rate_limit
from app.modules.user.domain.entities.user import User
from app.routes.common import get_current_user_id
from app.errors import UserError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ai/planner", tags=["ai-planner"])

# Each planner call is a Gemini request like a chat message: on the free plan
# it counts toward the same FREE_AI_MESSAGE_LIMIT.
PLANNER_TIMEOUT_SECONDS = 60.0

# ─── Request/Response Schemas ───────────────────────────────────────────────────


class OrganizeTasksRequest(BaseModel):
    tasks: list[dict[str, Any]]


class CalendarPlannerRequest(BaseModel):
    tasks: list[dict[str, Any]]
    free_slots: list[dict[str, Any]]


class WeeklyPlannerRequest(BaseModel):
    tasks: list[dict[str, Any]]
    availability: dict[str, Any] | None = None
    available_days: list[str] | None = None
    language: str | None = None


class TaskImproveRequest(BaseModel):
    title: str
    description: str | None = ""
    mode: str  # subtasks, estimate, priority, all


# ─── Delegation ───────────────────────────────────────────────────────────────


async def _delegate(
    path: str,
    payload: dict[str, Any],
    *,
    what: str,
    user_id: str,
    db: AsyncSession,
    response: Response,
) -> Any:
    """Counts the use against the plan, then asks focusly-ai. A failed call
    gives the use back."""
    # Before the plan's count: a burst is refused without spending its uses
    await rate_limit.limit_user("ai", user_id, *rate_limit.AI_BURST_LIMIT)
    ai_use = await take_ai_use(db, user_id, await db.get(User, user_id))

    try:
        async with httpx.AsyncClient() as client:
            r = await client.post(
                f"{settings.FOCUSLY_AI_URL}/ai/planner/{path}",
                json=payload,
                headers=focusly_ai_headers(),
                timeout=PLANNER_TIMEOUT_SECONDS,
            )
        if r.status_code != 200:
            raise UserError(
                f"focusly-ai service returned code {r.status_code}",
                code="ai_unavailable",
                status=502,
            )
        result = r.json()
    except Exception as e:
        await give_back_ai_use(db, user_id, ai_use)
        if isinstance(e, (HTTPException, UserError)):
            raise
        logger.exception("Could not delegate %s to focusly-ai", what)
        raise UserError(
            "Lumina no está disponible en este momento. Inténtalo de nuevo.",
            code="ai_unavailable",
            status=500,
        )

    response.headers.update(ai_use.headers())
    return result


# ─── Endpoints ─────────────────────────────────────────────────────────────────


@router.post("/organize")
async def organize_tasks(
    body: OrganizeTasksRequest,
    response: Response,
    current_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    return await _delegate(
        "organize",
        {"tasks": body.tasks},
        what="tasks organization",
        user_id=current_user_id,
        db=db,
        response=response,
    )


@router.post("/calendar")
async def calendar_planner(
    body: CalendarPlannerRequest,
    response: Response,
    current_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    return await _delegate(
        "calendar",
        {"tasks": body.tasks, "free_slots": body.free_slots},
        what="calendar planning",
        user_id=current_user_id,
        db=db,
        response=response,
    )


@router.post("/weekly")
async def weekly_planner(
    body: WeeklyPlannerRequest,
    response: Response,
    current_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    return await _delegate(
        "weekly",
        {
            "tasks": body.tasks,
            "availability": body.availability or {"working_hours": "09:00 - 18:00"},
            "available_days": body.available_days,
            "language": body.language,
        },
        what="weekly planning",
        user_id=current_user_id,
        db=db,
        response=response,
    )


@router.post("/improve")
async def task_improve(
    body: TaskImproveRequest,
    response: Response,
    current_user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    return await _delegate(
        "improve",
        {"title": body.title, "description": body.description, "mode": body.mode},
        what="task improvements",
        user_id=current_user_id,
        db=db,
        response=response,
    )
