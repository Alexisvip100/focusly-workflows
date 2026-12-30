from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class CreateFeedbackSchema(BaseModel):
    score: int = Field(ge=1, le=5)
    comment: str | None = Field(default=None, max_length=2000)
    category: Literal["bug", "idea", "praise", "other"] | None = None
    source: Literal["manual", "after_focus_session", "after_task", "lumina"] = "manual"
    page: str | None = Field(default=None, max_length=300)
    appVersion: str | None = Field(default=None, max_length=50)


class FeedbackResponse(CreateFeedbackSchema):
    model_config = ConfigDict(from_attributes=True)

    id: str
    userId: str
    createdAt: datetime
