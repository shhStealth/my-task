"""Completing tasks for earlier days (needs approval) and the evidence gallery."""
import pytest

from tests.test_api import JPEG, MP4, balances, make_task, open_for


def day(client, d):
    r = client.get(f"/api/day/{d}")
    assert r.status_code == 200, r.text
    return r.json()


def complete(client, o, d=None, **kw):
    return client.post(f"/api/occurrences/{o['id']}/complete", json={"day": d, **kw})


def earned(client, pid):
    return next(p for p in client.get("/api/partnerships").json() if p["id"] == pid)["progress"]["earned"]


def test_same_week_counts_only_after_approval(partnership, fake_clock):
    a, b, pid = partnership
    make_task(a, pid)
    fake_clock.set(2026, 11, 4)
    [o] = day(b, "2026-11-02")["open"]
    assert o["status"] == "missed" and o["can_complete"]
    r = complete(b, o, "2026-11-02").json()
    assert r["late"] and r["completed_on"] == "2026-11-02" and not r["approved"]
    assert earned(b, pid) == 0
    assert day(b, "2026-11-02")["open"] == [] and len(day(b, "2026-11-02")["done"]) == 1
    assert a.post(f"/api/occurrences/{o['id']}/approve").status_code == 200
    assert earned(b, pid) == 5
    assert balances(a, pid) == {"owner": 0, "member": 0}


@pytest.mark.parametrize("points,before,after", [
    (4, {"owner": 10, "member": 0}, {"owner": 6, "member": 0}),    # shrinks the special points
    (15, {"owner": 10, "member": 0}, {"owner": 0, "member": 5}),   # clears them, the rest is bonus
])
def test_settled_week_is_corrected_on_approval(partnership, fake_clock, points, before, after):
    a, b, pid = partnership  # target 10/week
    make_task(a, pid, points=points, recurrence="once", due_date="2026-11-03")
    fake_clock.set(2026, 11, 10)
    assert balances(a, pid) == before
    [o] = day(b, "2026-11-03")["open"]
    complete(b, o, "2026-11-03")
    assert balances(a, pid) == before
    a.post(f"/api/occurrences/{o['id']}/approve")
    assert balances(a, pid) == after
    assert earned(b, pid) == 0  # nothing leaks into the current week


def test_target_already_met_adds_bonus(partnership, fake_clock):
    a, b, pid = partnership
    make_task(a, pid, points=10)
    [o] = open_for(b)
    complete(b, o)
    fake_clock.set(2026, 11, 9)
    assert balances(a, pid) == {"owner": 0, "member": 0}
    [o] = day(b, "2026-11-03")["open"]
    complete(b, o, "2026-11-03")
    a.post(f"/api/occurrences/{o['id']}/approve")
    assert balances(a, pid) == {"owner": 0, "member": 10}


def test_submitted_before_week_end_approved_after(partnership, fake_clock):
    a, b, pid = partnership
    make_task(a, pid, points=10)
    fake_clock.set(2026, 11, 8)
    [o] = day(b, "2026-11-02")["open"]
    complete(b, o, "2026-11-02")
    fake_clock.set(2026, 11, 9)
    assert balances(a, pid) == {"owner": 10, "member": 0}
    a.post(f"/api/occurrences/{o['id']}/approve")
    assert balances(a, pid) == {"owner": 0, "member": 0}


def test_late_photo_reject_and_redo(partnership, fake_clock):
    a, b, pid = partnership
    make_task(a, pid, title="Gym", proof="photo", recurrence="once", due_date="2026-11-02")
    fake_clock.set(2026, 11, 10)
    [o] = day(b, "2026-11-02")["open"]
    url = f"/api/occurrences/{o['id']}/evidence"
    assert complete(b, o, "2026-11-02").status_code == 400          # evidence still required
    assert b.put(url, content=JPEG).status_code == 400              # not open today
    assert a.put(url + "?day=2026-11-02", content=JPEG).status_code == 403
    first = b.put(url + "?day=2026-11-02", content=JPEG).json()["id"]
    assert b.delete(f"/api/evidence/{first}").status_code == 200    # can swap the photo before sending
    assert b.put(url + "?day=2026-11-02", content=JPEG).status_code == 200
    assert complete(b, o, "2026-11-02").status_code == 200
    a.post(f"/api/occurrences/{o['id']}/reject", json={"reason": "blurry"})
    assert balances(a, pid) == {"owner": 10, "member": 0}
    [back] = b.get("/api/today").json()["sent_back"]
    assert back["day"] == "2026-11-02"
    assert complete(b, o, "2026-11-02").status_code == 200
    assert b.get("/api/today").json()["sent_back"] == []


