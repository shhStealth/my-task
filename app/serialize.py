from datetime import date

from . import clock
from .models import Evidence, Occurrence, Partnership, Purchase, RewardItem, Task, User
from sqlalchemy.orm import object_session

from .schedule import FAR_FUTURE, next_due, remaining_today

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def user_brief(u: User) -> dict:
    return {"id": u.id, "username": u.username, "display_name": u.display_name}


def iso(d) -> str | None:
    return d.isoformat() if d else None


def task_out(t: Task, today: date | None = None) -> dict:
    today = today or clock.today()
    return {
        "id": t.id, "partnership_id": t.partnership_id, "title": t.title, "description": t.description,
        "points": t.points, "proof": t.proof, "recurrence": t.recurrence,
        "weekdays": [i for i in range(7) if t.weekdays & (1 << i)], "max_per_day": t.max_per_day or 1,
        "start_date": iso(t.start_date), "due_date": iso(t.due_date), "kind": t.kind, "active": t.active,
        "assigner": user_brief(t.assigner), "assignee": user_brief(t.assignee),
        "next_due": iso(next_due(t, today)),
    }


def evidence_out(e: Evidence) -> dict:
    return {"id": e.id, "mime": e.mime, "size": e.size, "created_at": iso(e.created_at)}


def occurrence_out(o: Occurrence, user: User, today: date | None = None) -> dict:
    today = today or clock.today()
    t = o.task
    is_open = o.window_start <= today <= o.window_end and o.status in ("pending", "rejected") and t.active
    remaining = None
    if t.recurrence == "anytime":
        remaining = remaining_today(object_session(o), t, today)
        is_open = t.active and o.status == "pending" and remaining > 0
    return {
        "id": o.id,
        "task": {"id": t.id, "title": t.title, "description": t.description, "points": t.points,
                 "proof": t.proof, "kind": t.kind, "recurrence": t.recurrence,
                 "max_per_day": t.max_per_day or 1,
                 "partnership_id": t.partnership_id,
                 "assigner": user_brief(t.assigner), "assignee": user_brief(t.assignee)},
        "window_start": iso(o.window_start),
        "window_end": None if o.window_end == FAR_FUTURE else iso(o.window_end),
        "status": o.status, "completed_at": iso(o.completed_at), "points_awarded": o.points_awarded,
        "note": o.note, "reject_reason": o.reject_reason,
        "evidence": [evidence_out(e) for e in o.evidence],
        "open": is_open, "remaining_today": remaining,
        "can_complete": is_open and user.id == t.assignee_id,
        "approved": o.approved_at is not None,
        "can_approve": o.status == "completed" and o.approved_at is None and user.id == t.assigner_id,
        "can_reject": o.status == "completed" and o.approved_at is None and user.id == t.assigner_id,
    }


def reward_out(r: RewardItem) -> dict:
    return {"id": r.id, "partnership_id": r.partnership_id, "buyer": r.buyer, "type": r.type,
            "name": r.name, "description": r.description, "cost": r.cost, "active": r.active}


def purchase_out(p: Purchase) -> dict:
    return {"id": p.id, "partnership_id": p.partnership_id, "item_type": p.item_type, "item_name": p.item_name,
            "buyer": user_brief(p.buyer), "cost": p.cost, "status": p.status, "note": p.note,
            "task_id": p.task_id, "occurrence_id": p.occurrence_id, "created_at": iso(p.created_at)}


def partnership_brief(p: Partnership, user: User) -> dict:
    role = "owner" if p.owner_id == user.id else "member"
    return {"id": p.id, "role": role, "status": p.status, "owner": user_brief(p.owner),
            "member": user_brief(p.member), "target_points": p.target_points,
            "target_period": p.target_period,
            "awaiting_me": p.status == "pending" and (p.initiated_by_id or p.owner_id) != user.id}
