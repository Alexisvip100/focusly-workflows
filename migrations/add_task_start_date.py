import asyncio
import sys
import os

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text
from app.database import engine


# The roadmap's start day for each task (NULL: the task sits on its
# deadline). Run this before deploying the code that reads Task.start_date,
# or every task query fails on the missing column.
async def migrate():
    async with engine.begin() as conn:
        await conn.execute(
            text('ALTER TABLE "Task" ADD COLUMN IF NOT EXISTS start_date TIMESTAMP')
        )
    print("Migration applied: Task.start_date")


if __name__ == "__main__":
    try:
        asyncio.run(migrate())
    except Exception as e:
        print(f"Migration failed: {e}")
        sys.exit(1)
