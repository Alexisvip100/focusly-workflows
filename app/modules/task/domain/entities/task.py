from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, Index, Integer, JSON, String, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class Task(Base):
    __tablename__ = "Task"
    __table_args__ = (
        Index(
            "ix_Task_active_user",
            "userId",
            "createdAt",
            postgresql_where=text('"deletedAt" IS NULL'),
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, index=True)
    userId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    title: Mapped[str] = mapped_column(String, nullable=False)
    subtasks: Mapped[Any | None] = mapped_column(JSON, nullable=True, default=list)
    notes: Mapped[str] = mapped_column(String, nullable=False)
    estimateTimer: Mapped[int | None] = mapped_column(Integer, nullable=True)
    realTimer: Mapped[float | None] = mapped_column(Float, nullable=True)
    duration: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    priorityLevel: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    category: Mapped[str | None] = mapped_column(String, nullable=True)
    color: Mapped[str | None] = mapped_column(String, nullable=True)
    estimated_start_date: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    estimated_end_date: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    # The day the task's work begins on the roadmap. Not a calendar time:
    # estimated_start_date is the calendar block. NULL: no start, the
    # roadmap shows the task on its deadline. See
    # migrations/add_task_start_date.py.
    start_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # NULL means the task has no date ("Sin fecha"). See
    # migrations/make_task_deadline_nullable.py.
    deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False, default="Todo")
    completedAt: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    createdAt: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), nullable=False
    )
    updatedAt: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False
    )
    deletedAt: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    tags: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    filters: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    links: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    task_type: Mapped[str | None] = mapped_column(String, nullable=True)
    google_event_id: Mapped[str | None] = mapped_column(
        String, nullable=True, index=True
    )
    source: Mapped[str | None] = mapped_column(String, nullable=True)
    sync_status: Mapped[str | None] = mapped_column(String, nullable=True)
    google_synced_etag: Mapped[str | None] = mapped_column(String, nullable=True)
    collaborators: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    time_logs: Mapped[Any | None] = mapped_column(JSON, nullable=True, default=list)
    notified: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, default=False
    )
    lastMinuteNotified: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, default=False
    )
    use_ai: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, default=False
    )
    workspaceId: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    projectId: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    is_owner: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, default=False
    )
