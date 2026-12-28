from app.modules.feedback.models.models import Feedback
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

class FeedBackRepository:
    def __init__(self, db: AsyncSession):
        self.db = db
    
    async def create_feedback(self, feedback: Feedback, commit: bool = False) -> Feedback:
        self.db.add(feedback)
        if commit:
            await self.db.commit()
            # createdAt/updatedAt are set by the database
            await self.db.refresh(feedback)
        return feedback

    async def get_feedbacks(self, user_id: str) -> list[Feedback]:
        result = await self.db.execute(
            select(Feedback)
            .where(Feedback.userId == user_id)
            .order_by(Feedback.createdAt.desc())
        )
        return list(result.scalars().all())
