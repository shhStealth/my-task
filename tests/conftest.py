import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class FakeClock:
    def __init__(self):
        self.t = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)  # a Monday

    def __call__(self):
        return self.t

    def set(self, y, m, d, h=12):
        self.t = datetime(y, m, d, h, 0, tzinfo=timezone.utc)


@pytest.fixture
def fake_clock(monkeypatch):
    from app import clock
    fc = FakeClock()
    monkeypatch.setattr(clock, "now", fc)
    return fc


class ImmediatePool:
    def submit(self, fn, *a):
        fn(*a)


@pytest.fixture(autouse=True)
def sent(monkeypatch):
    """Capture ntfy notifications instead of sending them: list of (topic, message)."""
    from app import notify
    out = []
    monkeypatch.setattr(notify, "_pool", ImmediatePool())
    monkeypatch.setattr(notify, "post", lambda server, topic, token, message, title="My Task": out.append((topic, message)))
    return out


@pytest.fixture
def app(tmp_path, monkeypatch, fake_clock):
    monkeypatch.setenv("MYTASK_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MYTASK_TZ", "UTC")
    from app.config import get_settings
    get_settings.cache_clear()
    from app.deps import limiter
    limiter.fails.clear()
    from app.main import create_app
    a = create_app(run_background=False)
    yield a
    a.state.engine.dispose()
    get_settings.cache_clear()


def _client(app):
    from fastapi.testclient import TestClient
    c = TestClient(app)
    c.headers["X-MyTask"] = "1"
    return c


@pytest.fixture
def client_factory(app):
    return lambda: _client(app)


@pytest.fixture
def users(app, client_factory):
    """admin 'alice' (User A) and 'bob' (User B), each with their own logged-in client."""
    a = client_factory()
    r = a.post("/api/setup", json={"username": "alice", "display_name": "Alice", "password": "password-a"})
    assert r.status_code == 200, r.text
    r = a.post("/api/users", json={"username": "bob", "display_name": "Bob", "password": "password-b"})
    assert r.status_code == 200, r.text
    bob_id = r.json()["id"]
    b = client_factory()
    assert b.post("/api/login", json={"username": "bob", "password": "password-b"}).status_code == 200
    return a, b, bob_id


@pytest.fixture
def partnership(users):
    a, b, bob_id = users
    r = a.post("/api/partnerships", json={"user_id": bob_id, "target_points": 10, "target_period": "week"})
    assert r.status_code == 200, r.text
    pid = r.json()["id"]
    assert b.post(f"/api/partnerships/{pid}/accept").status_code == 200
    return a, b, pid
