from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .. import clock
from ..deps import current_user, get_db, get_partnership
from ..notify import notify
from ..models import LedgerEntry, Occurrence, Partnership, Purchase, RewardItem, Task, User
from ..points import add_ledger, balances, close_partial_period, current_progress, sync_partnership
from ..serialize import iso, partnership_brief, purchase_out, reward_out, task_out
from ..storage import delete_evidence, evidence_for_partnership
from .tasks import TaskIn, build_task

router = APIRouter(prefix="/api")
Period = Literal["day", "week", "month"]


def sync_user(db: Session, user: User) -> list[Partnership]:
    ps = db.scalars(select(Partnership).where(or_(Partnership.owner_id == user.id,
                                                  Partnership.member_id == user.id))).all()
    today = clock.today()
    for p in ps:
        if p.status == "active":
            sync_partnership(db, p, today)
    db.commit()
    return list(ps)


def partnership_out(db: Session, p: Partnership, user: User) -> dict:
    d = partnership_brief(p, user)
    if p.status == "active":
        d["balances"] = balances(db, p)
        d["progress"] = current_progress(db, p, clock.today())
        d["open_purchases"] = db.scalar(select(func.count(Purchase.id)).where(
            Purchase.partnership_id == p.id, Purchase.status.in_(["available", "pending"])))
    return d


