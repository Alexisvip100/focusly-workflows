from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.modules.feedback.schemas.feedback import CreateFeedbackSchema, FeedbackResponse
from app.modules.feedback.services.feedback_services import FeedbackServices
from app.routes.common import get_current_user_id

router = APIRouter(prefix="/feedback", tags=["feedback"])


def get_feedback_service(db: AsyncSession = Depends(get_db)) -> FeedbackServices:
    return FeedbackServices(db)


@router.post("", response_model=FeedbackResponse, status_code=201)
async def create_feedback(
    body: CreateFeedbackSchema,
    current_user_id: str = Depends(get_current_user_id),
    feedback_service: FeedbackServices = Depends(get_feedback_service),
):
    return await feedback_service.create_feedback(current_user_id, body.model_dump())


@router.get("", response_model=list[FeedbackResponse])
async def get_my_feedbacks(
    current_user_id: str = Depends(get_current_user_id),
    feedback_service: FeedbackServices = Depends(get_feedback_service),
):
    return await feedback_service.get_feedbacks(current_user_id)
