"""Push notifications through ntfy (https://ntfy.sh or self-hosted).

Messages are deliberately vague ("Alice assigned you a task"): no task titles, notes or links to
evidence, because anyone who learns a topic name on a public ntfy server can read its messages.
"""
import json
import logging
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from .config import get_settings
from .models import User

log = logging.getLogger("mytask.notify")
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ntfy")


def _target(user: User) -> tuple[str, str, str | None] | None:
    if not user.ntfy_topic or not user.active:
        return None
    return (user.ntfy_server or get_settings().ntfy_server).rstrip("/"), user.ntfy_topic, user.ntfy_token


def post(server: str, topic: str, token: str | None, message: str, title: str = "My Task") -> None:
    body = {"topic": topic, "title": title, "message": message, "tags": ["white_check_mark"]}
    if get_settings().public_url:
        body["click"] = get_settings().public_url
    req = urllib.request.Request(server, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=10) as r:
        r.read()


def _safe_post(*args) -> None:
    try:
        post(*args)
    except Exception as e:  # never let notifications break the app
        log.warning("ntfy delivery failed: %s", e)


def notify(user: User | None, message: str) -> None:
    """Fire-and-forget notification to `user`, if they've configured a topic."""
    t = _target(user) if user else None
    if t:
        _pool.submit(_safe_post, *t, message)


def send_test(user: User) -> None:
    """Synchronous, so the UI can report errors."""
    t = _target(user)
    if not t:
        raise ValueError("Set a topic first")
    post(*t, "Test notification - notifications are working.")