@router.get("/partnerships")
def list_partnerships(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return [partnership_out(db, p, user) for p in sync_user(db, user)]


class PartnershipIn(BaseModel):
    user_id: int
    my_role: Literal["assigner", "assignee"] = "assigner"  # either side can propose the link
    target_points: int = Field(ge=0, le=1_000_000)
    target_period: Period = "week"


@router.post("/partnerships")
def create_partnership(body: PartnershipIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    other_user = db.get(User, body.user_id)
    if not other_user or not other_user.active:
        raise HTTPException(404, "User not found")
    if other_user.id == user.id:
        raise HTTPException(400, "Pick someone other than yourself")
    owner, member = (user, other_user) if body.my_role == "assigner" else (other_user, user)
    if db.scalar(select(Partnership).where(Partnership.owner_id == owner.id, Partnership.member_id == member.id)):
        raise HTTPException(409, "That connection already exists (or is waiting to be accepted)")
    p = Partnership(owner_id=owner.id, member_id=member.id, target_points=body.target_points,
                    target_period=body.target_period, status="pending", initiated_by_id=user.id)
    db.add(p)
    db.commit()
    notify(other_user, f"{user.display_name} sent you a My Task connection request")
    return partnership_out(db, p, user)


DEFAULT_REWARDS = [
    ("member", "auto_complete", "Skip a task", "Mark one of your open tasks as done (earns no points).", 20),
    ("member", "assign_to_owner", "Turn the tables", "Assign a one-time task to {owner}.", 40),
    ("owner", "special_task", "Special assignment", "Assign a one-time special task (earns no points).", 10),
]


@router.post("/partnerships/{pid}/accept")
def accept_partnership(pid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = get_partnership(db, pid, user, active=False)
    if p.status != "pending":
        raise HTTPException(400, "Already accepted")
    initiator = p.initiated_by_id or p.owner_id
    if initiator == user.id:
        raise HTTPException(400, "Waiting for the other person to accept")
    p.status = "active"
    p.settled_through = clock.today()
    for buyer, type_, name, desc, cost in DEFAULT_REWARDS:
        db.add(RewardItem(partnership_id=p.id, buyer=buyer, type=type_, name=name,
                          description=desc.format(owner=p.owner.display_name), cost=cost))
    db.commit()
    notify(p.owner if user.id == p.member_id else p.member, f"{user.display_name} accepted your connection request")
    return partnership_out(db, p, user)


class PartnershipUpdate(BaseModel):
    target_points: int | None = Field(default=None, ge=0, le=1_000_000)
    target_period: Period | None = None


@router.patch("/partnerships/{pid}")
def update_partnership(pid: int, body: PartnershipUpdate, user: User = Depends(current_user),
                       db: Session = Depends(get_db)):
    p = get_partnership(db, pid, user, role="owner", active=False)
    if p.status == "active" and body.target_period and body.target_period != p.target_period:
        today = clock.today()
        sync_partnership(db, p, today)
        close_partial_period(db, p, today)
    if body.target_points is not None:
        p.target_points = body.target_points
    if body.target_period:
        p.target_period = body.target_period
    db.commit()
    return partnership_out(db, p, user)


@router.delete("/partnerships/{pid}")
def delete_partnership(pid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = get_partnership(db, pid, user, active=False)
    delete_evidence(db, evidence_for_partnership(db, p.id))
    db.query(Purchase).filter(Purchase.partnership_id == p.id).delete()
    db.delete(p)
    db.commit()
    return {"ok": True}


@router.get("/partnerships/{pid}/ledger")
def ledger(pid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = get_partnership(db, pid, user)
    rows = db.scalars(select(LedgerEntry).where(LedgerEntry.partnership_id == p.id)
                      .order_by(LedgerEntry.id.desc()).limit(200)).all()
    return [{"id": r.id, "account": r.account, "amount": r.amount, "reason": r.reason,
             "created_at": iso(r.created_at)} for r in rows]


# ---------------------------------------------------------------- rewards & purchases

ALLOWED_TYPES = {"member": {"auto_complete", "assign_to_owner", "custom"}, "owner": {"special_task", "custom"}}


@router.get("/partnerships/{pid}/rewards")
def list_rewards(pid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = get_partnership(db, pid, user)
    items = db.scalars(select(RewardItem).where(RewardItem.partnership_id == p.id).order_by(RewardItem.cost)).all()
    if user.id != p.owner_id:
        items = [i for i in items if i.active]
    purchases = db.scalars(select(Purchase).where(Purchase.partnership_id == p.id)
                           .order_by(Purchase.id.desc()).limit(100)).all()
    return {"partnership": partnership_out(db, p, user), "items": [reward_out(i) for i in items],
            "purchases": [purchase_out(x) for x in purchases]}


class RewardIn(BaseModel):
    buyer: Literal["member", "owner"]
    type: Literal["auto_complete", "assign_to_owner", "special_task", "custom"]
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    cost: int = Field(ge=1, le=1_000_000)


@router.post("/partnerships/{pid}/rewards")
def create_reward(pid: int, body: RewardIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = get_partnership(db, pid, user, role="owner")
    if body.type not in ALLOWED_TYPES[body.buyer]:
        raise HTTPException(400, f"A {body.buyer} reward cannot be of type {body.type}")
    r = RewardItem(partnership_id=p.id, **body.model_dump())
    db.add(r)
    db.commit()
    return reward_out(r)


class RewardUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    cost: int | None = Field(default=None, ge=1, le=1_000_000)
    active: bool | None = None


def _reward(db: Session, rid: int) -> RewardItem:
    r = db.get(RewardItem, rid)
    if not r:
        raise HTTPException(404, "Reward not found")
    return r


@router.patch("/rewards/{rid}")
def update_reward(rid: int, body: RewardUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    r = _reward(db, rid)
    get_partnership(db, r.partnership_id, user, role="owner")
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(r, k, v)
    db.commit()
    return reward_out(r)


@router.delete("/rewards/{rid}")
def delete_reward(rid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    r = _reward(db, rid)
    get_partnership(db, r.partnership_id, user, role="owner")
    db.delete(r)
    db.commit()
    return {"ok": True}


class BuyIn(BaseModel):
    occurrence_id: int | None = None
    note: str = Field(default="", max_length=1000)


@router.post("/rewards/{rid}/buy")
def buy_reward(rid: int, body: BuyIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    r = _reward(db, rid)
    p = get_partnership(db, r.partnership_id, user, role=r.buyer)
    if not r.active:
        raise HTTPException(400, "This reward is not available")
    today = clock.today()
    sync_partnership(db, p, today)
    if balances(db, p)[r.buyer] < r.cost:
        raise HTTPException(400, "Not enough points")
    purchase = Purchase(partnership_id=p.id, item_id=r.id, item_type=r.type, item_name=r.name,
                        buyer_id=user.id, cost=r.cost, note=body.note, status="available")
    if r.type == "auto_complete":
        o = db.get(Occurrence, body.occurrence_id or 0)
        if (not o or o.task.partnership_id != p.id or o.task.assignee_id != p.member_id
                or o.status not in ("pending", "rejected") or not (o.window_start <= today <= o.window_end)):
            raise HTTPException(400, "Choose one of your open tasks to skip")
        o.status, o.completed_at, o.completed_on, o.points_awarded = "auto_completed", clock.now(), today, 0
        o.note = f"Skipped using reward: {r.name}"
        purchase.status, purchase.occurrence_id = "used", o.id
    elif r.type == "custom":
        purchase.status = "pending"
    add_ledger(db, p, r.buyer, -r.cost, f"Bought: {r.name}")
    db.add(purchase)
    db.commit()
    if r.type in ("auto_complete", "custom"):
        notify(p.owner if user.id == p.member_id else p.member, f"{user.display_name} used a reward")
    return purchase_out(purchase)


def _purchase(db: Session, pid: int, user: User) -> tuple[Purchase, Partnership]:
    pu = db.get(Purchase, pid)
    if not pu:
        raise HTTPException(404, "Purchase not found")
    return pu, get_partnership(db, pu.partnership_id, user)


@router.post("/purchases/{pid}/use")
def use_purchase(pid: int, body: TaskIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Spend a task-assignment token: special task (owner -> member) or turn-the-tables (member -> owner)."""
    pu, p = _purchase(db, pid, user)
    if pu.buyer_id != user.id or pu.status != "available":
        raise HTTPException(400, "This purchase cannot be used")
    if pu.item_type == "special_task":
        assigner, assignee, kind = p.owner, p.member, "special"
    elif pu.item_type == "assign_to_owner":
        assigner, assignee, kind = p.member, p.owner, "reward"
    else:
        raise HTTPException(400, "This purchase cannot be used to assign a task")
    body.recurrence, body.points = "once", 0
    t = build_task(body, p, assigner, assignee, kind)
    db.add(t)
    db.flush()
    pu.status, pu.task_id = "used", t.id
    sync_partnership(db, p)
    db.commit()
    notify(assignee, f"{user.display_name} assigned you a task")
    return task_out(t)


@router.post("/purchases/{pid}/fulfill")
def fulfill_purchase(pid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    pu, p = _purchase(db, pid, user)
    if pu.status != "pending" or pu.buyer_id == user.id:
        raise HTTPException(400, "Only the other person can mark this reward as fulfilled")
    pu.status = "fulfilled"
    db.commit()
    return purchase_out(pu)
