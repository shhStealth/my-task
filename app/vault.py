"""Holds the master key in memory once unlocked by any user's password (or the recovery key)."""
import secrets
import threading

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from .crypto import (CryptoError, derive_password_key, derive_token_key, new_recovery_key,
                     normalize_recovery_key, unwrap_key, wrap_key)
from .models import User, VaultMeta

LOCKED = "vault_locked"


class Vault:
    def __init__(self) -> None:
        self._key: bytes | None = None
        self._lock = threading.Lock()

    @property
    def unlocked(self) -> bool:
        return self._key is not None

    def key(self) -> bytes:
        """The master key, or HTTP 423 so the client can ask the user to re-enter their password."""
        if self._key is None:
            raise HTTPException(423, LOCKED)
        return self._key

    def set(self, key: bytes) -> None:
        with self._lock:
            self._key = key

    def lock(self) -> None:
        with self._lock:
            self._key = None


def _user_ctx(user: User) -> str:
    return f"user:{user.id}"


def wrap_for_user(user: User, password: str, master: bytes) -> None:
    """Store a copy of the master key that only `password` can open. Call after the user has an id."""
    salt = secrets.token_bytes(16)
    user.kdf_salt = salt
    user.wrapped_master = wrap_key(derive_password_key(password, salt), master, _user_ctx(user))


def unwrap_for_user(user: User, password: str) -> bytes | None:
    if not user.wrapped_master or not user.kdf_salt:
        return None
    try:
        return unwrap_key(derive_password_key(password, user.kdf_salt), user.wrapped_master, _user_ctx(user))
    except CryptoError:
        return None


def initialize(db: Session, vault: Vault) -> str:
    """First-run: create the master key and return the recovery key (shown to the admin once)."""
    master = secrets.token_bytes(32)
    code = new_recovery_key()
    db.add(VaultMeta(id=1, recovery_wrapped=wrap_key(derive_token_key(code, b"recovery"), master, "recovery")))
    vault.set(master)
    return code


def rotate_recovery(db: Session, master: bytes) -> str:
    code = new_recovery_key()
    meta = db.get(VaultMeta, 1)
    meta.recovery_wrapped = wrap_key(derive_token_key(code, b"recovery"), master, "recovery")
    return code


def unlock_with_recovery(db: Session, vault: Vault, code: str) -> bool:
    meta = db.get(VaultMeta, 1)
    if not meta:
        return False
    try:
        vault.set(unwrap_key(derive_token_key(normalize_recovery_key(code), b"recovery"),
                             meta.recovery_wrapped, "recovery"))
        return True
    except CryptoError:
        return False


def on_password_login(db: Session, vault: Vault, user: User, password: str) -> None:
    """After a successful login: unlock the vault if needed, and heal users missing a wrapped copy."""
    if user.wrapped_master:
        if not vault.unlocked:
            master = unwrap_for_user(user, password)
            if master:
                vault.set(master)
    elif vault.unlocked:
        wrap_for_user(user, password, vault.key())
        db.commit()


def is_initialized(db: Session) -> bool:
    return db.scalar(select(VaultMeta.id)) is not None
