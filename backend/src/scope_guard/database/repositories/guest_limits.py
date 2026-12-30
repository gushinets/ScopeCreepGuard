"""Guest counters commit or roll back with the session or operation they admit."""

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def consume(session: AsyncSession, bucket: str, resets_at: datetime, maximum: int) -> bool:
    return bool(
        await session.scalar(
            text(
                "INSERT INTO guest_limits(bucket,resets_at,used) VALUES(:bucket,:end,1) "
                "ON CONFLICT (bucket) DO UPDATE SET resets_at=excluded.resets_at, "
                "used=CASE WHEN guest_limits.resets_at<excluded.resets_at THEN 1 "
                "ELSE guest_limits.used+1 END "
                "WHERE guest_limits.resets_at<excluded.resets_at OR "
                "(guest_limits.resets_at=excluded.resets_at AND guest_limits.used<:maximum) "
                "RETURNING used"
            ),
            {"bucket": bucket, "end": resets_at, "maximum": maximum},
        )
    )
