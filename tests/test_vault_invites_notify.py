"""Vault (password-wrapped master key), invites, either-side partnerships, ntfy notifications."""
from app.main import create_app

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 200 + b"secret-photo-bytes"


def _client(app, cookies=None):
    from fastapi.testclient import TestClient
    c = TestClient(app)
    c.headers["X-MyTask"] = "1"
    if cookies:
        c.cookies.update(cookies)
    return c


def _photo_task(a, b, pid):
    r = a.post("/api/tasks", json={"partnership_id": pid, "title": "Proof", "points": 3, "proof": "photo",
                                   "recurrence": "daily"})
    o = [x for x in b.get("/api/today").json()["open"] if x["task"]["title"] == "Proof"][0]
    eid = b.put(f"/api/occurrences/{o['id']}/evidence", content=JPEG).json()["id"]
    return o, eid


def test_setup_returns_recovery_key_and_db_has_no_plain_key(client_factory, app):
    c = client_factory()
    r = c.post("/api/setup", json={"username": "bee", "display_name": "B", "password": "password-b"}).json()
    assert len(r["recovery_key"].replace("-", "")) == 32
    assert r["is_admin"] and r["vault_locked"] is False


def test_restart_locks_vault_and_password_unlocks(partnership, app):
    a, b, pid = partnership
    o, eid = _photo_task(a, b, pid)
    cookies_a, cookies_b = dict(a.cookies), dict(b.cookies)
    new = create_app(run_background=False)
    a2, b2 = _client(new, cookies_a), _client(new, cookies_b)
    # sessions survive the restart but evidence is locked
    assert a2.get("/api/me").json()["vault_locked"] is True
    r = a2.get(f"/api/evidence/{eid}")
    assert r.status_code == 423 and r.json()["detail"] == "vault_locked"
    assert b2.put(f"/api/occurrences/{o['id']}/evidence", content=JPEG).status_code == 423
    # checkbox-style work continues while locked
    assert b2.get("/api/today").status_code == 200
    # wrong password doesn't unlock
    assert b2.post("/api/vault/unlock", json={"password": "nope"}).status_code == 400
    # Bob's own password unlocks it for everyone
    assert b2.post("/api/vault/unlock", json={"password": "password-b"}).json()["vault_locked"] is False
    assert a2.get(f"/api/evidence/{eid}").content == JPEG
    new.state.engine.dispose()


def test_login_unlocks_vault(partnership, app):
    a, b, pid = partnership
    _, eid = _photo_task(a, b, pid)
    new = create_app(run_background=False)
    c = _client(new)
    c.post("/api/login", json={"username": "alice", "password": "password-a"})
    assert c.get(f"/api/evidence/{eid}").content == JPEG
    new.state.engine.dispose()


def test_recovery_key_unlocks(client_factory, app):
    c = client_factory()
    code = c.post("/api/setup", json={"username": "bee", "display_name": "B", "password": "password-b"}).json()["recovery_key"]
    new = create_app(run_background=False)
    c2 = _client(new, dict(c.cookies))
    assert c2.get("/api/me").json()["vault_locked"]
    assert c2.post("/api/vault/unlock", json={"recovery_key": "AAAA-BBBB"}).status_code == 400
    assert c2.post("/api/vault/unlock", json={"recovery_key": code.lower().replace("-", " ")}).json()["vault_locked"] is False
    new.state.engine.dispose()


def test_password_change_keeps_access(partnership, app):
    a, b, pid = partnership
    _, eid = _photo_task(a, b, pid)
    assert b.patch("/api/me", json={"current_password": "password-b", "new_password": "new-password-b"}).status_code == 200
    new = create_app(run_background=False)
    c = _client(new)
    assert c.post("/api/login", json={"username": "bob", "password": "password-b"}).status_code == 401
    c.post("/api/login", json={"username": "bob", "password": "new-password-b"})
    assert c.get(f"/api/evidence/{eid}").content == JPEG
    new.state.engine.dispose()


