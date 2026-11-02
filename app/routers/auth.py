import hashlib
import re
import secrets
from datetime import timedelta
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import clock, vault as vault_mod
from ..crypto import CryptoError, derive_token_key, unwrap_key, wrap_key
from ..deps import (admin_user, current_user, end_session, get_db, hash_password, limiter, start_session,
                    verify_password)
from ..models import AuthSession, Invite, User
from ..notify import send_test

router = APIRouter(prefix="/api")
USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{2,64}$")
TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
INVITE_DAYS = 7


def _vault(request: Request) -> vault_mod.Vault:
    return request.app.state.vault


def me_out(u: User, request: Request | None = None) -> dict:
    d = {"id": u.id, "username": u.username, "display_name": u.display_name, "is_admin": u.is_admin}
    if request is not None:
        d["vault_locked"] = not _vault(request).unlocked
        d["ntfy"] = {"server": u.ntfy_server or "", "topic": u.ntfy_topic or "", "has_token": bool(u.ntfy_token),
                     "default_server": request.app.state.settings.ntfy_server}
    return d


class Credentials(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)


class NewUser(BaseModel):
    username: str
    display_name: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=8, max_length=256)
    is_admin: bool = False


def _validate_username(db: Session, username: str) -> str:
    username = username.strip()
    if not USERNAME_RE.match(username):
        raise HTTPException(400, "Username must be 2-64 characters: letters, numbers, . _ -")
    if db.scalar(select(User).where(func.lower(User.username) == username.lower())):
        raise HTTPException(409, "Username already taken")
    return username


def _create_user(db: Session, body: NewUser, master: bytes, is_admin: bool) -> User:
    u = User(username=_validate_username(db, body.username), display_name=body.display_name.strip(),
             password_hash=hash_password(body.password), is_admin=is_admin)
    db.add(u)
    db.flush()
    vault_mod.wrap_for_user(u, body.password, master)
    return u


# ---------------------------------------------------------------- setup & login

@router.get("/setup")
def setup_status(db: Session = Depends(get_db)):
    return {"needs_setup": db.scalar(select(func.count(User.id))) == 0}


@router.post("/setup")
def setup(body: NewUser, request: Request, response: Response, db: Session = Depends(get_db)):
    """First person to open the app becomes the admin (admin is just account management)."""
    if db.scalar(select(func.count(User.id))) > 0:
        raise HTTPException(400, "Already set up")
    v = _vault(request)
    recovery = vault_mod.initialize(db, v)
    u = _create_user(db, body, v.key(), is_admin=True)
    db.commit()
    start_session(db, response, u)
    return me_out(u, request) | {"recovery_key": recovery}


@router.post("/login")
def login(body: Credentials, request: Request, response: Response, db: Session = Depends(get_db)):
    key = f"{request.client.host if request.client else '?'}|{body.username.lower()}"
    limiter.check(key)
    u = db.scalar(select(User).where(func.lower(User.username) == body.username.strip().lower()))
    if not u or not u.active or not verify_password(u.password_hash, body.password):
        limiter.fail(key)
        raise HTTPException(401, "Invalid username or password")
    limiter.reset(key)
    vault_mod.on_password_login(db, _vault(request), u, body.password)
    start_session(db, response, u)
    return me_out(u, request)


