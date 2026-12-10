"""timer loop: card scan = slip prints + timer starts; slip scan, scan again = finished early, rate on the desk screen."""
from conftest import Helper


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def setup(h, tasks=("one", "two"), title="Counter"):
    clock = Clock()
    h.c.core.clock = clock
    p = h.project(title, list(tasks))
    r = h.scan(p["code"])
    assert r["action"] == "started"
    return p, r["slip_code"], clock


def desk(h):
    return h.c.get("/api/desk").json()


def test_card_scan_prints_slip_and_starts_timer(h):
    p, slip, _ = setup(h)
    d = desk(h)
    assert d["phase"] == "running" and d["slip_code"] == slip and d["estimate_min"] == 25
    assert d["task"] == "one" and d["step"] == 1 and d["steps"] == 2 and d["callsign"] == "COUNTER"
    assert d["remaining_s"] == 25 * 60
    t = h.get(p["id"])["tasks"][0]
    assert t["estimate_min"] == 25 and t["estimate_source"] == "default"


def test_scan_starts_timer_and_timeout_goes_to_rating(h):
    p, slip, clock = setup(h)
    assert desk(h)["total_s"] == 1500
    clock.advance(600)
    d = desk(h)
    assert d["phase"] == "running" and d["remaining_s"] == 900
    assert h.c.core.tick() == 0
    clock.advance(901)
    assert h.c.core.tick() == 1
    d = desk(h)
    assert d["phase"] == "rate" and d["end_reason"] == "timeout" and d["remaining_s"] == 0
    assert h.c.get("/api/focus").json()["phase"] == "rate"
    assert h.scan(slip)["action"] == "rate_pending"         # scanning again just reminds


def test_rescan_finishes_early(h):
    _, slip, clock = setup(h)
    clock.advance(300)
    r = h.scan(slip)
    assert r["action"] == "timer_ended_early" and r["session"]["elapsed_s"] == 300
    assert desk(h)["phase"] == "rate" and desk(h)["end_reason"] == "early"


def test_green_finishes_and_prints_this_cards_next_step(h):
    p, slip, _ = setup(h)
    r = h.finish(slip, "green")
    assert r["action"] == "done_next_printed" and r["done_task"]["title"] == "one"
    assert r["task"]["title"] == "two" and r["slip_code"] != slip and r["printouts"]
    d = r["desk"]
    assert d["phase"] == "running" and d["task"] == "two"   # next timer starts with its slip
    assert [t["status"] for t in h.get(p["id"])["tasks"]] == ["done", "in_progress"]
    r = h.finish(r["slip_code"], "green")                   # last step: green goes to the retro
    assert r["action"] == "done_ready_to_close" and h.get(p["id"])["status"] == "ready_to_close"


def test_yellow_finishes_and_goes_back_to_the_board(h):
    p, slip, _ = setup(h)
    r = h.finish(slip, "yellow")
    assert r["action"] == "done" and r["desk"]["phase"] == "idle"
    assert [t["status"] for t in h.get(p["id"])["tasks"]] == ["done", "todo"]


def test_red_extend_gives_exactly_that_many_minutes(h):
    _, slip, clock = setup(h)
    clock.advance(1500)
    h.c.core.tick()
    clock.advance(240)                                      # sat on the rating screen 4 min
    r = h.rate("red", extend_min=10)
    assert r["action"] == "extended" and r["session"]["remaining_s"] == 600
    assert desk(h)["phase"] == "running"
    clock.advance(600)
    h.c.core.tick()
    assert desk(h)["phase"] == "rate"
    assert h.rate("yellow")["action"] == "done"
    hist = h.c.get("/api/sessions").json()[0]
    assert hist["rating"] == "yellow" and hist["estimate_min"] == 25 and hist["elapsed_s"] == 2100


def test_red_after_early_end_also_resets_to_n_minutes(h):
    _, slip, clock = setup(h)
    clock.advance(120)
    h.scan(slip)
    r = h.rate("red", extend_min=5)
    assert r["session"]["remaining_s"] == 300


def test_red_put_back(h):
    p, slip, _ = setup(h)
    h.scan(slip)
    bad = h.c.post("/api/focus/rate", json={"rating": "red"})  # red needs +N min or put_back
    assert bad.status_code == 400
    r = h.rate("red", put_back=True)
    assert r["action"] == "put_back" and r["desk"]["phase"] == "idle"
    p2 = h.get(p["id"])
    assert p2["tasks"][0]["status"] == "todo" and p2["tasks"][0]["put_backs"] == 1
    assert h.scan(slip)["action"] == "void_slip"


def test_pause_resume_toggle_extend(h):
    _, slip, clock = setup(h)
    clock.advance(100)
    d = h.c.post("/api/focus", json={"action": "toggle"}).json()
    assert d["phase"] == "paused" and d["remaining_s"] == 1400
    clock.advance(1000)                                     # paused time doesn't count
    assert h.c.core.tick() == 0 and desk(h)["remaining_s"] == 1400
    d = h.c.post("/api/focus", json={"action": "resume"}).json()
    assert d["phase"] == "running" and d["remaining_s"] == 1400
    d = h.c.post("/api/focus", json={"action": "extend", "minutes": 5}).json()
    assert d["remaining_s"] == 1700
    assert h.c.post("/api/focus", json={"action": "extend", "minutes": 500}).status_code == 400
    assert h.c.post("/api/focus", json={"action": "dance"}).status_code == 400


