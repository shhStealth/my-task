import re
import secrets
import uuid
from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, object_session

from .. import clock
from ..config import get_settings
from ..crypto import (CryptoError, decrypt_range, encrypt_stream, delete_file, sniff_mime, unwrap_key,
                      wrap_key)
from ..deps import current_user, get_db, get_partnership
from ..models import Evidence, Occurrence, Partnership, Task, User
from ..notify import notify
from ..points import resettle_day, sync_partnership
from ..schedule import FAR_FUTURE, ensure_occurrences, remaining_today
from ..serialize import occurrence_out, task_out
from ..storage import delete_evidence, evidence_path

router = APIRouter(prefix="/api")
MAX_EVIDENCE_PER_OCCURRENCE = 10


class TaskIn(BaseModel):
    partnership_id: int | None = None
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=5000)
    points: int = Field(default=0, ge=0, le=1_000_000)
    proof: Literal["checkbox", "photo", "video", "media"] = "checkbox"
    recurrence: Literal["once", "daily", "weekly", "monthly", "days", "anytime"] = "once"
    max_per_day: int = Field(default=1, ge=1, le=50)  # "anytime" tasks only
    weekdays: list[int] = Field(default_factory=list)
    start_date: date | None = None
    due_date: date | None = None

    @model_validator(mode="after")
    def _check(self):
        if any(d < 0 or d > 6 for d in self.weekdays):
            raise ValueError("weekdays must be 0 (Mon) - 6 (Sun)")
        if self.recurrence == "days" and not self.weekdays:
            raise ValueError("Pick at least one day of the week")
        if self.due_date and self.start_date and self.due_date < self.start_date:
            raise ValueError("Due date is before start date")
        return self


def build_task(body: TaskIn, p: Partnership, assigner: User, assignee: User, kind: str) -> Task:
    today = clock.today()
    start = body.start_date or today
    if body.due_date and body.due_date < start:
        raise HTTPException(400, "Due date is before start date")
    return Task(partnership_id=p.id, assigner_id=assigner.id, assignee_id=assignee.id,
                title=body.title.strip(), description=body.description.strip(), points=body.points,
                proof=body.proof, recurrence=body.recurrence,
                weekdays=sum(1 << d for d in set(body.weekdays)) if body.recurrence == "days" else 0,
                start_date=start, due_date=body.due_date if body.recurrence == "once" else None, kind=kind,
                max_per_day=body.max_per_day if body.recurrence == "anytime" else 1)


def _task(db: Session, tid: int, user: User) -> Task:
    t = db.get(Task, tid)
    if not t or user.id not in (t.assigner_id, t.assignee_id):
        raise HTTPException(404, "Task not found")
    return t


def _occurrence(db: Session, oid: int, user: User) -> Occurrence:
    o = db.get(Occurrence, oid)
    if not o or user.id not in (o.task.assigner_id, o.task.assignee_id):
        raise HTTPException(404, "Not found")
    return o


def _sync(db: Session, user: User) -> None:
    from .partnerships import sync_user
    sync_user(db, user)


# ---------------------------------------------------------------- tasks

@router.get("/tasks")
def list_tasks(scope: Literal["mine", "managed"] = "managed", archived: bool = False,
               user: User = Depends(current_user), db: Session = Depends(get_db)):
    _sync(db, user)
    col = Task.assignee_id if scope == "mine" else Task.assigner_id
    q = select(Task).where(col == user.id, Task.active == (not archived)).order_by(Task.created_at.desc())
    today = clock.today()
    return [task_out(t, today) for t in db.scalars(q).all()]