@router.post("/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    end_session(db, request, response)
    return {"ok": True}


@router.get("/me")
def me(request: Request, user: User = Depends(current_user)):
    return me_out(user, request)


class NtfySettings(BaseModel):
    server: str = Field(default="", max_length=255)
    topic: str = Field(default="", max_length=64)
    token: str | None = Field(default=None, max_length=255)  # None = keep, "" = clear


class MeUpdate(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=128)
    current_password: str | None = None
    new_password: str | None = Field(default=None, min_length=8, max_length=256)
    ntfy: NtfySettings | None = None


@router.patch("/me")
def update_me(body: MeUpdate, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if body.display_name:
        user.display_name = body.display_name.strip()
    if body.new_password:
        if not body.current_password or not verify_password(user.password_hash, body.current_password):
            raise HTTPException(400, "Current password is incorrect")
        v = _vault(request)
        master = vault_mod.unwrap_for_user(user, body.current_password) or (v.key() if v.unlocked else None)
        if master is None:
            raise HTTPException(423, vault_mod.LOCKED)
        v.set(master)
        user.password_hash = hash_password(body.new_password)
        vault_mod.wrap_for_user(user, body.new_password, master)
    if body.ntfy is not None:
        n = body.ntfy
        server = n.server.strip().rstrip("/")
        if server and urlparse(server).scheme not in ("http", "https"):
            raise HTTPException(400, "ntfy server must start with https:// or http://")
        topic = n.topic.strip()
        if topic and not TOPIC_RE.match(topic):
            raise HTTPException(400, "Topic may only contain letters, numbers, - and _")
        user.ntfy_server, user.ntfy_topic = server or None, topic or None
        if n.token is not None:
            user.ntfy_token = n.token.strip() or None
    db.commit()
    return me_out(user, request)


@router.post("/me/ntfy-test")
def ntfy_test(user: User = Depends(current_user)):
    try:
        send_test(user)
    except Exception as e:
        raise HTTPException(400, f"Could not send: {e}")
    return {"ok": True}


# ---------------------------------------------------------------- vault

class UnlockIn(BaseModel):
    password: str | None = Field(default=None, max_length=256)
    recovery_key: str | None = Field(default=None, max_length=100)


@router.post("/vault/unlock")
def unlock(body: UnlockIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    v = _vault(request)
    key = f"unlock|{user.id}"
    limiter.check(key)
    ok = False
    if body.password:
        ok = verify_password(user.password_hash, body.password)
        if ok:
            master = vault_mod.unwrap_for_user(user, body.password)
            if master:
                v.set(master)
            elif not v.unlocked:
                raise HTTPException(400, "Your account has no key copy yet. Ask another user to log in first, "
                                         "or use the recovery key.")
    elif body.recovery_key:
        ok = vault_mod.unlock_with_recovery(db, v, body.recovery_key)
    if not ok:
        limiter.fail(key)
        raise HTTPException(400, "That didn't work - check and try again")
    limiter.reset(key)
    return me_out(user, request)


@router.post("/vault/recovery-key")
def new_recovery_key(request: Request, _: User = Depends(admin_user), db: Session = Depends(get_db)):
    code = vault_mod.rotate_recovery(db, _vault(request).key())
    db.commit()
    return {"recovery_key": code}


# ---------------------------------------------------------------- users (admin)

@router.get("/users")
def list_users(user: User = Depends(current_user), db: Session = Depends(get_db)):
    users = db.scalars(select(User).order_by(User.display_name)).all()
    out = []
    for u in users:
        if not u.active and not user.is_admin:
            continue
        d = me_out(u)
        if user.is_admin:
            d["active"] = u.active
        out.append(d)
    return out


@router.post("/users")
def create_user(body: NewUser, request: Request, _: User = Depends(admin_user), db: Session = Depends(get_db)):
    u = _create_user(db, body, _vault(request).key(), is_admin=body.is_admin)
    db.commit()
    return me_out(u)


class UserUpdate(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=128)
    password: str | None = Field(default=None, min_length=8, max_length=256)
    is_admin: bool | None = None
    active: bool | None = None


@router.patch("/users/{uid}")
def update_user(uid: int, body: UserUpdate, request: Request, admin: User = Depends(admin_user),
                db: Session = Depends(get_db)):
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "User not found")
    if u.id == admin.id and (body.is_admin is False or body.active is False):
        raise HTTPException(400, "You cannot demote or deactivate yourself")
    if body.display_name:
        u.display_name = body.display_name.strip()
    if body.password:
        vault_mod.wrap_for_user(u, body.password, _vault(request).key())
        u.password_hash = hash_password(body.password)
        db.query(AuthSession).filter(AuthSession.user_id == u.id).delete()
    if body.is_admin is not None:
        u.is_admin = body.is_admin
    if body.active is not None:
        u.active = body.active
        if not body.active:
            db.query(AuthSession).filter(AuthSession.user_id == u.id).delete()
    db.commit()
    return me_out(u) | {"active": u.active}


# ---------------------------------------------------------------- invites

def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=clock.now().tzinfo)


def _valid_invite(db: Session, token: str) -> Invite:
    inv = db.scalar(select(Invite).where(Invite.token_hash == _token_hash(token)))
    if not inv or inv.used_by_id or _aware(inv.expires_at) < clock.now():
        raise HTTPException(404, "This invite link is invalid, expired or already used")
    return inv


class InviteIn(BaseModel):
    display_name: str = Field(default="", max_length=128)
    is_admin: bool = False


@router.post("/invites")
def create_invite(body: InviteIn, request: Request, admin: User = Depends(admin_user), db: Session = Depends(get_db)):
    master = _vault(request).key()
    token = secrets.token_urlsafe(32)
    th = _token_hash(token)
    inv = Invite(token_hash=th, created_by_id=admin.id, display_name=body.display_name.strip(),
                 is_admin=body.is_admin, expires_at=clock.now() + timedelta(days=INVITE_DAYS),
                 wrapped_master=wrap_key(derive_token_key(token, b"invite"), master, f"invite:{th}"))
    db.add(inv)
    db.commit()
    return {"id": inv.id, "token": token, "expires_at": inv.expires_at.isoformat()}


@router.get("/invites")
def list_invites(_: User = Depends(admin_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Invite).where(Invite.used_by_id.is_(None)).order_by(Invite.id.desc())).all()
    now = clock.now()
    return [{"id": i.id, "display_name": i.display_name, "is_admin": i.is_admin,
             "expires_at": i.expires_at.isoformat(), "expired": _aware(i.expires_at) < now} for i in rows]


@router.delete("/invites/{iid}")
def delete_invite(iid: int, _: User = Depends(admin_user), db: Session = Depends(get_db)):
    inv = db.get(Invite, iid)
    if inv:
        db.delete(inv)
        db.commit()
    return {"ok": True}


@router.get("/invites/{token}")
def invite_info(token: str, db: Session = Depends(get_db)):
    inv = _valid_invite(db, token)
    return {"display_name": inv.display_name}


class InviteAccept(BaseModel):
    username: str
    display_name: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=8, max_length=256)


@router.post("/invites/{token}/accept")
def accept_invite(token: str, body: InviteAccept, request: Request, response: Response,
                  db: Session = Depends(get_db)):
    inv = _valid_invite(db, token)
    try:
        master = unwrap_key(derive_token_key(token, b"invite"), inv.wrapped_master, f"invite:{inv.token_hash}")
    except CryptoError:
        raise HTTPException(400, "Invite is damaged; ask for a new one")
    u = _create_user(db, NewUser(**body.model_dump(), is_admin=inv.is_admin), master, is_admin=inv.is_admin)
    inv.used_by_id = u.id
    inv.wrapped_master = b""
    db.commit()
    _vault(request).set(master)
    start_session(db, response, u)
    return me_out(u, request)