def test_awaiting_approval_stays_visible(partnership, fake_clock):
    a, b, pid = partnership
    make_task(a, pid, recurrence="once", due_date="2026-11-02")
    fake_clock.set(2026, 11, 25)
    [o] = day(b, "2026-11-02")["open"]
    complete(b, o, "2026-11-02")
    assert [x["id"] for x in a.get("/api/review").json()["recent"]] == [o["id"]]
    assert [x["id"] for x in b.get("/api/today").json()["done"]] == [o["id"]]


def test_anytime_limit_is_per_day(partnership, fake_clock):
    a, b, pid = partnership
    make_task(a, pid, recurrence="anytime", max_per_day=1)
    fake_clock.set(2026, 11, 4)
    [o] = open_for(b)
    assert complete(b, o).status_code == 200
    [o] = day(b, "2026-11-03")["open"]
    assert complete(b, o, "2026-11-03").status_code == 200
    assert day(b, "2026-11-03")["open"] == []
    [o] = day(b, "2026-11-02")["open"]
    r = complete(b, o, "2026-11-03")
    assert r.status_code == 400 and "that day" in r.json()["detail"]


def test_days_that_are_refused(partnership, fake_clock):
    a, b, pid = partnership  # connected on 2026-11-02
    make_task(a, pid, recurrence="once", start_date="2026-10-20")
    assert day(b, "2026-10-25")["open"] == []
    [o] = open_for(b)
    assert complete(b, o, "2026-10-25").status_code == 400  # before the connection
    assert complete(b, o, "2026-10-19").status_code == 400  # before the task
    assert complete(b, o, "2026-11-03").status_code == 400  # future
    assert b.get("/api/day/2026-11-02").status_code == 400  # today isn't an earlier day
    t = make_task(a, pid, title="Gone")
    fake_clock.set(2026, 11, 3)
    [o] = [x for x in day(b, "2026-11-02")["open"] if x["task"]["title"] == "Gone"]
    a.delete(f"/api/tasks/{t['id']}")
    assert complete(b, o, "2026-11-02").status_code == 400  # archived


def test_on_time_completion_is_unchanged(partnership):
    a, b, pid = partnership
    make_task(a, pid)
    [o] = open_for(b)
    r = complete(b, o).json()
    assert not r["late"] and earned(b, pid) == 5  # counts straight away, no approval needed


def test_gallery(partnership, client_factory, fake_clock):
    a, b, pid = partnership
    make_task(a, pid, title="Gym", proof="media")
    ids = []
    for d in range(2, 7):
        fake_clock.set(2026, 11, d)
        [o] = open_for(b)
        for body in (JPEG, MP4):  # same timestamp: paging must not skip or repeat
            ids.append(b.put(f"/api/occurrences/{o['id']}/evidence", content=body).json()["id"])
        complete(b, o)
    fake_clock.set(2026, 11, 28)  # long gone from Today and Review
    for c in (a, b):
        seen, more = [], True
        while more:
            page = c.get("/api/gallery", params={"limit": 3} | ({"before": seen[-1]["id"]} if seen else {})).json()
            seen += page["items"]
            more = page["more"]
        assert len(seen) == 10 and {e["id"] for e in seen} == set(ids)
        assert [e["created_at"] for e in seen] == sorted((e["created_at"] for e in seen), reverse=True)
        assert seen[0]["task_title"] == "Gym" and seen[0]["uploader"]["username"] == "bob"
    a.post("/api/users", json={"username": "carol", "display_name": "C", "password": "password-c", "is_admin": True})
    c = client_factory()
    c.post("/api/login", json={"username": "carol", "password": "password-c"})
    assert c.get("/api/gallery").json() == {"items": [], "more": False}
    assert c.get("/api/gallery", params={"before": ids[0]}).status_code == 404


def test_migration_defaults_late_to_false(tmp_path):
    from sqlalchemy import create_engine, text
    from app.db import Base, add_missing_columns
    import app.models  # noqa: F401
    eng = create_engine(f"sqlite:///{tmp_path/'old.db'}")
    Base.metadata.create_all(eng)
    with eng.begin() as c:
        c.execute(text("ALTER TABLE occurrences DROP COLUMN late"))
    with eng.connect() as c:
        c.execute(text("PRAGMA foreign_keys=OFF"))
        c.execute(text("INSERT INTO occurrences (task_id, window_start, window_end, status, points_awarded, note, reject_reason) "
                       "VALUES (1, '2026-11-01', '2026-11-01', 'completed', 5, '', '')"))
        c.commit()
    add_missing_columns(eng)
    with eng.connect() as c:
        assert c.execute(text("SELECT late FROM occurrences")).scalar() == 0
