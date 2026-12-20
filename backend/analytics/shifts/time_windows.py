from datetime import datetime
from zoneinfo import ZoneInfo

from backend.demo_data import DEMO_TIMEZONE

ZONE = ZoneInfo(DEMO_TIMEZONE)


def local(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    return timestamp.astimezone(ZONE) if timestamp.tzinfo else timestamp.replace(tzinfo=ZONE)


def covered_seconds(start: datetime, end: datetime, intervals: list[tuple[datetime, datetime]]) -> float:
    cursor, total = start, 0.0
    for left, right in sorted(intervals):
        left, right = max(left, cursor), min(right, end)
        if right > left:
            total += (right - left).total_seconds()
            cursor = right
    return total