def test_cancel_keeps_the_slip_open(h):
    _, slip, _ = setup(h)
    d = h.c.post("/api/focus", json={"action": "cancel"}).json()
    assert d["phase"] == "ready" and d["slip_code"] == slip
    assert h.scan(slip)["action"] == "timer_started"        # scanning again starts fresh


def test_card_rescan_while_running_puts_back_and_ends_timer(h):
    p, slip, _ = setup(h)
    r = h.scan(p["code"])
    assert r["action"] == "put_back" and desk(h)["phase"] == "idle"
    s = h.c.get("/api/sessions").json()[0]
    assert s["state"] == "closed" and s["end_reason"] == "put_back"
    ev = [e["event"] for e in h.c.get("/api/events").json()]
    assert "focus.ended" in ev


def test_nothing_to_rate_or_control(h):
    assert h.c.post("/api/focus/rate", json={"rating": "green"}).status_code == 409
    assert h.c.post("/api/focus", json={"action": "pause"}).status_code == 409
    _, slip, _ = setup(h)
    assert h.c.post("/api/focus/rate", json={"rating": "green"}).status_code == 409  # still running
    assert h.c.post("/api/focus/rate", json={"rating": "blue"}).status_code == 400


def test_one_timer_at_a_time(make_client):
    h = Helper(make_client(start_workers=False, mid_task="allow"))
    a = h.project("A", ["a1"])
    b = h.project("B", ["b1"])
    sa = h.scan(a["code"])["slip_code"]
    sb = h.scan(b["code"])["slip_code"]
    assert desk(h)["slip_code"] == sa                      # B's slip printed, A's timer kept
    assert h.scan(sb)["action"] == "timer_busy"


def test_double_read_guard(make_client):
    h = Helper(make_client(start_workers=False, scan_debounce_s=2))
    clock = Clock()
    h.c.core.clock = clock
    p = h.project("P", ["x"])
    slip = h.scan(p["code"])["slip_code"]
    clock.advance(30)
    assert h.scan(slip)["action"] == "timer_ended_early"
    assert h.scan(slip)["action"] == "duplicate_ignored"   # same read, 0 s later


def test_focus_events_and_state_block(h):
    _, slip, clock = setup(h)
    st = h.c.get("/api/state").json()
    assert st["focus"]["phase"] == "running" and st["now"]["estimate_min"] == 25
    clock.advance(1500)
    h.c.core.tick()
    h.rate("green")
    ev = [e["event"] for e in h.c.get("/api/events?limit=500").json()]
    for name in ("task.estimated", "focus.started", "focus.ended", "focus.rated", "task.done"):
        assert name in ev, name


def test_desk_rev_and_next_due(h):
    r0 = desk(h)["rev"]
    import datetime as dt
    due = (dt.date.today() + dt.timedelta(days=1)).isoformat()
    h.project("Taxes", ["file"], due=due)
    d = desk(h)
    assert d["rev"] > r0 and d["phase"] == "idle"
    assert d["next_due"] == "Taxes" and d["next_due_label"] == "tomorrow"
    expected = {"rev", "phase", "task", "first_step", "project", "callsign", "card_code", "slip_code",
                "step", "steps", "estimate_min", "total_s", "remaining_s", "elapsed_s", "end_reason",
                "next_due", "next_due_label", "last_scan", "last_scan_age_s"}
    assert set(d) == expected


def test_finish_from_the_desk_screen(h):
    _, slip, clock = setup(h)
    clock.advance(60)
    d = h.c.post("/api/focus", json={"action": "finish"}).json()
    assert d["phase"] == "rate" and d["end_reason"] == "early"
    assert h.c.post("/api/focus", json={"action": "finish"}).status_code == 409


def test_desk_text_is_ascii(h):
    p = h.project("Café — “big” job", ["Ünïcode step…"])
    h.scan(p["code"])
    d = desk(h)
    assert d["project"] == 'Cafe - "big" job' and d["task"] == "Unicode step..."
    assert d["last_scan"].isascii() and d["callsign"] == "CAFE BIG"


def test_moving_to_todo_prints_the_card_once(h):
    p = h.project("Garage", ["sweep"])
    r = h.c.patch(f"/api/projects/{p['id']}", json={"status": "todo", "via": "board"})
    assert r.status_code == 200 and h.get(p["id"])["card_printed_at"]
    ev = [e["event"] for e in h.c.get("/api/events?limit=500").json()]
    assert ev.count("project.card_printed") == 1
    h.c.patch(f"/api/projects/{p['id']}", json={"status": "backlog"})
    h.c.patch(f"/api/projects/{p['id']}", json={"status": "todo"})
    ev = [e["event"] for e in h.c.get("/api/events?limit=500").json()]
    assert ev.count("project.card_printed") == 1                 # not again


def test_ha_sidebar_opens_the_board(h):
    assert "HTC board" in h.c.get("/", headers={"X-Ingress-Path": "/api/hassio_ingress/x"}).text
    assert "HTC board" not in h.c.get("/").text and "HTC board" in h.c.get("/board").text


def test_glance_summary(client):
    r = client.get("/api/glance")
    assert r.status_code == 200
    g = r.json()
    for k in ("status", "headline", "time_left", "board", "counts", "phase"):
        assert k in g
    assert client.get("/glance").status_code == 200
