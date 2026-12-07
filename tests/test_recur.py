from datetime import timedelta


def add(env, **kw):
    r = env.post("/recurrences", json={"title": "Estudar idiomas", **kw}, headers=env.h("user"))
    assert r.status_code == 201, r.text
    return r.json()


def tasks(env):
    return env.get("/tasks", params={"status": "open"}, headers=env.h("viewer")).json()


def test_daily_block_creates_tasks_for_horizon_and_blocks(env):
    r = add(env, time_start="19:00", time_end="21:00", course="IDIOMAS")
    assert r["est_minutes"] == 120
    ts = [t for t in tasks(env) if t["title"] == "Estudar idiomas"]
    assert len(ts) == 15 and all(t["planned_for"] == t["due"] for t in ts)
    s = env.get("/snapshot", headers=env.h("viewer")).json()
    today = [x for x in s["today_timed"] if x["kind"] == "block"]
    assert today and today[0]["start"] == "19:00" and today[0]["end"] == "21:00" and isinstance(today[0]["course_idx"], int)
    assert all(not x["highlight"] for x in today)


def test_weekdays_every_and_idempotent(env):
    from datetime import date
    add(env, weekdays=[0, 2])                       # seg, qua
    add(env, every_days=3, title="Regar")
    ts = tasks(env)
    assert all(date.fromisoformat(t["due"]).weekday() in (0, 2) for t in ts if t["title"] == "Estudar idiomas")
    regar = sorted(t["due"] for t in ts if t["title"] == "Regar")
    assert [(date.fromisoformat(b) - date.fromisoformat(a)).days for a, b in zip(regar, regar[1:])] == [3] * (len(regar) - 1)
    before = len(ts)
    env.post("/recurrences", json={"title": "Outra", "every_days": 7}, headers=env.h("user"))   # materializa de novo
    assert len([t for t in tasks(env) if t["title"] in ("Estudar idiomas", "Regar")]) == before


def test_remove_drops_future_keeps_today_and_perm(env):
    r = add(env)
    assert env.post("/recurrences", json={"title": "x"}, headers=env.h("viewer")).status_code == 403
    out = env.delete(f"/recurrences/{r['id']}", headers=env.h("user")).json()
    assert out["tasks_dropped"] == 14
    left = [t for t in tasks(env) if t["title"] == "Estudar idiomas"]
    assert len(left) == 1


def test_validation(env):
    for bad in ({"time_start": "19:00"}, {"time_start": "21:00", "time_end": "19:00"}, {"weekdays": [7]}, {"weekdays": [1], "every_days": 2}):
        assert env.post("/recurrences", json={"title": "x", **bad}, headers=env.h("user")).status_code in (422,)
