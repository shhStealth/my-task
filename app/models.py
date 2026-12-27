from datetime import date, datetime
from typing import Optional

from sqlalchemy import (Boolean, Date, DateTime, ForeignKey, Integer, LargeBinary, String, Text,
                        UniqueConstraint)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from . import clock
from .db import Base


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(128))
    password_hash: Mapped[str] = mapped_column(String(255))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Master encryption key, wrapped with a key derived from this user's password (Argon2id).
    kdf_salt: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    wrapped_master: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    ntfy_server: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    ntfy_topic: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    ntfy_token: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: clock.now())


class VaultMeta(Base):
    """Singleton row: the master key wrapped with the recovery key."""
    __tablename__ = "vault_meta"
    id: Mapped[int] = mapped_column(primary_key=True)
    recovery_wrapped: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: clock.now())


class Invite(Base):
    """One-time sign-up link. Carries its own wrapped copy of the master key, so redeeming it works
    even while the vault is locked."""
    __tablename__ = "invites"
    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_by_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    display_name: Mapped[str] = mapped_column(String(128), default="")
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    wrapped_master: Mapped[bytes] = mapped_column(LargeBinary)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_by_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: clock.now())


class AuthSession(Base):
    __tablename__ = "auth_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: clock.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    user: Mapped[User] = relationship()


class Partnership(Base):
    """A link where `owner` (User A) assigns tasks to `member` (User B) and sets B's point target."""
    __tablename__ = "partnerships"
    __table_args__ = (UniqueConstraint("owner_id", "member_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    member_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending | active
    # Either side can propose the link; the other person accepts.
    initiated_by_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    target_points: Mapped[int] = mapped_column(Integer, default=0)
    target_period: Mapped[str] = mapped_column(String(8), default="week")  # day | week | month
    settled_through: Mapped[Optional[date]] = mapped_column(Date, nullable=True)  # first unsettled day
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: clock.now())

    owner: Mapped[User] = relationship(foreign_keys=[owner_id])
    member: Mapped[User] = relationship(foreign_keys=[member_id])
    tasks: Mapped[list["Task"]] = relationship(back_populates="partnership", cascade="all, delete-orphan")
    rewards: Mapped[list["RewardItem"]] = relationship(back_populates="partnership", cascade="all, delete-orphan")
    ledger: Mapped[list["LedgerEntry"]] = relationship(cascade="all, delete-orphan")
    settlements: Mapped[list["Settlement"]] = relationship(cascade="all, delete-orphan")
    purchases: Mapped[list["Purchase"]] = relationship(cascade="all, delete-orphan")


class Task(Base):
    __tablename__ = "tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    partnership_id: Mapped[int] = mapped_column(ForeignKey("partnerships.id", ondelete="CASCADE"), index=True)
    assigner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    assignee_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    points: Mapped[int] = mapped_column(Integer, default=0)
    proof: Mapped[str] = mapped_column(String(16), default="checkbox")  # checkbox | photo | video | media
    recurrence: Mapped[str] = mapped_column(String(16), default="once")  # once|daily|weekly|monthly|days|anytime
    weekdays: Mapped[int] = mapped_column(Integer, default=0)  # bitmask, Monday = bit 0
    # "anytime" tasks: no due date, can be completed up to this many times per day.
    max_per_day: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    start_date: Mapped[date] = mapped_column(Date)
    due_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)  # one-time tasks only
    kind: Mapped[str] = mapped_column(String(16), default="normal")  # normal | special | reward
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    generated_through: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: clock.now())

    partnership: Mapped[Partnership] = relationship(back_populates="tasks")
    assigner: Mapped[User] = relationship(foreign_keys=[assigner_id])
    assignee: Mapped[User] = relationship(foreign_keys=[assignee_id])
    occurrences: Mapped[list["Occurrence"]] = relationship(back_populates="task", cascade="all, delete-orphan")


class Occurrence(Base):
    """One instance of a task that must be completed within [window_start, window_end]."""
    __tablename__ = "occurrences"
    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    window_start: Mapped[date] = mapped_column(Date)
    window_end: Mapped[date] = mapped_column(Date)
    # pending | completed | auto_completed | rejected | missed
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)  # local date, used for settlement
    points_awarded: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str] = mapped_column(Text, default="")
    reject_reason: Mapped[str] = mapped_column(Text, default="")
    approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Submitted for a day that had already passed: completed_on is that earlier day, and the points
    # don't count until the assigner approves.
    late: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    task: Mapped[Task] = relationship(back_populates="occurrences")
    evidence: Mapped[list["Evidence"]] = relationship(back_populates="occurrence", cascade="all, delete-orphan")


class Evidence(Base):
    __tablename__ = "evidence"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)  # uuid4, also the on-disk filename
    occurrence_id: Mapped[int] = mapped_column(ForeignKey("occurrences.id", ondelete="CASCADE"), index=True)
    uploader_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    mime: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer)  # plaintext size
    wrapped_key: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: clock.now())
    occurrence: Mapped[Occurrence] = relationship(back_populates="evidence")
    uploader: Mapped[User] = relationship()


class LedgerEntry(Base):
    """Point movements. account = 'owner' (deficit points) or 'member' (surplus points)."""
    __tablename__ = "ledger"
    id: Mapped[int] = mapped_column(primary_key=True)
    partnership_id: Mapped[int] = mapped_column(ForeignKey("partnerships.id", ondelete="CASCADE"), index=True)
    account: Mapped[str] = mapped_column(String(8))
    amount: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: clock.now())


class Settlement(Base):
    __tablename__ = "settlements"
    __table_args__ = (UniqueConstraint("partnership_id", "period_start"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    partnership_id: Mapped[int] = mapped_column(ForeignKey("partnerships.id", ondelete="CASCADE"), index=True)
    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)
    target: Mapped[int] = mapped_column(Integer)
    earned: Mapped[int] = mapped_column(Integer)
    member_delta: Mapped[int] = mapped_column(Integer)
    owner_delta: Mapped[int] = mapped_column(Integer)


class RewardItem(Base):
    """Something purchasable with points. buyer='member' spends surplus, buyer='owner' spends deficit."""
    __tablename__ = "reward_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    partnership_id: Mapped[int] = mapped_column(ForeignKey("partnerships.id", ondelete="CASCADE"), index=True)
    buyer: Mapped[str] = mapped_column(String(8))
    type: Mapped[str] = mapped_column(String(24))  # auto_complete | assign_to_owner | special_task | custom
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    cost: Mapped[int] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    partnership: Mapped[Partnership] = relationship(back_populates="rewards")


class Purchase(Base):
    __tablename__ = "purchases"
    id: Mapped[int] = mapped_column(primary_key=True)
    partnership_id: Mapped[int] = mapped_column(ForeignKey("partnerships.id", ondelete="CASCADE"), index=True)
    item_id: Mapped[Optional[int]] = mapped_column(ForeignKey("reward_items.id", ondelete="SET NULL"), nullable=True)
    item_type: Mapped[str] = mapped_column(String(24))
    item_name: Mapped[str] = mapped_column(String(200))
    buyer_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    cost: Mapped[int] = mapped_column(Integer)
    # available (token not yet used) | used | pending (custom, awaiting fulfilment) | fulfilled
    status: Mapped[str] = mapped_column(String(16))
    note: Mapped[str] = mapped_column(Text, default="")
    task_id: Mapped[Optional[int]] = mapped_column(ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True)
    occurrence_id: Mapped[Optional[int]] = mapped_column(ForeignKey("occurrences.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: clock.now())
    buyer: Mapped[User] = relationship()
