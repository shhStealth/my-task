"""Runtime configuration, read from environment variables (see README)."""
import os
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


class Settings:
    def __init__(self) -> None:
        self.data_dir = Path(os.environ.get("MYTASK_DATA_DIR", "./data")).resolve()
        self.database_url = os.environ.get("MYTASK_DATABASE_URL") or f"sqlite:///{self.data_dir / 'mytask.db'}"
        self.media_dir = Path(os.environ.get("MYTASK_MEDIA_DIR", self.data_dir / "media")).resolve()
        self.tz = ZoneInfo(os.environ.get("MYTASK_TZ", os.environ.get("TZ", "UTC")))
        self.secure_cookies = _bool("MYTASK_SECURE_COOKIES", False)
        self.session_days = int(os.environ.get("MYTASK_SESSION_DAYS", "30"))
        self.max_upload_mb = int(os.environ.get("MYTASK_MAX_UPLOAD_MB", "1024"))
        # 0 = keep evidence forever; otherwise evidence older than N days is deleted.
        self.evidence_retention_days = int(os.environ.get("MYTASK_EVIDENCE_RETENTION_DAYS", "0"))
        # Push notifications via ntfy. Users pick their own topic; this is the default server.
        self.ntfy_server = os.environ.get("MYTASK_NTFY_SERVER", "https://ntfy.sh").rstrip("/")
        # Public address of the app, used as the click-through link in notifications (optional).
        self.public_url = os.environ.get("MYTASK_PUBLIC_URL", "").rstrip("/")
        self.background_interval_s = int(os.environ.get("MYTASK_SYNC_INTERVAL", "900"))


@lru_cache
def get_settings() -> Settings:
    return Settings()
