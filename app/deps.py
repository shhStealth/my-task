import hashlib
import secrets
import time
from collections import defaultdict, deque
from datetime import timedelta

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import clock
from .config import get_settings
from .models import AuthSession, Partnership, User

COOKIE = "mytask_session"
_ph = PasswordHasher()


def hash_password(pw: str) -> str:
    return _ph.hash(pw)


def verify_password(hash_: str, pw: str) -> bool:
    try:
        return _ph.verify(hash_, pw)
    except VerificationError:
        return False
    except Exception:
        return False


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def get_db(request: Request):
    db = request.app.state.SessionLocal()
    try:
        yield db
    finally:
        db.close()


def start_session(db: Session, response: Response, user: User) -> None:
    s = get_settings()
    token = secrets.token_urlsafe(32)
    db.add(AuthSession(token_hash=_token_hash(token), user_id=user.id,
                       expires_at=clock.now() + timedelta(days=s.session_days)))
    db.commit()
    response.set_cookie(COOKIE, token, max_age=s.session_days * 86400, httponly=True,
                        secure=s.secure_cookies, samesite="strict", path="/")


def end_session(db: Session, request: Request, response: Response) -> None:
    token = request.cookies.get(COOKIE)
    if token:
        sess = db.scalar(select(AuthSession).where(AuthSession.token_hash == _token_hash(token)))
        if sess:
            db.delete(sess)
            db.commit()
    response.delete_cookie(COOKIE, path="/")


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    token = request.cookies.get(COOKIE)
    if not token:
        raise HTTPException(401, "Not logged in")
    sess = db.scalar(select(AuthSession).where(AuthSession.token_hash == _token_hash(token)))
    if not sess:
        raise HTTPException(401, "Not logged in")
    exp = sess.expires_at if sess.expires_at.tzinfo else sess.expires_at.replace(tzinfo=clock.now().tzinfo)
    if exp < clock.now() or not sess.user.active:
        db.delete(sess)
        db.commit()
        raise HTTPException(401, "Session expired")
    return sess.user


def admin_user(user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(403, "Admin only")
    return user


def get_partnership(db: Session, pid: int, user: User, *, role: str | None = None,
                    active: bool = True) -> Partnership:
    p = db.get(Partnership, pid)
    if not p or user.id not in (p.owner_id, p.member_id):
        raise HTTPException(404, "Partnership not found")
    if role == "owner" and p.owner_id != user.id:
        raise HTTPException(403, "Only the task assigner can do this")
    if role == "member" and p.member_id != user.id:
        raise HTTPException(403, "Only the assignee can do this")
    if active and p.status != "active":
        raise HTTPException(400, "Partnership is not active yet")
    return p


class LoginLimiter:
    """Simple in-memory brute-force protection: N failures per window per IP+username."""

    def __init__(self, limit: int = 10, window_s: int = 900):
        self.limit, self.window = limit, window_s
        self.fails: dict[str, deque] = defaultdict(deque)

    def _prune(self, key: str) -> deque:
        q = self.fails[key]
        cutoff = time.monotonic() - self.window
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def check(self, key: str) -> None:
        if len(self._prune(key)) >= self.limit:
            raise HTTPException(429, "Too many failed attempts, try again later")

    def fail(self, key: str) -> None:
        self._prune(key).append(time.monotonic())

    def reset(self, key: str) -> None:
        self.fails.pop(key, None)


limiter = LoginLimiter()
