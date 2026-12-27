"""Turns task definitions into dated occurrences."""
from datetime import date, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .models import Occurrence, Task

FAR_FUTURE = date(9999, 12, 31)
ONE = timedelta(days=1)


def week_bounds(d: date) -> tuple[date, date]:
    s = d - timedelta(days=d.weekday())
    return s, s + timedelta(days=6)


def month_bounds(d: date) -> tuple[date, date]:
    s = d.replace(day=1)
    nxt = (s.replace(day=28) + timedelta(days=4)).replace(day=1)
    return s, nxt - ONE


def period_bounds(d: date, period: str) -> tuple[date, date]:
    if period == "day":
        return d, d
    if period == "week":
        return week_bounds(d)
    if period == "month":
        return month_bounds(d)
    raise ValueError(period)


def task_windows(task: Task, frm: date, to: date) -> list[tuple[date, date]]:
    """All occurrence windows of `task` whose start date falls within [frm, to]."""
    start = max(frm, task.start_date)
    if to < start:
        return []
    r = task.recurrence
    if r == "once":
        return [(task.start_date, task.due_date or FAR_FUTURE)] if frm <= task.start_date <= to else []
    out = []
    if r in ("daily", "days"):
        d = start
        while d <= to:
            if r == "daily" or task.weekdays & (1 << d.weekday()):
                out.append((d, d))
            d += ONE
        return out
    bounds = week_bounds if r == "weekly" else month_bounds
    cur_s, cur_e = bounds(start)
    while True:
        ws = max(cur_s, task.start_date)
        if ws > to:
            break
        if ws >= frm:
            out.append((ws, cur_e))
        cur_s, cur_e = bounds(cur_e + ONE)
    return out


def completions_on(db: Session, task: Task, day: date) -> int:
    return db.scalar(select(func.count(Occurrence.id)).where(
        Occurrence.task_id == task.id, Occurrence.status.in_(["completed", "auto_completed"]),
        Occurrence.completed_on == day)) or 0


def remaining_on(db: Session, task: Task, day: date) -> int:
    """How many more times an "anytime" task can be completed on `day`."""
    return max(0, (task.max_per_day or 1) - completions_on(db, task, day))


def is_open(db: Session, o: Occurrence, day: date, today: date) -> bool:
    """Can `o` be completed for `day`? `day` is today, or an earlier day that is being caught up on."""
    t = o.task
    if not t.active or day > today:
        return False
    if t.recurrence == "anytime":
        return o.status == "pending" and day >= t.start_date and remaining_on(db, t, day) > 0
    statuses = ("pending", "rejected") if day == today else ("pending", "rejected", "missed")
    return o.status in statuses and o.window_start <= day <= o.window_end


def ensure_occurrences(db: Session, task: Task, today: date) -> None:
    if not task.active:
        return
    if task.recurrence == "anytime":
        # Always keep exactly one pending instance to attach evidence to / complete.
        if today >= task.start_date and not db.scalar(select(Occurrence.id).where(
                Occurrence.task_id == task.id, Occurrence.status == "pending")):
            db.add(Occurrence(task_id=task.id, window_start=today, window_end=FAR_FUTURE, status="pending"))
        task.generated_through = today
        return
    frm = task.generated_through + ONE if task.generated_through else task.start_date
    if frm > today:
        return
    for ws, we in task_windows(task, frm, today):
        db.add(Occurrence(task_id=task.id, window_start=ws, window_end=we, status="pending"))
    task.generated_through = today


def mark_missed(db: Session, task_ids: list[int], today: date) -> None:
    if not task_ids:
        return
    db.execute(
        update(Occurrence)
        .where(Occurrence.task_id.in_(task_ids), Occurrence.status == "pending", Occurrence.window_end < today)
        .values(status="missed")
    )


def next_due(task: Task, today: date) -> date | None:
    """First future window start after today (for display)."""
    if not task.active or task.recurrence in ("once", "anytime"):
        return None
    w = task_windows(task, today + ONE, today + timedelta(days=62))
    return w[0][0] if w else None


def occurrences_for_tasks(db: Session, task_ids: list[int]):
    return db.scalars(select(Occurrence).where(Occurrence.task_id.in_(task_ids))).all()