@router.post("/tasks")
def create_task(body: TaskIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not body.partnership_id:
        raise HTTPException(400, "partnership_id is required")
    p = get_partnership(db, body.partnership_id, user, role="owner")
    t = build_task(body, p, p.owner, p.member, "normal")
    db.add(t)
    db.flush()
    sync_partnership(db, p)
    db.commit()
    notify(p.member, f"{user.display_name} assigned you a task")
    return task_out(t)


class TaskUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=5000)
    points: int | None = Field(default=None, ge=0, le=1_000_000)
    proof: Literal["checkbox", "photo", "video", "media"] | None = None
    due_date: date | None = None
    max_per_day: int | None = Field(default=None, ge=1, le=50)


@router.patch("/tasks/{tid}")
def update_task(tid: int, body: TaskUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    t = _task(db, tid, user)
    if t.assigner_id != user.id:
        raise HTTPException(403, "Only the assigner can edit this task")
    data = body.model_dump(exclude_unset=True)
    if t.kind != "normal":
        data.pop("points", None)  # special / reward tasks never award points
    if "due_date" in data:
        if t.recurrence != "once":
            data.pop("due_date")
        else:
            end = data["due_date"] or FAR_FUTURE
            for o in t.occurrences:
                if o.status in ("pending", "rejected", "missed"):
                    o.window_end = end
                    if o.status == "missed" and end >= clock.today():
                        o.status = "pending"
    for k, v in data.items():
        setattr(t, k, v.strip() if isinstance(v, str) else v)
    db.commit()
    return task_out(t)


@router.delete("/tasks/{tid}")
def archive_task(tid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Archive: stops future occurrences and drops open ones. History (and points) are kept."""
    t = _task(db, tid, user)
    if t.assigner_id != user.id:
        raise HTTPException(403, "Only the assigner can remove this task")
    t.active = False
    for o in list(t.occurrences):
        if o.status in ("pending", "rejected"):
            delete_evidence(db, list(o.evidence))
            db.delete(o)
    db.commit()
    return {"ok": True}


@router.get("/tasks/{tid}/history")
def task_history(tid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    t = _task(db, tid, user)
    occ = sorted(t.occurrences, key=lambda o: o.window_start, reverse=True)[:100]
    today = clock.today()
    return {"today": today.isoformat(), "task": task_out(t, today), "occurrences": [occurrence_out(o, user, today) for o in occ]}


# ---------------------------------------------------------------- occurrences

def _query_occurrences(db: Session, *conds):
    return db.scalars(select(Occurrence).join(Task).where(*conds)).all()


@router.get("/today")
def today_view(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Things I need to do now, plus what I finished recently."""
    _sync(db, user)
    today = clock.today()
    open_ = _query_occurrences(db, Task.assignee_id == user.id, Task.active.is_(True),
                               Occurrence.status.in_(["pending", "rejected"]),
                               Occurrence.window_start <= today, Occurrence.window_end >= today)
    open_.sort(key=lambda o: (o.window_end, o.task.title.lower()))
    done = _query_occurrences(db, Task.assignee_id == user.id,
                              Occurrence.status.in_(["completed", "auto_completed"]),
                              Occurrence.completed_on >= today - timedelta(days=6))
    done.sort(key=lambda o: o.completed_at, reverse=True)
    open_out = [x for x in (occurrence_out(o, user, today) for o in open_) if x["open"]]
    return {"today": today.isoformat(), "open": open_out,
            "done": [occurrence_out(o, user, today) for o in done]}


@router.get("/review")
def review_view(days: int = 14, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """For assigners: open tasks of people I assign to, and recent results to review."""
    _sync(db, user)
    today = clock.today()
    since = today - timedelta(days=max(1, min(days, 365)))
    waiting = _query_occurrences(db, Task.assigner_id == user.id, Task.active.is_(True),
                                 Occurrence.status.in_(["pending", "rejected"]),
                                 Occurrence.window_start <= today, Occurrence.window_end >= today)
    waiting.sort(key=lambda o: o.window_end)
    recent = _query_occurrences(db, Task.assigner_id == user.id,
                                or_(Occurrence.completed_on >= since,
                                    (Occurrence.status.in_(["missed", "rejected"])) & (Occurrence.window_end >= since)
                                    & (Occurrence.window_end < today)))
    recent.sort(key=lambda o: (o.completed_on or o.window_end), reverse=True)
    waiting_out = [x for x in (occurrence_out(o, user, today) for o in waiting) if x["open"]]
    return {"today": today.isoformat(), "waiting": waiting_out,
            "recent": [occurrence_out(o, user, today) for o in recent]}


def _assert_open_for_assignee(o: Occurrence, user: User) -> None:
    today = clock.today()
    if o.task.assignee_id != user.id:
        raise HTTPException(403, "This task is not assigned to you")
    if not o.task.active or o.status not in ("pending", "rejected") or not (o.window_start <= today <= o.window_end):
        raise HTTPException(400, "This task is not open for completion")
    if o.task.recurrence == "anytime":
        if o.status != "pending":
            raise HTTPException(400, "This task is not open for completion")
        if remaining_today(object_session(o), o.task, today) <= 0:
            n = o.task.max_per_day or 1
            raise HTTPException(400, f"Already done {n} time{'s' if n != 1 else ''} today - try again tomorrow")


def _evidence_matches(proof: str, mime: str) -> bool:
    return (proof == "media" or (proof == "photo" and mime.startswith("image/"))
            or (proof == "video" and mime.startswith("video/")))


class CompleteIn(BaseModel):
    note: str = Field(default="", max_length=2000)


@router.post("/occurrences/{oid}/complete")
def complete(oid: int, body: CompleteIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    o = _occurrence(db, oid, user)
    _assert_open_for_assignee(o, user)
    t = o.task
    if t.proof != "checkbox" and not any(_evidence_matches(t.proof, e.mime) for e in o.evidence):
        need = {"photo": "a photo", "video": "a video", "media": "a photo or video"}[t.proof]
        raise HTTPException(400, f"Upload {need} as evidence before completing this task")
    p = t.partnership
    o.status, o.completed_at, o.completed_on = "completed", clock.now(), clock.today()
    o.points_awarded = t.points if (t.kind == "normal" and t.assignee_id == p.member_id) else 0
    o.note, o.reject_reason, o.approved_at = body.note.strip(), "", None
    if t.recurrence == "anytime":
        db.flush()
        ensure_occurrences(db, t, clock.today())  # fresh instance for the next completion
    db.commit()
    notify(t.assigner, f"{user.display_name} completed a task")
    return occurrence_out(o, user)


class RejectIn(BaseModel):
    reason: str = Field(default="", max_length=2000)


@router.post("/occurrences/{oid}/reject")
def reject(oid: int, body: RejectIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    o = _occurrence(db, oid, user)
    if o.task.assigner_id != user.id:
        raise HTTPException(403, "Only the assigner can reject a completion")
    if o.status != "completed":
        raise HTTPException(400, "Only completed tasks can be rejected")
    if o.approved_at:
        raise HTTPException(400, "This completion was already approved")
    day = o.completed_on
    o.status, o.points_awarded, o.reject_reason = "rejected", 0, body.reason.strip()
    o.completed_at = o.completed_on = None
    resettle_day(db, o.task.partnership, day)
    db.commit()
    notify(o.task.assignee, f"{user.display_name} sent a task back for another try")
    return occurrence_out(o, user)


@router.post("/occurrences/{oid}/approve")
def approve(oid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Acknowledge a completion. Points were already awarded on completion; this just confirms it
    (and makes it final - an approved completion can no longer be rejected)."""
    o = _occurrence(db, oid, user)
    if o.task.assigner_id != user.id:
        raise HTTPException(403, "Only the assigner can approve a completion")
    if o.status != "completed" or o.approved_at:
        raise HTTPException(400, "Only completed, unreviewed tasks can be approved")
    o.approved_at = clock.now()
    db.commit()
    notify(o.task.assignee, f"{user.display_name} approved a task")
    return occurrence_out(o, user)


# ---------------------------------------------------------------- evidence

@router.put("/occurrences/{oid}/evidence")
async def upload_evidence(oid: int, request: Request, user: User = Depends(current_user),
                          db: Session = Depends(get_db)):
    """Raw request body = the file. It is encrypted as it streams in; plaintext never hits disk."""
    master = request.app.state.vault.key()  # 423 if locked, before accepting any bytes
    o = _occurrence(db, oid, user)
    _assert_open_for_assignee(o, user)
    if o.task.proof == "checkbox":
        raise HTTPException(400, "This task does not take evidence")
    if len(o.evidence) >= MAX_EVIDENCE_PER_OCCURRENCE:
        raise HTTPException(400, "Too many files for this task")
    max_bytes = get_settings().max_upload_mb * 1024 * 1024
    if int(request.headers.get("content-length") or 0) > max_bytes:
        raise HTTPException(413, "File too large")

    eid = str(uuid.uuid4())
    path = evidence_path(eid)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    dek = secrets.token_bytes(32)
    try:
        size, head = await encrypt_stream(request.stream(), dek, path, max_bytes)
    except CryptoError:
        raise HTTPException(413, "File too large")
    mime = sniff_mime(head)
    problem = None
    if size == 0:
        problem = (400, "Empty file")
    elif not mime:
        problem = (415, "Unsupported file type. Use JPEG, PNG, HEIC, WebP, GIF, MP4, MOV or WebM.")
    elif not _evidence_matches(o.task.proof, mime):
        problem = (415, f"This task needs a {'photo' if o.task.proof == 'photo' else 'video'}")
    if problem:
        delete_file(path)
        raise HTTPException(*problem)
    e = Evidence(id=eid, occurrence_id=o.id, uploader_id=user.id, mime=mime, size=size,
                 wrapped_key=wrap_key(master, dek, eid))
    db.add(e)
    db.commit()
    return {"id": e.id, "mime": e.mime, "size": e.size}


RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


@router.get("/evidence/{eid}")
def get_evidence(eid: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = db.get(Evidence, eid)
    # Only the two people on the task may view evidence - not even admins.
    if not e or user.id not in (e.occurrence.task.assigner_id, e.occurrence.task.assignee_id):
        raise HTTPException(404, "Not found")
    dek = unwrap_key(request.app.state.vault.key(), e.wrapped_key, e.id)
    start, end, status = 0, e.size - 1, 200
    rng = request.headers.get("range")
    if rng:
        m = RANGE_RE.match(rng.strip())
        if not m or (not m.group(1) and not m.group(2)):
            raise HTTPException(416, "Bad range", headers={"Content-Range": f"bytes */{e.size}"})
        if m.group(1):
            start = int(m.group(1))
            end = min(int(m.group(2)), e.size - 1) if m.group(2) else e.size - 1
        else:
            start = max(0, e.size - int(m.group(2)))
        if start > end or start >= e.size:
            raise HTTPException(416, "Bad range", headers={"Content-Range": f"bytes */{e.size}"})
        status = 206
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start + 1),
        "Cache-Control": "private, no-store",
        "Content-Disposition": "inline",
    }
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{e.size}"
    return StreamingResponse(decrypt_range(dek, evidence_path(e.id), e.size, start, end),
                             status_code=status, media_type=e.mime, headers=headers)


@router.delete("/evidence/{eid}")
def remove_evidence(eid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = db.get(Evidence, eid)
    if not e or user.id not in (e.occurrence.task.assigner_id, e.occurrence.task.assignee_id):
        raise HTTPException(404, "Not found")
    o = e.occurrence
    is_assigner = user.id == o.task.assigner_id
    if not is_assigner and o.status not in ("pending", "rejected"):
        raise HTTPException(403, "Evidence for a completed task can only be deleted by the assigner")
    delete_evidence(db, [e])
    db.commit()
    return {"ok": True}
