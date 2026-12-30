import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.feedback.models.models import Feedback
from app.modules.feedback.repository import FeedBackRepository


class FeedbackServices:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repository = FeedBackRepository(db)

    async def create_feedback(self, user_id: str, data: dict[str, Any]) -> Feedback:
        feedback = Feedback(**data, id=str(uuid.uuid4()), userId=user_id)
        return await self.repository.create_feedback(feedback, commit=True)

    async def get_feedbacks(self, user_id: str) -> list[Feedback]:
        return await self.repository.get_feedbacks(user_id)
