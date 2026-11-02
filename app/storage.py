from datetime import timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import clock
from .config import get_settings
from .crypto import delete_file
from .models import Evidence, Occurrence, Task


def evidence_path(evidence_id: str) -> Path:
    return get_settings().media_dir / evidence_id[:2] / f"{evidence_id}.enc"


def delete_evidence(db: Session, items) -> None:
    """Remove DB rows (incl. wrapped keys) and delete the encrypted files."""
    paths = [evidence_path(e.id) for e in items]
    for e in items:
        db.delete(e)
    db.flush()
    for p in paths:
        delete_file(p)


def evidence_for_partnership(db: Session, pid: int):
    return db.scalars(select(Evidence).join(Occurrence).join(Task).where(Task.partnership_id == pid)).all()


def purge_expired_evidence(db: Session) -> int:
    days = get_settings().evidence_retention_days
    if days <= 0:
        return 0
    cutoff = clock.now() - timedelta(days=days)
    old = [e for e in db.scalars(select(Evidence)).all()
           if (e.created_at if e.created_at.tzinfo else e.created_at.replace(tzinfo=cutoff.tzinfo)) < cutoff]
    delete_evidence(db, old)
    db.commit()
    return len(old)
