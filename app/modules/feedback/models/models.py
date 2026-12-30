from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base

class Feedback(Base):
    __tablename__ = "Feedback"
    __table_args__ = (CheckConstraint('"score" BETWEEN 1 AND 5', name="feedback_score_range"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, index=True)
    userId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    category: Mapped[str | None] = mapped_column(String, nullable=True)  # bug | idea | praise | other
    source: Mapped[str] = mapped_column(String, nullable=False, default="manual")  # manual | after_focus_session | after_task | lumina
    page: Mapped[str | None] = mapped_column(String, nullable=True)
    appVersion: Mapped[str | None] = mapped_column(String, nullable=True)
    createdAt: Mapped[datetime] = mapped_column(DateTime, default=func.now(), nullable=False)
    updatedAt: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False
    )