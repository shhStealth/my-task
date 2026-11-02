"""Single source of "now" so tests can control time."""
from datetime import date, datetime, timezone

from .config import get_settings


def now() -> datetime:
    return datetime.now(timezone.utc)


def today() -> date:
    return now().astimezone(get_settings().tz).date()


def local_date(dt: datetime) -> date:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(get_settings().tz).date()
