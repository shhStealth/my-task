import re
import secrets
import uuid
from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..crypto import (CryptoError, decrypt_range, encrypt_stream, delete_file, sniff_mime, unwrap_key,
                      wrap_key)
from ..deps import current_user, get_db, get_partnership
from ..models import Evidence, Occurrence, Partnership, Task, User
from ..notify import notify
from ..points import counts_towards_points, resettle_day, sync_partnership
from ..schedule import FAR_FUTURE, ensure_occurrences, is_open, remaining_on, reschedule
from ..serialize import gallery_item_out, occurrence_out, task_out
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
    recurrence: Literal["once", "daily", "weekly", "monthly", "days", "anytime"] | None = None
    weekdays: list[int] | None = None
    start_date: date | None = None
    due_date: date | None = None  # null clears it
    max_per_day: int | None = Field(default=None, ge=1, le=50)

    @model_validator(mode="after")
    def _check(self):
        if any(d < 0 or d > 6 for d in self.weekdays or []):
            raise ValueError("weekdays must be 0 (Mon) - 6 (Sun)")
        return self


@router.patch("/tasks/{tid}")
def update_task(tid: int, body: TaskUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Edit a task. Schedule changes apply from today on; finished and missed instances, and points
    already earned, stay as they are."""
    t = _task(db, tid, user)
    if t.assigner_id != user.id:
        raise HTTPException(403, "Only the assigner can edit this task")
    today = clock.today()
    sync_partnership(db, t.partnership, today)  # book everything up to now under the old schedule
    sent = body.model_dump(exclude_unset=True)
    data = {k: v for k, v in sent.items() if v is not None}

    old = (t.recurrence, t.weekdays)
    recurrence = data.get("recurrence", t.recurrence)
    weekdays = 0
    if recurrence == "days":
        weekdays = sum(1 << d for d in set(data["weekdays"])) if "weekdays" in data else t.weekdays
        if not weekdays:
            raise HTTPException(400, "Pick at least one day of the week")
    # Anything up to today means "already started".
    start = max(data.get("start_date", t.start_date), today)
    rescheduled = (recurrence, weekdays) != old or start != max(t.start_date, today)
    due = (sent["due_date"] if "due_date" in sent else t.due_date) if recurrence == "once" else None
    if due and due < (start if rescheduled else t.start_date):
        raise HTTPException(400, "Due date is before start date")
    if rescheduled:
        if not t.active:
            raise HTTPException(400, "This task is archived")
        if t.kind != "normal":  # bought with points, for one task
            if recurrence != "once":
                raise HTTPException(400, "Special and reward tasks can't repeat")
            if any(o.status in ("completed", "auto_completed") for o in t.occurrences):
                raise HTTPException(400, "This task is already done")

    for k in ("title", "description"):
        if k in data:
            setattr(t, k, data[k].strip())
    if "points" in data and t.kind == "normal":  # special / reward tasks never award points
        t.points = data["points"]
    if "proof" in data:
        t.proof = data["proof"]
    t.max_per_day = data.get("max_per_day", t.max_per_day) if recurrence == "anytime" else 1
    due_changed, t.due_date = due != t.due_date, due
    if rescheduled:
        t.recurrence, t.weekdays, t.start_date = recurrence, weekdays, start
        reschedule(db, t, old[0] == "anytime", today)
    elif due_changed:
        end = due or FAR_FUTURE
        for o in t.occurrences:
            # Older ones are left over from before the task became one-time.
            if o.status in ("pending", "rejected", "missed") and o.window_start >= t.start_date:
                o.window_end = end
                if o.status == "missed" and end >= today:
                    o.status = "pending"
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

# Late completions stay visible to both sides, however old the day, until the assigner has decided.
AWAITING_APPROVAL = and_(Occurrence.status == "completed", Occurrence.late.is_(True), Occurrence.approved_at.is_(None))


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
                              or_(Occurrence.completed_on >= today - timedelta(days=6), AWAITING_APPROVAL))
    done.sort(key=lambda o: o.completed_at, reverse=True)
    # Rejected after the window closed: not open today, but can be redone for the day it was due.
    sent_back = _query_occurrences(db, Task.assignee_id == user.id, Task.active.is_(True),
                                   Task.recurrence != "anytime", Occurrence.status == "rejected",
                                   Occurrence.window_end < today, Occurrence.window_start <= Occurrence.window_end,
                                   Occurrence.window_end >= today - timedelta(days=14))
    sent_back.sort(key=lambda o: o.window_end)
    open_out = [x for x in (occurrence_out(o, user, today) for o in open_) if x["open"]]
    return {"today": today.isoformat(), "open": open_out,
            "done": [occurrence_out(o, user, today) for o in done],
            "sent_back": [{"id": o.id, "title": o.task.title, "day": o.window_end.isoformat()} for o in sent_back
                          if counts_towards_points(db, o.task.partnership, o.window_end)]}


@router.get("/day/{day}")
def day_view(day: date, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """An earlier day: what I can still complete for it, and what I completed on it."""
    _sync(db, user)
    today = clock.today()
    if day >= today:
        raise HTTPException(400, "Pick a day in the past")
    candidates = _query_occurrences(
        db, Task.assignee_id == user.id, Task.active.is_(True),
        Occurrence.status.in_(["pending", "rejected", "missed"]),
        or_(Task.recurrence == "anytime", and_(Occurrence.window_start <= day, Occurrence.window_end >= day)))
    open_ = [o for o in candidates
             if is_open(db, o, day, today) and counts_towards_points(db, o.task.partnership, day)]
    open_.sort(key=lambda o: (o.window_end, o.task.title.lower()))
    done = _query_occurrences(db, Task.assignee_id == user.id,
                              Occurrence.status.in_(["completed", "auto_completed"]), Occurrence.completed_on == day)
    done.sort(key=lambda o: o.completed_at, reverse=True)
    return {"today": today.isoformat(), "day": day.isoformat(),
            "open": [occurrence_out(o, user, today, day) for o in open_],
            "done": [occurrence_out(o, user, today, day) for o in done]}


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
                                or_(Occurrence.completed_on >= since, AWAITING_APPROVAL,
                                    (Occurrence.status.in_(["missed", "rejected"])) & (Occurrence.window_end >= since)
                                    & (Occurrence.window_end < today)))
    recent.sort(key=lambda o: (o.completed_on or o.window_end), reverse=True)
    waiting_out = [x for x in (occurrence_out(o, user, today) for o in waiting) if x["open"]]
    return {"today": today.isoformat(), "waiting": waiting_out,
            "recent": [occurrence_out(o, user, today) for o in recent]}


def _assert_open_for_assignee(db: Session, o: Occurrence, user: User, day: date) -> None:
    today, t = clock.today(), o.task
    if t.assignee_id != user.id:
        raise HTTPException(403, "This task is not assigned to you")
    if day > today:
        raise HTTPException(400, "That day hasn't happened yet")
    if t.recurrence == "anytime" and t.active and o.status == "pending" and remaining_on(db, t, day) <= 0:
        times = f"{t.max_per_day or 1} time{'s' if (t.max_per_day or 1) != 1 else ''}"
        raise HTTPException(400, f"Already done {times} today - try again tomorrow" if day == today
                            else f"Already done {times} that day")
    if not is_open(db, o, day, today):
        raise HTTPException(400, "This task is not open for completion")
    if day < today and not counts_towards_points(db, t.partnership, day):
        raise HTTPException(400, "That day is before this connection started")


def _evidence_matches(proof: str, mime: str) -> bool:
    return (proof == "media" or (proof == "photo" and mime.startswith("image/"))
            or (proof == "video" and mime.startswith("video/")))


class CompleteIn(BaseModel):
    note: str = Field(default="", max_length=2000)
    day: date | None = None  # an earlier day to complete it for (needs approval); default today


@router.post("/occurrences/{oid}/complete")
def complete(oid: int, body: CompleteIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    o = _occurrence(db, oid, user)
    today = clock.today()
    day = body.day or today
    _assert_open_for_assignee(db, o, user, day)
    t = o.task
    if t.proof != "checkbox" and not any(_evidence_matches(t.proof, e.mime) for e in o.evidence):
        need = {"photo": "a photo", "video": "a video", "media": "a photo or video"}[t.proof]
        raise HTTPException(400, f"Upload {need} as evidence before completing this task")
    p = t.partnership
    o.status, o.completed_at, o.completed_on = "completed", clock.now(), day
    o.late = day < today
    o.points_awarded = t.points if (t.kind == "normal" and t.assignee_id == p.member_id) else 0
    o.note, o.reject_reason, o.approved_at = body.note.strip(), "", None
    if t.recurrence == "anytime":
        db.flush()
        ensure_occurrences(db, t, today)  # fresh instance for the next completion
    db.commit()
    notify(t.assigner, f"{user.display_name} completed a task" + (" late and needs your approval" if o.late else ""))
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
    o.late = False
    resettle_day(db, o.task.partnership, day)
    db.commit()
    notify(o.task.assignee, f"{user.display_name} sent a task back for another try")
    return occurrence_out(o, user)


@router.post("/occurrences/{oid}/approve")
def approve(oid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Confirm a completion and make it final (it can no longer be rejected). Points for an on-time
    completion already counted. Points for a late one start counting now, for the period of the day it
    was done; if that period is already settled, both balances are corrected."""
    o = _occurrence(db, oid, user)
    if o.task.assigner_id != user.id:
        raise HTTPException(403, "Only the assigner can approve a completion")
    if o.status != "completed" or o.approved_at:
        raise HTTPException(400, "Only completed, unreviewed tasks can be approved")
    o.approved_at = clock.now()
    if o.late:
        resettle_day(db, o.task.partnership, o.completed_on)
    db.commit()
    notify(o.task.assignee, f"{user.display_name} approved a task")
    return occurrence_out(o, user)


# ---------------------------------------------------------------- evidence

@router.put("/occurrences/{oid}/evidence")
async def upload_evidence(oid: int, request: Request, day: date | None = None, user: User = Depends(current_user),
                          db: Session = Depends(get_db)):
    """Raw request body = the file. It is encrypted as it streams in; plaintext never hits disk."""
    master = request.app.state.vault.key()  # 423 if locked, before accepting any bytes
    o = _occurrence(db, oid, user)
    _assert_open_for_assignee(db, o, user, day or clock.today())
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


@router.get("/gallery")
def gallery(before: str | None = None, limit: int = 40, user: User = Depends(current_user),
            db: Session = Depends(get_db)):
    """All evidence on tasks I assigned or was assigned, newest first. `before` = last id already loaded."""
    limit = max(1, min(limit, 100))
    q = (select(Evidence).join(Occurrence).join(Task)
         .where(or_(Task.assigner_id == user.id, Task.assignee_id == user.id)))
    if before:
        last = db.get(Evidence, before)
        if not last or user.id not in (last.occurrence.task.assigner_id, last.occurrence.task.assignee_id):
            raise HTTPException(404, "Not found")
        q = q.where(or_(Evidence.created_at < last.created_at,
                        and_(Evidence.created_at == last.created_at, Evidence.id < last.id)))
    rows = db.scalars(q.order_by(Evidence.created_at.desc(), Evidence.id.desc()).limit(limit + 1)).all()
    return {"items": [gallery_item_out(e) for e in rows[:limit]], "more": len(rows) > limit}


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
    if not is_assigner and o.status not in ("pending", "rejected", "missed"):
        raise HTTPException(403, "Evidence for a completed task can only be deleted by the assigner")
    delete_evidence(db, [e])
    db.commit()
    return {"ok": True}
