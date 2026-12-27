"""Point targets, period settlement and balances.

At the end of each target period (day/week/month) the member's earned points are compared to the
target. A shortfall is credited to the owner's balance (spendable on special tasks); a surplus is
credited to the member's balance (spendable on rewards). Settlements are recorded so late changes
(e.g. the owner rejecting evidence, or approving a late completion, after the period closed) can be re-settled with a correction.
"""
from datetime import date

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import clock
from .models import LedgerEntry, Occurrence, Partnership, Settlement, Task
from .schedule import mark_missed, ensure_occurrences, period_bounds


def earned(db: Session, p: Partnership, start: date, end: date) -> int:
    q = (
        select(func.coalesce(func.sum(Occurrence.points_awarded), 0))
        .join(Task, Task.id == Occurrence.task_id)
        .where(
            Task.partnership_id == p.id,
            Task.assignee_id == p.member_id,
            Occurrence.status == "completed",
            Occurrence.completed_on >= start,
            Occurrence.completed_on <= end,
            or_(Occurrence.late.is_(False), Occurrence.approved_at.is_not(None)),
        )
    )
    return int(db.scalar(q) or 0)


def target_for(p: Partnership, start: date, end: date) -> int:
    """Target for [start, end], prorated if it's only part of a full period (e.g. first week)."""
    fs, fe = period_bounds(start, p.target_period)
    full_days = (fe - fs).days + 1
    days = (end - start).days + 1
    return round(p.target_points * days / full_days)


def add_ledger(db: Session, p: Partnership, account: str, amount: int, reason: str) -> None:
    if amount:
        db.add(LedgerEntry(partnership_id=p.id, account=account, amount=amount, reason=reason[:255]))


def balances(db: Session, p: Partnership) -> dict[str, int]:
    rows = db.execute(
        select(LedgerEntry.account, func.sum(LedgerEntry.amount))
        .where(LedgerEntry.partnership_id == p.id)
        .group_by(LedgerEntry.account)
    ).all()
    out = {"owner": 0, "member": 0}
    out.update({a: int(s) for a, s in rows})
    return out


def _fmt(start: date, end: date) -> str:
    return start.isoformat() if start == end else f"{start.isoformat()} to {end.isoformat()}"


def settle(db: Session, p: Partnership, today: date) -> None:
    if p.status != "active" or p.settled_through is None:
        return
    start = p.settled_through
    while True:
        fs, fe = period_bounds(start, p.target_period)
        if fe >= today:  # period still running
            break
        target = target_for(p, start, fe)
        e = earned(db, p, start, fe)
        md, od = max(0, e - target), max(0, target - e)
        db.add(Settlement(partnership_id=p.id, period_start=start, period_end=fe, target=target,
                          earned=e, member_delta=md, owner_delta=od))
        add_ledger(db, p, "member", md, f"Exceeded target {_fmt(start, fe)} ({e}/{target})")
        add_ledger(db, p, "owner", od, f"Target missed {_fmt(start, fe)} ({e}/{target})")
        start = fe.fromordinal(fe.toordinal() + 1)
    p.settled_through = start


def counts_towards_points(db: Session, p: Partnership, day: date) -> bool:
    """False for days before the connection started, which belong to no period."""
    if p.settled_through is None:
        return False
    return day >= p.settled_through or db.scalar(select(Settlement.id).where(
        Settlement.partnership_id == p.id, Settlement.period_start <= day, Settlement.period_end >= day)) is not None


def resettle_day(db: Session, p: Partnership, day: date | None) -> None:
    """Re-run settlement for an already-settled period containing `day`, booking any difference."""
    if day is None:
        return
    s = db.scalar(select(Settlement).where(Settlement.partnership_id == p.id,
                                           Settlement.period_start <= day, Settlement.period_end >= day))
    if not s:
        return
    db.flush()
    e = earned(db, p, s.period_start, s.period_end)
    md, od = max(0, e - s.target), max(0, s.target - e)
    label = _fmt(s.period_start, s.period_end)
    add_ledger(db, p, "member", md - s.member_delta, f"Correction for {label} ({e}/{s.target})")
    add_ledger(db, p, "owner", od - s.owner_delta, f"Correction for {label} ({e}/{s.target})")
    s.earned, s.member_delta, s.owner_delta = e, md, od


def sync_partnership(db: Session, p: Partnership, today: date | None = None) -> None:
    """Bring a partnership up to date: create due occurrences, mark missed ones, settle periods."""
    today = today or clock.today()
    for t in p.tasks:
        ensure_occurrences(db, t, today)
    db.flush()
    mark_missed(db, [t.id for t in p.tasks], today)
    settle(db, p, today)


def current_progress(db: Session, p: Partnership, today: date) -> dict:
    fs, fe = period_bounds(today, p.target_period)
    start = max(fs, p.settled_through or fs)
    target = target_for(p, start, fe)
    return {"period_start": start.isoformat(), "period_end": fe.isoformat(),
            "earned": earned(db, p, start, fe), "target": target, "full_target": p.target_points,
            "prorated": start > fs, "days": (fe - start).days + 1, "full_days": (fe - fs).days + 1}


def close_partial_period(db: Session, p: Partnership, today: date) -> None:
    """Settle [settled_through, yesterday] under the current rules (used before changing the period type)."""
    if p.status != "active" or p.settled_through is None or p.settled_through >= today:
        return
    start, end = p.settled_through, date.fromordinal(today.toordinal() - 1)
    target, e = target_for(p, start, end), earned(db, p, start, end)
    md, od = max(0, e - target), max(0, target - e)
    db.add(Settlement(partnership_id=p.id, period_start=start, period_end=end, target=target,
                      earned=e, member_delta=md, owner_delta=od))
    add_ledger(db, p, "member", md, f"Exceeded target {_fmt(start, end)} ({e}/{target}, period changed)")
    add_ledger(db, p, "owner", od, f"Target missed {_fmt(start, end)} ({e}/{target}, period changed)")
    p.settled_through = today
