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


def reschedule(db: Session, task: Task, was_anytime: bool, today: date) -> None:
    """Apply an edited schedule from today on (task.start_date must be today or later). Finished and
    missed instances are left alone. The open instance moves to the new schedule, along with any
    evidence or rejection; if the new schedule has nothing for today, it stays open until tonight."""
    if was_anytime:
        # These were never reopenable: close them, or their endless window would now reopen them.
        for o in task.occurrences:
            if o.status == "rejected" and o.window_end == FAR_FUTURE:
                o.window_end = o.window_start - ONE

    if task.recurrence == "anytime":
        window = (task.start_date, FAR_FUTURE)
    elif task.recurrence == "once":
        window = (task.start_date, task.due_date or FAR_FUTURE)
    else:
        window = next(iter(task_windows(task, today, today)), None)
        if window:
            # Already done in this period (e.g. daily -> weekly after doing it on Monday)? Then start with the next.
            first = {"weekly": week_bounds, "monthly": month_bounds}.get(task.recurrence, lambda d: (d, d))(today)[0]
            if any(o.status in ("completed", "auto_completed") and first <= o.completed_on <= today
                   for o in task.occurrences):
                window = None
    if task.recurrence == "once" and window[0] <= today and completions_on(db, task, today):
        window = None

    reusable = ("pending",) if task.recurrence == "anytime" else ("pending", "rejected")
    open_ = [o for o in task.occurrences if o.status in ("pending", "rejected") and o.window_end >= today]
    open_.sort(key=lambda o: (bool(o.evidence), o.status == "rejected", o.id), reverse=True)
    for o in open_:
        if window and o.status in reusable:
            o.window_start, o.window_end = window
            window = None
        elif o.status == "pending" and not o.evidence:
            db.delete(o)
        else:
            o.window_start, o.window_end = min(o.window_start, today), today
    if window and task.recurrence != "anytime":  # ensure_occurrences looks after "anytime"
        db.add(Occurrence(task_id=task.id, window_start=window[0], window_end=window[1], status="pending"))
    task.generated_through = max(today, task.start_date) if task.recurrence == "once" else today
    db.flush()
    db.expire(task, ["occurrences"])
    ensure_occurrences(db, task, today)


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