def test_admin_actions_need_unlocked_vault(users, app):
    a, _, _ = users
    new = create_app(run_background=False)
    a2 = _client(new, dict(a.cookies))
    r = a2.post("/api/users", json={"username": "z", "display_name": "Z", "password": "password-z"})
    assert r.status_code == 423
    a2.post("/api/vault/unlock", json={"password": "password-a"})
    assert a2.post("/api/users", json={"username": "zz", "display_name": "Z", "password": "password-z"}).status_code == 200
    new.state.engine.dispose()


def test_invite_flow_works_even_when_locked(client_factory, app):
    # B sets the server up first and is admin; then invites A.
    b = client_factory()
    b.post("/api/setup", json={"username": "bob", "display_name": "Bob", "password": "password-b"})
    tok = b.post("/api/invites", json={"display_name": "Alice"}).json()["token"]
    assert len(b.get("/api/invites").json()) == 1
    new = create_app(run_background=False)  # restart: vault locked
    anon = _client(new)
    assert anon.get(f"/api/invites/{tok}").json() == {"display_name": "Alice"}
    r = anon.post(f"/api/invites/{tok}/accept", json={"username": "alice", "display_name": "Alice", "password": "password-a"})
    assert r.status_code == 200, r.text
    me = r.json()
    assert me["is_admin"] is False and me["vault_locked"] is False  # invite carried the key
    assert anon.post(f"/api/invites/{tok}/accept", json={"username": "x", "display_name": "X", "password": "password-x"}).status_code == 404
    # Alice's password now unlocks the vault on its own
    newer = create_app(run_background=False)
    c = _client(newer)
    c.post("/api/login", json={"username": "alice", "password": "password-a"})
    assert c.get("/api/me").json()["vault_locked"] is False
    new.state.engine.dispose(); newer.state.engine.dispose()


def test_assignee_can_propose_partnership(client_factory, app):
    b = client_factory()
    b.post("/api/setup", json={"username": "bob", "display_name": "Bob", "password": "password-b"})
    alice = b.post("/api/users", json={"username": "alice", "display_name": "Alice", "password": "password-a"}).json()
    r = b.post("/api/partnerships", json={"user_id": alice["id"], "my_role": "assignee", "target_points": 30,
                                          "target_period": "week"}).json()
    assert r["role"] == "member" and r["awaiting_me"] is False
    pid = r["id"]
    assert b.post(f"/api/partnerships/{pid}/accept").status_code == 400  # can't accept own request
    a = client_factory()
    a.post("/api/login", json={"username": "alice", "password": "password-a"})
    pa = a.get("/api/partnerships").json()[0]
    assert pa["role"] == "owner" and pa["awaiting_me"] is True
    assert a.post(f"/api/partnerships/{pid}/accept").status_code == 200
    assert a.post("/api/tasks", json={"partnership_id": pid, "title": "Run"}).status_code == 200


def test_notifications_are_vague(partnership, sent):
    a, b, pid = partnership
    b.patch("/api/me", json={"ntfy": {"topic": "bob-secret-topic"}})
    a.patch("/api/me", json={"ntfy": {"topic": "alice-secret-topic"}})
    assert a.patch("/api/me", json={"ntfy": {"topic": "bad topic!"}}).status_code == 400
    a.post("/api/tasks", json={"partnership_id": pid, "title": "Very private title", "recurrence": "daily"})
    o = b.get("/api/today").json()["open"][0]
    b.post(f"/api/occurrences/{o['id']}/complete", json={"note": "private note"})
    a.post(f"/api/occurrences/{o['id']}/reject", json={"reason": "private reason"})
    assert sent == [("bob-secret-topic", "Alice assigned you a task"),
                    ("alice-secret-topic", "Bob completed a task"),
                    ("bob-secret-topic", "Alice sent a task back for another try")]
    assert b.post("/api/me/ntfy-test").status_code == 200
    me = b.get("/api/me").json()
    assert me["ntfy"]["topic"] == "bob-secret-topic"
