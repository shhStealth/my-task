from datetime import date

from app.schedule import task_windows
from app.models import Task

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 200 + b"fake-jpeg-body"
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 300


def make_task(a, pid, **kw):
    body = {"partnership_id": pid, "title": "Dishes", "points": 5, "proof": "checkbox", "recurrence": "daily"}
    body.update(kw)
    r = a.post("/api/tasks", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def open_for(client, title=None):
    items = client.get("/api/today").json()["open"]
    return [o for o in items if title is None or o["task"]["title"] == title]


def balances(client, pid):
    return next(p for p in client.get("/api/partnerships").json() if p["id"] == pid)["balances"]


# ------------------------------------------------------------------ schedule

def test_windows():
    t = Task(recurrence="days", weekdays=0b0010101, start_date=date(2026, 11, 2))  # Mon, Wed, Fri
    w = task_windows(t, date(2026, 11, 2), date(2026, 11, 8))
    assert [s.isoformat() for s, _ in w] == ["2026-11-02", "2026-11-04", "2026-11-06"]
    t = Task(recurrence="weekly", start_date=date(2026, 11, 4))
    w = task_windows(t, date(2026, 11, 4), date(2026, 11, 20))
    assert w[0] == (date(2026, 11, 4), date(2026, 11, 8))
    assert w[1] == (date(2026, 11, 9), date(2026, 11, 15))
    t = Task(recurrence="monthly", start_date=date(2026, 11, 15))
    assert task_windows(t, date(2026, 11, 15), date(2026, 12, 3)) == [
        (date(2026, 11, 15), date(2026, 11, 30)), (date(2026, 12, 1), date(2026, 12, 31))]


# ------------------------------------------------------------------ auth

def test_setup_and_csrf(client_factory):
    c = client_factory()
    assert c.get("/api/setup").json() == {"needs_setup": True}
    c.post("/api/setup", json={"username": "admin", "display_name": "Admin", "password": "longpassword"})
    assert c.get("/api/setup").json() == {"needs_setup": False}
    assert c.post("/api/setup", json={"username": "x", "display_name": "X", "password": "longpassword"}).status_code == 400
    r = c.post("/api/logout", headers={"X-MyTask": ""})
    assert r.status_code == 403
    assert c.get("/api/me").json()["username"] == "admin"


def test_login_rate_limit(users, client_factory):
    c = client_factory()
    for _ in range(10):
        assert c.post("/api/login", json={"username": "bob", "password": "wrong"}).status_code == 401
    assert c.post("/api/login", json={"username": "bob", "password": "password-b"}).status_code == 429


def test_non_admin_cannot_create_users(users):
    _, b, _ = users
    assert b.post("/api/users", json={"username": "eve", "display_name": "E", "password": "12345678"}).status_code == 403


# ------------------------------------------------------------------ tasks & completion

def test_checkbox_completion_and_permissions(partnership):
    a, b, pid = partnership
    make_task(a, pid)
    # Bob cannot create tasks for Alice in this partnership
    assert b.post("/api/tasks", json={"partnership_id": pid, "title": "x"}).status_code == 403
    [o] = open_for(b)
    assert o["can_complete"]
    assert a.post(f"/api/occurrences/{o['id']}/complete", json={}).status_code == 403
    r = b.post(f"/api/occurrences/{o['id']}/complete", json={"note": "done!"})
    assert r.status_code == 200 and r.json()["points_awarded"] == 5
    assert open_for(b) == []
    p = next(p for p in b.get("/api/partnerships").json() if p["id"] == pid)
    assert p["progress"]["earned"] == 5


def test_photo_required(partnership):
    a, b, pid = partnership
    make_task(a, pid, title="Gym", proof="photo")
    [o] = open_for(b, "Gym")
    assert b.post(f"/api/occurrences/{o['id']}/complete", json={}).status_code == 400
    # wrong type (video for a photo task) and garbage are refused
    assert b.put(f"/api/occurrences/{o['id']}/evidence", content=MP4).status_code == 415
    assert b.put(f"/api/occurrences/{o['id']}/evidence", content=b"<html>hi</html>").status_code == 415
    r = b.put(f"/api/occurrences/{o['id']}/evidence", content=JPEG, headers={"Content-Type": "text/html"})
    assert r.status_code == 200, r.text
    ev = r.json()
    assert ev["mime"] == "image/jpeg"  # sniffed, not client-supplied
    assert b.post(f"/api/occurrences/{o['id']}/complete", json={}).status_code == 200

    # stored encrypted on disk
    from app.storage import evidence_path
    raw = evidence_path(ev["id"]).read_bytes()
    assert b"fake-jpeg-body" not in raw

    # both parties can view; range requests work
    for c in (a, b):
        r = c.get(f"/api/evidence/{ev['id']}")
        assert r.status_code == 200 and r.content == JPEG
        assert r.headers["cache-control"] == "private, no-store"
    r = a.get(f"/api/evidence/{ev['id']}", headers={"Range": "bytes=0-3"})
    assert r.status_code == 206 and r.content == JPEG[:4]
    assert r.headers["content-range"] == f"bytes 0-3/{len(JPEG)}"
    r = a.get(f"/api/evidence/{ev['id']}", headers={"Range": "bytes=-5"})
    assert r.content == JPEG[-5:]


def test_evidence_private_from_third_parties_and_admin(partnership, client_factory):
    a, b, pid = partnership
    make_task(a, pid, title="Gym", proof="media")
    [o] = open_for(b, "Gym")
    eid = b.put(f"/api/occurrences/{o['id']}/evidence", content=MP4).json()["id"]
    a.post("/api/users", json={"username": "carol", "display_name": "Carol", "password": "password-c",
                               "is_admin": True})
    c = client_factory()
    c.post("/api/login", json={"username": "carol", "password": "password-c"})
    assert c.get(f"/api/evidence/{eid}").status_code == 404
    assert c.delete(f"/api/evidence/{eid}").status_code == 404


def test_reject_and_resubmit(partnership):
    a, b, pid = partnership
    make_task(a, pid)
    [o] = open_for(b)
    b.post(f"/api/occurrences/{o['id']}/complete", json={})
    review = a.get("/api/review").json()
    assert review["recent"][0]["can_reject"]
    r = a.post(f"/api/occurrences/{o['id']}/reject", json={"reason": "not clean"})
    assert r.json()["status"] == "rejected"
    [o2] = open_for(b)
    assert o2["reject_reason"] == "not clean"
    assert b.post(f"/api/occurrences/{o['id']}/complete", json={}).status_code == 200


def test_missed_and_once_tasks(partnership, fake_clock):
    a, b, pid = partnership
    make_task(a, pid, title="Daily")
    make_task(a, pid, title="Once", recurrence="once", due_date="2026-11-04")
    assert {o["task"]["title"] for o in open_for(b)} == {"Daily", "Once"}
    fake_clock.set(2026, 11, 5)
    assert {o["task"]["title"] for o in open_for(b)} == {"Daily"}
    statuses = {(o["task"]["title"], o["status"]) for o in a.get("/api/review").json()["recent"]}
    assert ("Once", "missed") in statuses and ("Daily", "missed") in statuses


# ------------------------------------------------------------------ points

def test_weekly_settlement_deficit_and_surplus(partnership, fake_clock):
    a, b, pid = partnership  # target 10/week, starting Monday 2026-11-02
    make_task(a, pid, title="T", points=4)
    for day in (2, 3, 4):  # 12 points this week
        fake_clock.set(2026, 11, day)
        [o] = open_for(b)
        b.post(f"/api/occurrences/{o['id']}/complete", json={})
    fake_clock.set(2026, 11, 9)  # next Monday -> settle week 1
    assert balances(b, pid) == {"owner": 0, "member": 2}
    fake_clock.set(2026, 11, 16)  # week 2: nothing done -> 10 deficit to owner
    assert balances(a, pid) == {"owner": 10, "member": 2}


def test_late_reject_corrects_settlement(partnership, fake_clock):
    a, b, pid = partnership
    make_task(a, pid, title="Big", points=15, recurrence="weekly")
    [o] = open_for(b)
    b.post(f"/api/occurrences/{o['id']}/complete", json={})
    fake_clock.set(2026, 11, 9)
    assert balances(a, pid) == {"owner": 0, "member": 5}
    a.post(f"/api/occurrences/{o['id']}/reject", json={})
    assert balances(a, pid) == {"owner": 10, "member": 0}


def test_prorated_first_period(users, fake_clock):
    a, b, bob_id = users
    fake_clock.set(2026, 11, 6)  # Friday: 3 days left in the week
    pid = a.post("/api/partnerships", json={"user_id": bob_id, "target_points": 14,
                                            "target_period": "week"}).json()["id"]
    b.post(f"/api/partnerships/{pid}/accept")
    p = next(p for p in a.get("/api/partnerships").json() if p["id"] == pid)
    assert p["progress"]["target"] == 6
    fake_clock.set(2026, 11, 9)
    assert balances(a, pid)["owner"] == 6


# ------------------------------------------------------------------ rewards

def _give_member_points(a, b, pid, fake_clock, pts):
    make_task(a, pid, title="Earn", points=pts + 10, recurrence="once")
    [o] = open_for(b, "Earn")
    b.post(f"/api/occurrences/{o['id']}/complete", json={})
    fake_clock.set(2026, 11, 9)


def test_member_rewards(partnership, fake_clock):
    a, b, pid = partnership
    _give_member_points(a, b, pid, fake_clock, 100)
    assert balances(b, pid)["member"] == 100
    items = {i["type"]: i for i in b.get(f"/api/partnerships/{pid}/rewards").json()["items"] if i["buyer"] == "member"}

    # Alice cannot buy member rewards
    assert a.post(f"/api/rewards/{items['auto_complete']['id']}/buy", json={}).status_code == 403

    make_task(a, pid, title="Chore", points=3, proof="photo")
    [o] = open_for(b, "Chore")
    r = b.post(f"/api/rewards/{items['auto_complete']['id']}/buy", json={"occurrence_id": o["id"]})
    assert r.status_code == 200, r.text
    assert open_for(b, "Chore") == []
    assert balances(b, pid)["member"] == 80

    r = b.post(f"/api/rewards/{items['assign_to_owner']['id']}/buy", json={})
    token = r.json()
    assert token["status"] == "available"
    r = b.post(f"/api/purchases/{token['id']}/use", json={"title": "Cook dinner", "proof": "photo", "points": 999})
    assert r.status_code == 200, r.text
    t = r.json()
    assert t["assignee"]["username"] == "alice" and t["points"] == 0 and t["kind"] == "reward"
    [ao] = open_for(a, "Cook dinner")
    assert ao["can_complete"]
    # token is spent
    assert b.post(f"/api/purchases/{token['id']}/use", json={"title": "Again"}).status_code == 400
    assert balances(b, pid)["member"] == 40
    # not enough left for another 40+ purchase? exactly 40 -> allowed once more, then refused
    assert b.post(f"/api/rewards/{items['assign_to_owner']['id']}/buy", json={}).status_code == 200
    assert b.post(f"/api/rewards/{items['assign_to_owner']['id']}/buy", json={}).status_code == 400


def test_owner_special_task_with_deficit(partnership, fake_clock):
    a, b, pid = partnership
    fake_clock.set(2026, 11, 9)  # week missed entirely -> owner gets 10
    assert balances(a, pid)["owner"] == 10
    item = next(i for i in a.get(f"/api/partnerships/{pid}/rewards").json()["items"] if i["type"] == "special_task")
    assert b.post(f"/api/rewards/{item['id']}/buy", json={}).status_code == 403
    tok = a.post(f"/api/rewards/{item['id']}/buy", json={}).json()
    t = a.post(f"/api/purchases/{tok['id']}/use", json={"title": "Clean garage", "proof": "video"}).json()
    assert t["kind"] == "special" and t["assignee"]["username"] == "bob"
    assert open_for(b, "Clean garage")
    assert balances(a, pid)["owner"] == 0


def test_custom_reward_fulfilment(partnership, fake_clock):
    a, b, pid = partnership
    _give_member_points(a, b, pid, fake_clock, 50)
    r = a.post(f"/api/partnerships/{pid}/rewards",
               json={"buyer": "member", "type": "custom", "name": "Movie night", "cost": 30})
    rid = r.json()["id"]
    assert a.post(f"/api/partnerships/{pid}/rewards",
                  json={"buyer": "member", "type": "special_task", "name": "x", "cost": 1}).status_code == 400
    pu = b.post(f"/api/rewards/{rid}/buy", json={"note": "Friday?"}).json()
    assert pu["status"] == "pending"
    assert b.post(f"/api/purchases/{pu['id']}/fulfill").status_code == 400
    assert a.post(f"/api/purchases/{pu['id']}/fulfill").json()["status"] == "fulfilled"


def test_delete_partnership_removes_evidence(partnership):
    a, b, pid = partnership
    make_task(a, pid, title="Gym", proof="photo")
    [o] = open_for(b, "Gym")
    eid = b.put(f"/api/occurrences/{o['id']}/evidence", content=JPEG).json()["id"]
    from app.storage import evidence_path
    assert evidence_path(eid).exists()
    assert b.delete(f"/api/partnerships/{pid}").status_code == 200
    assert not evidence_path(eid).exists()
    assert a.get("/api/partnerships").json() == []


def test_approve(partnership, sent):
    a, b, pid = partnership
    b.patch("/api/me", json={"ntfy": {"topic": "bob-topic"}})
    make_task(a, pid)
    [o] = open_for(b)
    b.post(f"/api/occurrences/{o['id']}/complete", json={})
    assert b.post(f"/api/occurrences/{o['id']}/approve").status_code == 403
    r = a.post(f"/api/occurrences/{o['id']}/approve").json()
    assert r["approved"] and not r["can_approve"] and not r["can_reject"]
    assert sent[-1] == ("bob-topic", "Alice approved a task")
    assert a.post(f"/api/occurrences/{o['id']}/approve").status_code == 400
    assert a.post(f"/api/occurrences/{o['id']}/reject", json={}).status_code == 400  # approval is final


def test_progress_reports_proration(users, fake_clock):
    a, b, bob_id = users
    fake_clock.set(2026, 11, 8)  # a Sunday: last day of the week
    pid = a.post("/api/partnerships", json={"user_id": bob_id, "target_points": 1000}).json()["id"]
    b.post(f"/api/partnerships/{pid}/accept")
    p = next(p for p in a.get("/api/partnerships").json() if p["id"] == pid)["progress"]
    assert (p["target"], p["full_target"], p["prorated"], p["days"]) == (143, 1000, True, 1)
    fake_clock.set(2026, 11, 9)
    p = next(p for p in a.get("/api/partnerships").json() if p["id"] == pid)["progress"]
    assert (p["target"], p["prorated"]) == (1000, False)


def test_migration_adds_missing_column(tmp_path):
    from sqlalchemy import create_engine, inspect, text
    from app.db import Base, add_missing_columns
    import app.models  # noqa: F401
    eng = create_engine(f"sqlite:///{tmp_path/'old.db'}")
    Base.metadata.create_all(eng)
    with eng.begin() as c:
        c.execute(text('ALTER TABLE occurrences DROP COLUMN approved_at'))
    add_missing_columns(eng)
    assert "approved_at" in {c["name"] for c in inspect(eng).get_columns("occurrences")}


def test_anytime_task_max_per_day(partnership, fake_clock):
    a, b, pid = partnership
    t = make_task(a, pid, title="Push-ups", recurrence="anytime", max_per_day=2, points=3)
    assert t["max_per_day"] == 2 and t["next_due"] is None
    for i in range(2):
        [o] = open_for(b, "Push-ups")
        assert o["window_end"] is None and o["remaining_today"] == 2 - i
        assert b.post(f"/api/occurrences/{o['id']}/complete", json={}).status_code == 200
    assert open_for(b, "Push-ups") == []  # daily limit reached
    p = next(p for p in b.get("/api/partnerships").json() if p["id"] == pid)
    assert p["progress"]["earned"] == 6
    # assigner sees both completions; can approve one and reject the other
    recent = [o for o in a.get("/api/review").json()["recent"] if o["task"]["title"] == "Push-ups"]
    assert len(recent) == 2
    a.post(f"/api/occurrences/{recent[0]['id']}/approve")
    a.post(f"/api/occurrences/{recent[1]['id']}/reject", json={})
    # rejection frees a slot today; the rejected one itself isn't reopened
    [o] = open_for(b, "Push-ups")
    assert o["id"] not in (recent[0]["id"], recent[1]["id"]) and o["remaining_today"] == 1
    # next day: never "missed", limit resets
    fake_clock.set(2026, 11, 3)
    [o] = open_for(b, "Push-ups")
    assert o["status"] == "pending" and o["remaining_today"] == 2
    assert a.patch(f"/api/tasks/{t['id']}", json={"max_per_day": 5}).json()["max_per_day"] == 5


def test_legacy_unique_constraint_is_rebuilt(tmp_path):
    """DBs created before anytime tasks had UNIQUE(task_id, window_start) on occurrences."""
    from sqlalchemy import create_engine, inspect, text
    from app.db import Base, drop_legacy_unique
    import app.models  # noqa: F401
    eng = create_engine(f"sqlite:///{tmp_path/'old.db'}")
    Base.metadata.create_all(eng)
    from datetime import date as d
    from sqlalchemy.orm import Session
    from app.models import Partnership, Task, User
    with Session(eng) as s:
        s.add_all([User(id=1, username="a", display_name="A", password_hash="x"),
                   User(id=2, username="b", display_name="B", password_hash="x")])
        s.flush()
        s.add(Partnership(id=1, owner_id=1, member_id=2))
        s.flush()
        s.add(Task(id=1, partnership_id=1, assigner_id=1, assignee_id=2, title="t", start_date=d(2026, 11, 1)))
        s.commit()
    with eng.begin() as c:  # recreate the old schema shape with the constraint + a row + evidence link
        c.execute(text("DROP TABLE occurrences"))
        c.execute(text("CREATE TABLE occurrences (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, window_start DATE NOT NULL, "
                       "window_end DATE NOT NULL, status VARCHAR(16) NOT NULL, completed_at DATETIME, completed_on DATE, "
                       "points_awarded INTEGER NOT NULL, note TEXT NOT NULL, reject_reason TEXT NOT NULL, approved_at DATETIME, "
                       "UNIQUE (task_id, window_start))"))
        c.execute(text("INSERT INTO occurrences VALUES (7, 1, '2026-11-01', '2026-11-01', 'completed', NULL, '2026-11-01', 5, '', '', NULL)"))
    assert drop_legacy_unique(eng, "occurrences", ("task_id", "window_start")) is True
    assert drop_legacy_unique(eng, "occurrences", ("task_id", "window_start")) is False  # idempotent
    with eng.begin() as c:
        assert c.execute(text("SELECT id, points_awarded FROM occurrences")).all() == [(7, 5)]
        c.execute(text("INSERT INTO occurrences (task_id, window_start, window_end, status, points_awarded, note, reject_reason) "
                       "VALUES (1, '2026-11-01', '9999-12-31', 'pending', 0, '', '')"))  # duplicate start now allowed
    assert {i["name"] for i in inspect(eng).get_indexes("occurrences")} >= {"ix_occurrences_task_id"}
