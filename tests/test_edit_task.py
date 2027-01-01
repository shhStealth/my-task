"""Editing a task's schedule after it was created."""
import pytest

from tests.test_api import JPEG, balances, make_task, open_for


def edit(a, t, **kw):
    r = a.patch(f"/api/tasks/{t['id']}", json=kw)
    assert r.status_code == 200, r.text
    return r.json()


def done(b, o):
    r = b.post(f"/api/occurrences/{o['id']}/complete", json={})
    assert r.status_code == 200, r.text


def history(a, t):
    return a.get(f"/api/tasks/{t['id']}/history").json()["occurrences"]


def test_only_assigner_and_validation(partnership):
    a, b, pid = partnership
    t = make_task(a, pid)
    url = f"/api/tasks/{t['id']}"
    assert b.patch(url, json={"recurrence": "weekly"}).status_code == 403
    assert a.patch(url, json={"recurrence": "days"}).status_code == 400
    assert a.patch(url, json={"recurrence": "days", "weekdays": [9]}).status_code == 422
    assert a.patch(url, json={"recurrence": "once", "due_date": "2026-11-01"}).status_code == 400
    a.delete(url)
    assert a.patch(url, json={"recurrence": "weekly"}).status_code == 400


def test_saving_without_changes_keeps_the_schedule(partnership, fake_clock):
    a, b, pid = partnership
    t = make_task(a, pid, recurrence="weekly")
    fake_clock.set(2026, 11, 4)
    [o] = open_for(b)
    r = edit(a, t, title="New", points=7, recurrence="weekly", start_date=t["start_date"])
    assert r["title"] == "New" and r["points"] == 7 and r["start_date"] == "2026-11-02"
    assert open_for(b)[0]["window_start"] == o["window_start"]


def test_daily_to_days(partnership, fake_clock):
    a, b, pid = partnership
    t = make_task(a, pid)
    fake_clock.set(2026, 11, 3)  # Tuesday; Monday was missed
    edit(a, t, recurrence="days", weekdays=[2, 4])
    assert open_for(b) == []
    assert [o["status"] for o in history(a, t)] == ["missed"]
    for d, n in ((4, 1), (5, 0), (6, 1)):
        fake_clock.set(2026, 11, d)
        assert len(open_for(b)) == n


def test_no_second_helping_of_points(partnership, fake_clock):
    a, b, pid = partnership
    t = make_task(a, pid)
    done(b, open_for(b)[0])
    edit(a, t, recurrence="days", weekdays=[0])
    assert open_for(b) == []
    fake_clock.set(2026, 11, 4)
    edit(a, t, recurrence="weekly")  # done on Monday, so this week is covered
    assert open_for(b) == []
    fake_clock.set(2026, 11, 9)
    assert len(open_for(b)) == 1


@pytest.mark.parametrize("new", [dict(recurrence="weekly"), dict(recurrence="anytime", max_per_day=3),
                                 dict(recurrence="once", due_date="2026-11-20")])
def test_evidence_moves_to_the_new_schedule(partnership, fake_clock, new):
    a, b, pid = partnership
    t = make_task(a, pid, proof="photo")
    [o] = open_for(b)
    b.put(f"/api/occurrences/{o['id']}/evidence", content=JPEG)
    edit(a, t, **new)
    fake_clock.set(2026, 11, 3)
    [o2] = open_for(b)
    assert o2["id"] == o["id"] and len(o2["evidence"]) == 1
    done(b, o2)


def test_evidence_survives_when_nothing_is_due_today(partnership, fake_clock):
    a, b, pid = partnership
    t = make_task(a, pid, proof="photo", recurrence="weekly")
    [o] = open_for(b)
    b.put(f"/api/occurrences/{o['id']}/evidence", content=JPEG)
    edit(a, t, recurrence="days", weekdays=[3])
    assert [x["id"] for x in open_for(b)] == [o["id"]]
    fake_clock.set(2026, 11, 3)
    assert open_for(b) == []
    assert len(b.get("/api/gallery").json()["items"]) == 1


def test_rejected_moves_along(partnership, fake_clock):
    a, b, pid = partnership
    t = make_task(a, pid)
    [o] = open_for(b)
    done(b, o)
    a.post(f"/api/occurrences/{o['id']}/reject", json={"reason": "again"})
    edit(a, t, recurrence="weekly")
    fake_clock.set(2026, 11, 5)
    [o2] = open_for(b)
    assert o2["id"] == o["id"] and o2["reject_reason"] == "again"


def test_anytime_rejections_stay_closed(partnership, fake_clock):
    a, b, pid = partnership
    t = make_task(a, pid, recurrence="anytime", max_per_day=3)
    for _ in range(2):
        [o] = open_for(b)
        done(b, o)
        a.post(f"/api/occurrences/{o['id']}/reject", json={})
    edit(a, t, recurrence="daily")
    assert len(open_for(b)) == 1
    fake_clock.set(2026, 11, 4)
    assert len(open_for(b)) == 1
    assert b.get("/api/today").json()["sent_back"] == []
    a.get("/api/review")


def test_move_start(partnership, fake_clock):
    a, b, pid = partnership
    for kw in (dict(recurrence="once"), dict(recurrence="daily"), dict(recurrence="anytime")):
        fake_clock.set(2026, 11, 2)
        t = make_task(a, pid, title=kw["recurrence"], **kw)
        edit(a, t, start_date="2026-11-05")
        assert open_for(b, kw["recurrence"]) == []
        edit(a, t, start_date="2026-11-06")
        fake_clock.set(2026, 11, 5)
        assert open_for(b, kw["recurrence"]) == []
        fake_clock.set(2026, 11, 6)
        assert len(open_for(b, kw["recurrence"])) == 1
        a.delete(f"/api/tasks/{t['id']}")
    fake_clock.set(2026, 11, 7)
    t = make_task(a, pid, title="Early", start_date="2026-11-20")
    edit(a, t, start_date="2026-11-01")  # earlier than today: starts now, no backlog
    assert len(history(a, t)) == 1 and len(open_for(b, "Early")) == 1


def test_due_date_after_becoming_one_time(partnership, fake_clock):
    a, b, pid = partnership
    t = make_task(a, pid)
    fake_clock.set(2026, 11, 4)  # Mon and Tue missed
    edit(a, t, recurrence="once", due_date="2026-11-05")
    fake_clock.set(2026, 11, 7)
    assert open_for(b) == []
    edit(a, t, due_date="2026-11-09")  # reopens the one-time task, not Mon and Tue
    assert len(open_for(b)) == 1
    assert edit(a, t, due_date=None)["due_date"] is None


def test_settled_points_unaffected(partnership, fake_clock):
    a, b, pid = partnership
    t = make_task(a, pid, points=4)
    done(b, open_for(b)[0])
    fake_clock.set(2026, 11, 9)
    edit(a, t, points=50, recurrence="weekly")
    assert balances(a, pid) == {"owner": 6, "member": 0}


def test_special_task_stays_single(partnership, fake_clock):
    a, b, pid = partnership
    fake_clock.set(2026, 11, 9)
    item = next(i for i in a.get(f"/api/partnerships/{pid}/rewards").json()["items"] if i["type"] == "special_task")
    tok = a.post(f"/api/rewards/{item['id']}/buy", json={}).json()
    t = a.post(f"/api/purchases/{tok['id']}/use", json={"title": "Garage"}).json()
    url = f"/api/tasks/{t['id']}"
    assert a.patch(url, json={"recurrence": "daily"}).status_code == 400
    assert edit(a, t, title="Shed", recurrence="once", points=9)["points"] == 0
    done(b, open_for(b, "Shed")[0])
    assert a.patch(url, json={"start_date": "2026-11-20"}).status_code == 400
